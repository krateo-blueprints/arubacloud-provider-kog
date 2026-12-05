# Sourced by upgrade_axis.sh; kept separate so the decision can be exercised without a
# cluster (scripts/test_drift_claim.sh).
#
# drift_claim "<GA_DRIFT line or empty>" FROM TO
# Prints the PASS verdict. It claims drift correction ONLY when the GA_DRIFT line is present,
# at least one drift check was corrected, and none were skipped or undeclared. Otherwise it
# still prints PASSES for what the exit codes establish, names the counts, and says plainly
# that drift correction was not established. It never fails: ga_chain's exit code is
# unchanged and SKIPPED deliberately still passes, so this is a claim fix, not a new gate.
drift_claim() {
  _line="$1"; _from="$2"; _to="$3"
  if [ -z "$_line" ]; then
    echo "    IN-PLACE UPGRADE ${_from} -> ${_to} PASSES for: the stored CRs survived the"
    echo "    re-render, still observe, and still delete upstream."
    echo "    DRIFT CORRECTION NOT ESTABLISHED: no GA_DRIFT counts line was found in the chain output."
    return 0
  fi
  _get() { printf '%s\n' "$_line" | tr ' ' '\n' | sed -n "s/^$1=\([0-9][0-9]*\)$/\1/p"; }
  _c="$(_get corrected)"; _f="$(_get failed)"; _s="$(_get skipped)"
  _u="$(_get undeclared)"; _t="$(_get total)"
  case "${_c}${_f}${_s}${_u}${_t}" in
    ''|*[!0-9]*)
      echo "    IN-PLACE UPGRADE ${_from} -> ${_to} PASSES for: the stored CRs survived the"
      echo "    re-render, still observe, and still delete upstream."
      echo "    DRIFT CORRECTION NOT ESTABLISHED: unparseable GA_DRIFT line: ${_line}"
      return 0 ;;
  esac
  # A field that is missing yields an empty string, so the digits-only test above is not
  # enough on its own: require all five to be non-empty.
  if [ -z "$_c" ] || [ -z "$_f" ] || [ -z "$_s" ] || [ -z "$_u" ] || [ -z "$_t" ]; then
    echo "    IN-PLACE UPGRADE ${_from} -> ${_to} PASSES for: the stored CRs survived the"
    echo "    re-render, still observe, and still delete upstream."
    echo "    DRIFT CORRECTION NOT ESTABLISHED: incomplete GA_DRIFT line: ${_line}"
    return 0
  fi
  if [ "$_c" -ge 1 ] && [ "$_s" -eq 0 ] && [ "$_u" -eq 0 ]; then
    echo "    IN-PLACE UPGRADE ${_from} -> ${_to} PASSES: the stored CRs survived the"
    echo "    re-render, still observe, still correct drift (${_c} of ${_t} drift checks corrected),"
    echo "    and still delete upstream."
  else
    echo "    IN-PLACE UPGRADE ${_from} -> ${_to} PASSES for: the stored CRs survived the"
    echo "    re-render, still observe, and still delete upstream."
    echo "    DRIFT CORRECTION NOT ESTABLISHED for this chain: corrected=${_c} failed=${_f}"
    echo "    skipped=${_s} undeclared=${_u} of ${_t} observed. Do not quote this run as drift evidence."
  fi
  return 0
}
