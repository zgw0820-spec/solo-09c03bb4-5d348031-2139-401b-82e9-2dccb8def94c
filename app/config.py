"""Runtime configuration, driven by environment variables.

Two DHCP segments are configured as ``SEG1_CIDR`` / ``SEG2_CIDR``.
The segment id used in the HTTP API (``seg1`` / ``seg2``) is derived from the
prefix of those variable names, so validation of uploaded lease files can
reject addresses that do not belong to the segment they are uploaded to.

Each segment additionally carries the *dynamic address range* that the
on-duty staff watch for exhaustion (``<SEG>_RANGE``) and the minimum number
of free addresses that must remain (``<SEG>_FREE_MIN``).  Free addresses are
counted against the range, not the whole CIDR, and a shortage starts as soon
as the free count drops below that minimum.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


def _norm_domain(value: str) -> str:
    domain = value.strip().strip(".")
    if not domain:
        raise ConfigError("DNS_DOMAIN must not be empty")
    # Validate every label.
    for label in domain.split("."):
        if not label or len(label) > 63:
            raise ConfigError(f"invalid DNS domain label: {label!r}")
        if not all(c.isalnum() or c == "-" for c in label):
            raise ConfigError(f"invalid DNS domain label: {label!r}")
    return domain.lower()


def _norm_host(value: str, default: str) -> str:
    host = value.strip().rstrip(".") or default
    return host.lower()


@dataclass(frozen=True)
class PoolConfig:
    """Dynamic address range and free-address floor for one segment."""

    range_start: ipaddress.IPv4Address
    range_end: ipaddress.IPv4Address
    free_min: int

    @property
    def size(self) -> int:
        """Number of addresses inside the dynamic range."""
        return int(self.range_end) - int(self.range_start) + 1

    def contains(self, ip: ipaddress.IPv4Address) -> bool:
        return self.range_start <= ip <= self.range_end

    def __str__(self) -> str:
        return f"{self.range_start}-{self.range_end}"


@dataclass(frozen=True)
class Settings:
    domain: str
    segments: dict[str, ipaddress.IPv4Network]
    pools: dict[str, PoolConfig]
    data_dir: str
    ttl_max: int
    listen_host: str
    listen_port: int
    poll_interval: float

    def segment_label(self, segment: str) -> str:
        return segment.removeprefix("seg")

    def check_ip_in_segment(self, segment: str, ip: ipaddress.IPv4Address) -> None:
        network = self.segments[segment]
        if ip not in network:
            raise ConfigError(
                f"address {ip} does not belong to {segment} network {network}"
            )

    def pool_for(self, segment: str) -> PoolConfig:
        return self.pools[segment]


def _default_range(network: ipaddress.IPv4Network) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]:
    """Usable host range of the network, excluding network and broadcast addresses."""
    hosts = list(network.hosts())
    if not hosts:
        # /31 and /32 networks have no conventional host list in the stdlib;
        # fall back to the whole network rather than failing configuration.
        return network.network_address, network.broadcast_address
    return hosts[0], hosts[-1]


def _parse_range(raw: str, network: ipaddress.IPv4Network, env_name: str) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]:
    text = raw.strip()
    if "-" not in text:
        raise ConfigError(
            f"{env_name} must look like '10.10.1.100-10.10.1.200', got {raw!r}"
        )
    start_tok, end_tok = (part.strip() for part in text.split("-", 1))
    try:
        start = ipaddress.ip_address(start_tok)
        end = ipaddress.ip_address(end_tok)
    except ValueError as exc:
        raise ConfigError(f"{env_name} contains an invalid IP address: {raw!r}") from exc
    if not isinstance(start, ipaddress.IPv4Address) or not isinstance(end, ipaddress.IPv4Address):
        raise ConfigError(f"{env_name} must contain IPv4 addresses: {raw!r}")
    if start > end:
        raise ConfigError(f"{env_name} start {start} is greater than end {end}")
    if start not in network or end not in network:
        raise ConfigError(
            f"{env_name} {start}-{end} is not inside its segment network {network}"
        )
    return start, end


def _load_pool(env: dict[str, str], seg: str, network: ipaddress.IPv4Network) -> PoolConfig:
    range_env = f"{seg.upper()}_RANGE"
    raw_range = env.get(range_env, "").strip()
    if raw_range:
        start, end = _parse_range(raw_range, network, range_env)
    else:
        start, end = _default_range(network)

    free_min_env = f"{seg.upper()}_FREE_MIN"
    raw_floor = env.get(free_min_env, "10").strip()
    try:
        free_min = int(raw_floor)
    except ValueError as exc:
        raise ConfigError(f"{free_min_env} must be an integer, got {raw_floor!r}") from exc
    if free_min < 0:
        raise ConfigError(f"{free_min_env} must be >= 0, got {free_min}")

    size = int(end) - int(start) + 1
    if free_min > size:
        raise ConfigError(
            f"{free_min_env}={free_min} exceeds the {size} addresses of {range_env} ({start}-{end})"
        )
    return PoolConfig(range_start=start, range_end=end, free_min=free_min)


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    domain = _norm_domain(env.get("DNS_DOMAIN", "intranet.local"))

    segments: dict[str, ipaddress.IPv4Network] = {}
    for seg in ("seg1", "seg2"):
        raw = env.get(f"{seg.upper()}_CIDR")
        if not raw:
            raise ConfigError(f"{seg.upper()}_CIDR is required, e.g. 10.10.1.0/24")
        try:
            network = ipaddress.ip_network(raw.strip(), strict=False)
        except ValueError as exc:
            raise ConfigError(f"{seg.upper()}_CIDR invalid: {raw!r} ({exc})") from exc
        if not isinstance(network, ipaddress.IPv4Network):
            raise ConfigError(f"{seg.upper()}_CIDR must be IPv4, got {raw!r}")
        segments[seg] = network

    if segments["seg1"].overlaps(segments["seg2"]):
        raise ConfigError(
            f"SEG1_CIDR {segments['seg1']} and SEG2_CIDR {segments['seg2']} overlap"
        )

    pools = {seg: _load_pool(env, seg, network) for seg, network in segments.items()}

    ttl_max = int(env.get("DNS_TTL_MAX", "300"))
    if ttl_max < 1:
        raise ConfigError("DNS_TTL_MAX must be >= 1")

    poll_interval = float(env.get("DNS_POLL_INTERVAL", "0.5"))
    if poll_interval <= 0:
        raise ConfigError("DNS_POLL_INTERVAL must be > 0")

    return Settings(
        domain=domain,
        segments=segments,
        pools=pools,
        data_dir=env.get("DNS_DATA_DIR", "/data"),
        ttl_max=ttl_max,
        listen_host=_norm_host(env.get("DNS_LISTEN_HOST", env.get("DNS_BIND", "0.0.0.0")), "0.0.0.0"),
        listen_port=int(env.get("DNS_LISTEN_PORT", "53")),
        poll_interval=poll_interval,
    )
