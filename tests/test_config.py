from __future__ import annotations

import ipaddress

import pytest

from app.config import ConfigError, load_settings


def base_env(**overrides) -> dict[str, str]:
    env = {
        "SEG1_CIDR": "10.10.1.0/24",
        "SEG2_CIDR": "10.10.2.0/24",
        "DNS_DOMAIN": "intranet.local",
    }
    env.update(overrides)
    return env


def test_loads_valid_settings():
    settings = load_settings(base_env())
    assert settings.domain == "intranet.local"
    assert str(settings.segments["seg1"]) == "10.10.1.0/24"
    assert settings.ttl_max == 300


def test_missing_segment_cidr_rejected():
    env = base_env()
    del env["SEG2_CIDR"]
    with pytest.raises(ConfigError, match="SEG2_CIDR"):
        load_settings(env)


def test_overlapping_segments_rejected():
    with pytest.raises(ConfigError, match="overlap"):
        load_settings(base_env(SEG1_CIDR="10.10.1.0/24", SEG2_CIDR="10.10.1.128/25"))


def test_invalid_cidr_rejected():
    with pytest.raises(ConfigError):
        load_settings(base_env(SEG1_CIDR="not-a-network"))


def test_ipv6_segment_rejected():
    with pytest.raises(ConfigError, match="IPv4"):
        load_settings(base_env(SEG1_CIDR="fd00::/64"))


def test_domain_normalization_and_validation():
    assert load_settings(base_env(DNS_DOMAIN=" Lan.Example. ")).domain == "lan.example"
    with pytest.raises(ConfigError):
        load_settings(base_env(DNS_DOMAIN="bad domain"))
    with pytest.raises(ConfigError):
        load_settings(base_env(DNS_DOMAIN="bad..domain"))


def test_bad_ttl_and_poll_rejected():
    with pytest.raises(ConfigError):
        load_settings(base_env(DNS_TTL_MAX="0"))
    with pytest.raises(ConfigError):
        load_settings(base_env(DNS_POLL_INTERVAL="0"))


def test_default_pool_uses_usable_host_range_and_default_floor():
    settings = load_settings(base_env())
    pool = settings.pools["seg1"]
    assert str(pool.range_start) == "10.10.1.1"
    assert str(pool.range_end) == "10.10.1.254"
    assert pool.size == 254
    assert pool.free_min == 10
    assert pool.contains(ipaddress.ip_address("10.10.1.100"))
    assert not pool.contains(ipaddress.ip_address("10.10.1.0"))
    assert not pool.contains(ipaddress.ip_address("10.10.1.255"))


def test_explicit_range_and_free_min():
    settings = load_settings(
        base_env(
            SEG1_RANGE="10.10.1.100-10.10.1.110",
            SEG1_FREE_MIN="3",
            SEG2_RANGE="10.10.2.50-10.10.2.60",
            SEG2_FREE_MIN="0",
        )
    )
    seg1 = settings.pools["seg1"]
    assert str(seg1.range_start) == "10.10.1.100"
    assert str(seg1.range_end) == "10.10.1.110"
    assert seg1.size == 11 and seg1.free_min == 3
    assert settings.pools["seg2"].free_min == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"SEG1_RANGE": "10.10.1.100"},  # no dash
        {"SEG1_RANGE": "10.10.1.200-10.10.1.100"},  # reversed
        {"SEG1_RANGE": "10.10.1.1-10.10.2.9"},  # outside segment
        {"SEG1_RANGE": "not-an-ip-10.10.1.2"},
        {"SEG1_FREE_MIN": "abc"},
        {"SEG1_FREE_MIN": "-1"},
    ],
)
def test_bad_pool_config_rejected(overrides):
    with pytest.raises(ConfigError):
        load_settings(base_env(**overrides))


def test_free_min_larger_than_range_rejected():
    with pytest.raises(ConfigError, match="exceeds"):
        load_settings(base_env(SEG1_RANGE="10.10.1.100-10.10.1.102", SEG1_FREE_MIN="5"))

