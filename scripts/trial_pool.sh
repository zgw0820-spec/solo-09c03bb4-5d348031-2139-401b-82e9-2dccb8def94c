#!/usr/bin/env bash
# Address-pool / shortage trial run against a running API.
#
# Prerequisite: start the stack first, e.g.
#   docker compose up -d --build
# or (no docker):
#   SEG1_FREE_MIN=3 SEG2_FREE_MIN=3 VENV_PY=/path/to/python bash scripts/run_local.sh
#
# The script drives seg1 only; seg2 is never touched here, so its pool state
# stays completely independent of seg1's shortage episodes.
# Timeline (seg1 range 10.10.1.100-10.10.1.200, free_min 3):
#   1. unknown before the first import
#   2. 100 leases imported -> free 1 < 3 -> shortage starts, unnamed leases count
#   3. renewal while still short -> original start time is kept
#   4. a rejected upload changes neither snapshot nor timing
#   5. two short leases expire -> free reaches 3 -> episode ends at expiry time
#   6. history keeps the closed episode with its real start/end timestamps
set -euo pipefail

API_BASE="${API_BASE:-http://127.0.0.1:8080}"
SEG="${SEG:-seg1}"
BASE="${BASE:-100}"            # last-octet base inside SEG1_RANGE
COUNT="${COUNT:-100}"          # 100 leases in a 101-address range -> 1 free
SHORT="${SHORT:-8}"            # seconds until the two short leases expire

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
jqcat() { python3 -m json.tool; }

now_epoch() { date +%s; }

# Emit COUNT lease lines; the first two get a short expiry so step 5 can
# observe an expiry-driven recovery. Hostname "*" lines prove unnamed leases
# occupy addresses too.
make_leases() {
  local t_long t_short i ip
  t_long=$(( $(now_epoch) + 3600 ))
  t_short=$(( $(now_epoch) + SHORT ))
  for (( i = 0; i < COUNT; i++ )); do
    ip="10.10.1.$(( BASE + i ))"
    mac=$(printf '02:00:00:00:%02x:%02x' $(( i / 256 )) $(( i % 256 )))
    if (( i < 2 )); then
      printf '%s %s %s * *\n' "$t_short" "$mac" "$ip"
    else
      host="pool-host-$i"
      # Every fourth lease has no hostname on purpose.
      if (( i % 4 == 0 )); then host="*"; fi
      printf '%s %s %s %s *\n' "$t_long" "$mac" "$ip" "$host"
    fi
  done
}

say "1. pool state before the first import -> free_addresses is null (unknown)"
curl -fsS "$API_BASE/segments/$SEG/pool" | jqcat

say "2. import $COUNT leases -> shortage starts (free 1 < configured floor)"
make_leases > /tmp/pool-$SEG.leases
curl -fsS -X PUT --data-binary @/tmp/pool-$SEG.leases "$API_BASE/segments/$SEG/leases" | jqcat
sleep 0.2
curl -fsS "$API_BASE/segments/$SEG/pool" | jqcat
start_a=$(curl -fsS "$API_BASE/segments/$SEG/pool" | python3 -c 'import sys,json; print(json.load(sys.stdin)["shortages"][0]["started_at"])')
echo "shortage started_at=$start_a"

say "3. renew all leases (still short) -> started_at must stay $start_a"
make_leases > /tmp/pool-$SEG-renewed.leases
curl -fsS -X PUT --data-binary @/tmp/pool-$SEG-renewed.leases "$API_BASE/segments/$SEG/leases" >/dev/null
start_b=$(curl -fsS "$API_BASE/segments/$SEG/pool" | python3 -c 'import sys,json; print(json.load(sys.stdin)["shortages"][0]["started_at"])')
echo "after renewal started_at=$start_b"
[[ "$start_a" == "$start_b" ]] || { echo "FAIL: renewal moved the shortage start"; exit 1; }

say "4. invalid upload rejected -> snapshot and shortage timing unchanged"
curl -sS -o /tmp/pool-bad.json -w "HTTP %{http_code}\n" \
  -X PUT --data-binary "garbage line\n" "$API_BASE/segments/$SEG/leases"
cat /tmp/pool-bad.json; echo
start_c=$(curl -fsS "$API_BASE/segments/$SEG/pool" | python3 -c 'import sys,json; print(json.load(sys.stdin)["shortages"][0]["started_at"])')
[[ "$start_a" == "$start_c" ]] || { echo "FAIL: rejected import changed timing"; exit 1; }

say "5. wait for the two short leases to expire (~$((SHORT + 2))s); episode ends at the expiry instant"
sleep $((SHORT + 2))
curl -fsS "$API_BASE/segments/$SEG/pool" | tee /tmp/pool-status.json | jqcat
python3 - /tmp/pool-status.json <<'PY'
import json, sys
with open(sys.argv[1]) as handle:
    body = json.load(handle)
free_min = body["free_min"]
assert body["shortage"] is False, body
assert body["free_addresses"] >= free_min, body
episode = body["shortages"][-1]
assert episode["ended_at"] is not None, episode
print(f"OK: shortage {episode['started_at']} -> {episode['ended_at']} "
      f"lasted {episode['ended_at'] - episode['started_at']:.0f}s; free now {body['free_addresses']}")
PY

say "6. the other segment is independent (this script never touches seg2)"
curl -fsS "$API_BASE/segments/seg2/pool" | jqcat

echo "pool trial completed"
