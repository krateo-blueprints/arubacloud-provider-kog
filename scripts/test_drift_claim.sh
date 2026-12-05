#!/usr/bin/env bash
# Offline test of drift_claim (the upgrade_axis.sh verdict). No cluster, no network.
# Asserts the arm count so a skipped case cannot read as success.
set -u
cd "$(dirname "$0")"
. ./drift_claim.sh
EXPECTED=6; ran=0; bad=0
check() { # name line want_claim(yes|no)
  out="$(drift_claim "$2" 0.84.0 1.8.2)"; rc=$?
  printf '%s\n' "--- $1  [$2]"; printf '%s\n' "$out"
  has=no; printf '%s\n' "$out" | grep -q "still correct drift" && has=yes
  ran=$((ran+1))
  if [ "$has" != "$3" ] || [ "$rc" -ne 0 ]; then
    echo "    FAIL (claims drift: $has, rc=$rc, want $3, rc 0)"; bad=$((bad+1))
  else
    echo "    ok"
  fi
}
check "KeyPair (no drift: key)" "GA_DRIFT corrected=0 failed=0 skipped=0 undeclared=1 total=1" no
check "genuine"                 "GA_DRIFT corrected=5 failed=0 skipped=0 undeclared=0 total=5" yes
check "one skipped"             "GA_DRIFT corrected=4 failed=0 skipped=1 undeclared=0 total=5" no
check "no line at all"          "" no
check "garbled line"            "GA_DRIFT corrected=x" no
check "line missing a field"    "GA_DRIFT corrected=5 failed=0 skipped=0 total=5" no
[ "$ran" -eq "$EXPECTED" ] || { echo "ran $ran, expected $EXPECTED"; exit 1; }
if [ "$bad" -eq 0 ]; then echo "drift_claim: $ran/$EXPECTED passed"; else echo "drift_claim: $bad failed"; exit 1; fi
