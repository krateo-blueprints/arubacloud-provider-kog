#!/usr/bin/env bash
# Post-release artifact gate: is <chart> at <version> actually in the registry, and is it OURS and that version?
#   usage: verify-published-chart.sh <oci-repo-without-chart> <chart> <version>
#   env:   GH_TOKEN (+ GH_ACTOR)  credential for ghcr.io; REQUIRED, see below
#          SOURCE_REPO            owner/name the chart's `sources` must list (default krateo-blueprints/arubacloud-provider-kog)
#          ATTEMPTS / INTERVAL    poll budget for "not there yet" (default 1 / 0; the workflow sets more)
# Exit: 0 present, identical and ours | 1 NOT PUBLISHED, WRONG CONTENT, or the gate itself is broken
#       2 COULD NOT CHECK (credential, network, 401/403/5xx, no `sources` to attribute by) -- never 1, never 0.
#
# Lookup is the registry's own HTTP API, by status code, because the alternative -- reading the
# word "not found" out of `helm pull` stderr -- classifies a wording rather than a fact. 404 on the
# manifest is the ONLY thing reported as absent. Everything else that is not 200 is "could not check".
#
# AUTHENTICATED ON PURPOSE, measured 2026-12-02: anonymously, ghcr.io answers the token request for
# a repository that does not exist with 403 DENIED, exactly as it does for a private one, so an
# anonymous check cannot tell "never published" from "may not look". With a credential the same
# request yields a token and the manifest call answers 404, which is a statement about the tag.
#
# SCOPED TO ONE PACKAGE PATH, never "does this version exist in the org". Measured on the
# krateo-platformops registry: nine packages carried a 1.8.2 tag and five belonged to that release;
# versions in step across unrelated repos make a bare tag check pass for the wrong artifact. So the
# check is on the exact path, AND the pulled chart's `sources` must list SOURCE_REPO. A chart with no
# `sources` (charts/builder-publish there) cannot be attributed, and is reported as could-not-verify.
#
# NO ARCHITECTURE CHECK, deliberately: this artifact is a Helm chart (one manifest, no platforms,
# no images). A multi-arch image index also holds `unknown/unknown` attestation manifests, so
# counting entries would assert the wrong thing; that trap does not apply here and a check that
# cannot run is not added.
set -uo pipefail
repo="${1:?oci repo, e.g. oci://ghcr.io/krateo-blueprints/charts}"; chart="${2:?chart name}"; version="${3:?version}"
ATTEMPTS="${ATTEMPTS:-1}"; INTERVAL="${INTERVAL:-0}"
SOURCE_REPO="${SOURCE_REPO:-krateo-blueprints/arubacloud-provider-kog}"
path="${repo#oci://}"; host="${path%%/*}"; image="${path#*/}/${chart}"
[ -n "${GH_TOKEN:-}" ] || { echo "::error::COULD NOT CHECK: GH_TOKEN is empty, so the registry cannot be asked authoritatively. This is NOT a statement that ${chart}:${version} is absent."; exit 2; }

# lookup <version> -> prints present | absent | uncheckable:<why>
lookup() {
  local v="$1" code tok body
  body="$(mktemp)"
  code="$(curl -sS --connect-timeout 10 --max-time 30 -o "$body" -w '%{http_code}' \
    -u "${GH_ACTOR:-x}:${GH_TOKEN}" "https://${host}/token?scope=repository:${image}:pull" 2>/dev/null)" || code="000"
  if [ "$code" != "200" ]; then rm -f "$body"; echo "uncheckable:token request HTTP ${code}"; return; fi
  tok="$(python3 -I -c 'import sys,json;print(json.load(open(sys.argv[1])).get("token",""))' "$body" 2>/dev/null)"; rm -f "$body"
  [ -n "$tok" ] || { echo "uncheckable:token response carried no token"; return; }
  code="$(curl -sS --connect-timeout 10 --max-time 30 -o /dev/null -w '%{http_code}' -I \
    -H "Authorization: Bearer ${tok}" \
    -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json' \
    "https://${host}/v2/${image}/manifests/${v}" 2>/dev/null)" || code="000"
  case "$code" in
    200) echo present ;;
    404) echo absent ;;
    *)   echo "uncheckable:manifest HTTP ${code}" ;;
  esac
}

