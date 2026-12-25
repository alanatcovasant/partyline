#!/usr/bin/env bash
# Validate the Partyline container target (ADR 2026-12-21-multi-host-portability, Decisions 3, 6, 8).
#
# Requires the compose stack to be up:  docker compose -p partyline-116 up -d --build
# Usage:  scripts/validate_container.sh [base_url]     (default http://127.0.0.1:8000)
# Env:    DOCKER          docker CLI to call (default: docker). In WSL with Docker Desktop,
#                         set DOCKER="/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe"
#         COMPOSE_PROJECT compose project name (default: partyline-116)
#
# Prints one PASS/FAIL line per case and exits non-zero if any case fails.
# Positive cases show the image serves and reaches its database. Negative cases show that an
# unsupported DB auth mode is refused at startup and does not fall back to something else.
# Side effects: none on shared state. The negative case runs a one-off container that exits.

set -u
BASE="${1:-http://127.0.0.1:8000}"
DOCKER="${DOCKER:-docker}"
PROJECT="${COMPOSE_PROJECT:-partyline-116}"
COMPOSE=("$DOCKER" compose -p "$PROJECT")
fails=0

pass() { echo "PASS $1"; }
fail() { echo "FAIL $1 -- $2"; fails=$((fails + 1)); }

# --- positive cases -------------------------------------------------------------------------

code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/health")
[ "$code" = "200" ] && pass "health serves 200" || fail "health serves 200" "got $code"

body=$(curl -s "$BASE/api/agents")
if code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/agents") && [ "$code" = "200" ] \
   && echo "$body" | python3 -c 'import sys,json; sys.exit(0 if isinstance(json.load(sys.stdin), list) else 1)' 2>/dev/null; then
  pass "/api/agents returns a JSON list (exercises the database)"
else
  fail "/api/agents returns a JSON list" "status=$code body=${body:0:120}"
fi

code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/")
[ "$code" = "200" ] && pass "web UI serves 200" || fail "web UI serves 200" "got $code"

tables=$("${COMPOSE[@]}" exec -T postgres psql -U partyline -d partyline -tAc \
  "select count(*) from information_schema.tables where table_schema='partyline'" 2>/dev/null | tr -d '[:space:]')
if [ -n "$tables" ] && [ "$tables" -gt 0 ] 2>/dev/null; then
  pass "partyline schema bootstrapped ($tables tables)"
else
  fail "partyline schema bootstrapped" "table count='${tables:-none}'"
fi

# --- negative cases -------------------------------------------------------------------------

# An explicitly selected but unsupported auth mode must refuse to start (exit non-zero).
out=$("${COMPOSE[@]}" run --rm -T -e PARTYLINE_DB_AUTH=azure-entra app 2>&1)
rc=$?
if [ "$rc" -ne 0 ] && echo "$out" | grep -q "azure-entra"; then
  pass "PARTYLINE_DB_AUTH=azure-entra refuses to start (exit $rc)"
else
  fail "PARTYLINE_DB_AUTH=azure-entra refuses to start" "exit=$rc output=${out:0:160}"
fi

# gcp-iam is served, but not next to the static PGPASSWORD that compose sets.
out=$("${COMPOSE[@]}" run --rm -T -e PARTYLINE_DB_AUTH=gcp-iam app 2>&1)
rc=$?
if [ "$rc" -ne 0 ] && echo "$out" | grep -q "must not be combined with PGPASSWORD"; then
  pass "PARTYLINE_DB_AUTH=gcp-iam with PGPASSWORD refuses to start (exit $rc)"
else
  fail "PARTYLINE_DB_AUTH=gcp-iam with PGPASSWORD refuses to start" "exit=$rc output=${out:0:160}"
fi

# An unknown auth mode must also refuse, not fall back to password.
out=$("${COMPOSE[@]}" run --rm -T -e PARTYLINE_DB_AUTH=bogus app 2>&1)
rc=$?
if [ "$rc" -ne 0 ] && echo "$out" | grep -q "bogus"; then
  pass "PARTYLINE_DB_AUTH=bogus refuses to start (exit $rc)"
else
  fail "PARTYLINE_DB_AUTH=bogus refuses to start" "exit=$rc output=${out:0:160}"
fi

echo "---"
if [ "$fails" -eq 0 ]; then
  echo "RESULT: all cases PASS"
  exit 0
fi
echo "RESULT: $fails case(s) FAIL"
exit 1