# NEGATIVE CONTROL, before anything else. A version that cannot exist must come back `absent` from the
# SAME code path. `present` means the lookup says yes to everything and the gate proves nothing; an
# `uncheckable` means the control did not run, which is not a pass either.
ctl="$(lookup 99.99.99)"
case "$ctl" in
  absent) echo "negative control ok: ${chart}:99.99.99 -> absent (the lookup can say no)" ;;
  present) echo "::error::GATE IS BROKEN: nonexistent ${chart}:99.99.99 was reported PRESENT. The lookup cannot fail, so a pass would mean nothing."; exit 1 ;;
  *) echo "::error::COULD NOT CHECK: negative control inconclusive (${ctl#uncheckable:}). Not a statement about ${chart}:${version}."; exit 2 ;;
esac

res=""
for i in $(seq 1 "$ATTEMPTS"); do
  res="$(lookup "$version")"
  echo "attempt ${i}/${ATTEMPTS}: ${chart}:${version} -> ${res}"
  [ "$res" = present ] && break
  [ "$i" -lt "$ATTEMPTS" ] && sleep "$INTERVAL"
done
case "$res" in
  present) ;;
  absent) echo "::error::NOT PUBLISHED: ${repo}/${chart}:${version} is absent (registry answered 404) after ${ATTEMPTS} attempt(s). The release run may have succeeded, failed, or never started -- this gate does not care which."; exit 1 ;;
  *) echo "::error::COULD NOT CHECK ${repo}/${chart}:${version}: ${res#uncheckable:}. Not a statement that it is absent."; exit 2 ;;
esac

# Identity: the tag existing is not enough. Pull the chart; compare its own `version`, and attribute it.
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
export HELM_REGISTRY_CONFIG="$work/reg.json"
printf '%s' "$GH_TOKEN" | helm registry login "$host" -u "${GH_ACTOR:-x}" --password-stdin >/dev/null 2>"$work/err" \
  || { echo "::error::COULD NOT CHECK identity: helm registry login failed: $(cat "$work/err")"; exit 2; }
helm show chart "${repo}/${chart}" --version "$version" >"$work/chart.yaml" 2>"$work/err" \
  || { echo "::error::COULD NOT CHECK identity: the manifest exists but helm could not read the chart: $(cat "$work/err")"; exit 2; }
got="$(sed -n 's/^version: *//p' "$work/chart.yaml" | tr -d '"')"
[ -n "$got" ] || { echo "::error::COULD NOT CHECK identity: the pulled Chart.yaml has no version field."; exit 2; }
if [ "$got" != "$version" ]; then
  echo "::error::WRONG CONTENT: ${repo}/${chart}:${version} exists but its Chart.yaml says version ${got}."; exit 1
fi
# `sources:` block as a list of `- url` lines (helm re-emits it in block style).
srcs="$(awk '/^sources:/{f=1;next} /^[^ -]/{f=0} f&&/^- /{sub(/^- */,"");print}' "$work/chart.yaml")"
[ -n "$srcs" ] || { echo "::error::COULD NOT VERIFY: ${chart}:${version} has version ${got} but no \`sources\`, so it cannot be attributed to ${SOURCE_REPO}."; exit 2; }
printf '%s\n' "$srcs" | grep -qxF "https://github.com/${SOURCE_REPO}" \
  || { echo "::error::WRONG CONTENT: ${chart}:${version} has the right version but its sources (${srcs//$'\n'/ }) do not list https://github.com/${SOURCE_REPO}. Someone else's chart under our path."; exit 1; }
echo "OK: ${repo}/${chart}:${version} is published, Chart.yaml version is ${got}, sources list ${SOURCE_REPO}"
