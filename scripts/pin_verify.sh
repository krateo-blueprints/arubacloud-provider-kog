#!/usr/bin/env bash
# Reproduce the GA evidence on the RELEASED stack, not the local builds.
#
# Every live verdict in docs/coverage.md was measured on `kind-aruba-110`, which runs
# chart 0.24.0 with two locally built images -- and whose provider Deployment has
# since been patched away from its own Helm release. The install docs tell users to
# install the CI pin instead. No tier depends on unreleased code (responseTransform is
# in 0.27.1), but "it works on the pin" was an inference, not a measurement.
#
# This builds a cluster that matches CI exactly, with NO image overrides, and runs the
# free network-security chain on it: four resources, four drift blocks, zero cost. If
# create/observe/drift/delete all hold there, the evidence transfers.
#
# The client credential is NOT prompted for. It already exists in the evidence
# cluster, so it is piped cluster-to-cluster and never touches disk, argv or a log.
#
# Usage:
#   scripts/pin_verify.sh            # build, verify, and DELETE the cluster afterwards
#   KEEP=1 scripts/pin_verify.sh     # leave the cluster up (you then own deleting it)
set -uo pipefail

PIN="${OASGEN_VERSION:-1.8.3}"              # 1.8.3 is the PIN; 0.36.0 is the FLOOR.
                                             # It SKIPS 0.66.0, 0.53.0 and 0.54.0, all measured.
                                             # 0.66.0: #664 fixes our two no-create kinds and
                                             # introduces a WRITE LOOP on them -- the create
                                             # annotation is set and cleared ~5 times a second,
                                             # per object, forever, and the CR's own status looks
                                             # correct throughout (oasgen#674). The trigger is an
                                             # OnDelete watch on that annotation, so clearing it
                                             # fires another Create. Do not pin 0.66.0 while any
                                             # composition contains a no-create-verb kind; oasgen
                                             # fixes it forward in 0.67.0. Then:
                                             # 0.53.0 stamps `default: {}` on 240 optional
                                             # object paths (238 of them on the
                                             # Configuration CRD, exactly ONE
                                             # consequential); 0.54.0 fixes that and then
                                             # cannot reconcile at all -- its RBAC
                                             # collector missed apiKey.tokenRef, which is
                                             # 25 of our 36 kinds (oasgen#500). 0.54.1
                                             # derives the paths from the auth shapes, and
                                             # a live run gave 4/4 created+observed and
                                             # 4/4 drift corrected with clean residue.
                                             # See docs/oasgen-provider-evolution.md.
                                             # The floor:
                                             # `profile` is in the provider list, and
                                             # 0.35.0 is the first release that can
                                             # PARSE profile.json (libopenapi v0.21.9)
                                             # while 0.36.0 carries oasgen#236, without
                                             # which AiKey's PUT silently drops
                                             # location and tags. Below 0.36.0 AiKey is
                                             # absent or wrong -- see scripts/providers.py.
NODE_IMAGE="${NODE_IMAGE:-kindest/node:v1.36.4}"    # same pin as CI; see validate.yaml
                                                    # 1.36 is REQUIRED by chart 0.28.0+
ESO_VERSION="${ESO_VERSION:-2.11.0}"               # as installed on the evidence cluster
CLUSTER="${CLUSTER:-aruba-pin}"

# WHICH KIND OF THROWAWAY CLUSTER.
#
# `kind` is the historical default and what every live verdict in docs/ was measured on.
# `gke` exists because of Diego's 2026-11-12 directive to stop building kind clusters on the
# shared laptop: seven at once took the load average to 148 and crashed the Docker VM, and
# that crash is what left the evidence cluster exited for 27 hours. `existing` attaches to any
# cluster you already have, on any infrastructure, and needs no cloud CLI:
#
#   CLUSTER_PROVIDER=existing KUBE_CONTEXT=<context> scripts/pin_verify.sh
#
# It never creates or deletes the cluster, and what the run installs there stays. The
# context is read from TARGET_KUBECONFIG (default ~/.kube/config). The provider is a switch
# over three operations -- exists / create / delete -- plus the context NAME, which is the
# only thing the rest of this script ever refers to.
CLUSTER_PROVIDER="${CLUSTER_PROVIDER:-kind}"
GKE_PROJECT="${GKE_PROJECT:-operations-dev-krateo-io}"   # Diego's choice, 2026-11-12
GKE_ZONE="${GKE_ZONE:-europe-west3-a}"
GKE_MACHINE="${GKE_MACHINE:-e2-standard-4}"
GKE_NODES="${GKE_NODES:-2}"
GKE_DISK_GB="${GKE_DISK_GB:-100}"   # node BOOT disk; counts against the region's
                                    # SSD_TOTAL_GB quota, and is PASSED TO THE CREATE.
                                    # It was preflight-only until 2026-11-25: the quota
                                    # arithmetic below used it and the create did not, so
                                    # lowering it made the GUARD pass and left the ACTION
                                    # asking for GKE's 100GB default. See the create.
# The boot disk TYPE decides WHICH regional quota the disk spends. The LIMITS are durable
# (europe-west3 in operations-dev-krateo-io):
#   SSD_TOTAL_GB     limit  500   <- pd-balanced / pd-ssd / pd-extreme spend THIS
#   DISKS_TOTAL_GB   limit 4096   <- pd-standard spends THIS
# The HEADROOM is NOT durable: usage is shared with every other session's clusters and
# moves by hundreds of GB in days. Two readings of the same project and region:
#   2026-11-29   SSD usage 382 (headroom 118)   DISKS usage 440 (headroom 3656)
#   2026-12-02   SSD usage 170 (headroom 330)   DISKS usage 640 (headroom 3456)
# Do not reason from a remembered headroom, these included: the preflight reads it live,
# which is the whole point of reading it rather than assuming it.
# The create passed no --disk-type until now, so every cluster took GKE's pd-balanced
# default and competed for the scarcer of the two ceilings while the larger one sat
# largely unused. The default stays pd-balanced so an unset knob behaves exactly as
# before. The preflight below selects the quota BY TYPE
# (gke_disk_quota_metric): adding the flag without that would refuse a pd-standard
# cluster for a ceiling it never touches -- the mirror image of the bug the --disk-size
# fix above closed (a guard and an action that disagree about what is being asked for).
GKE_DISK_TYPE="${GKE_DISK_TYPE:-pd-balanced}"

# Map a GKE boot-disk type to the regional Compute quota metric it spends. pd-balanced,
# pd-ssd and pd-extreme are SSD-backed and count against SSD_TOTAL_GB; pd-standard is
# HDD-backed and counts against DISKS_TOTAL_GB. Anything else is refused rather than
# guessed: a wrong guess reads the wrong headroom and the guard then admits or refuses
# on a number that has nothing to do with the create.
gke_disk_quota_metric() {
  case "$1" in
    pd-balanced|pd-ssd|pd-extreme) echo SSD_TOTAL_GB ;;
    pd-standard)                   echo DISKS_TOTAL_GB ;;
    *) return 1 ;;
  esac
}
# The chart needs Kubernetes 1.36 (see NODE_IMAGE above). On GKE the patch is SELECTED at run
# time rather than pinned: a pinned patch silently vanishes from GKE's available list as
# versions roll, while accepting whatever GKE defaults to is how you get a 1.35 cluster and a
# chart failure several minutes later that reads like a provider defect.
GKE_K8S_MINOR="${GKE_K8S_MINOR:-1.36}"

case "$CLUSTER_PROVIDER" in
  kind) CTX="kind-${CLUSTER}" ;;
  gke)  CTX="gke_${GKE_PROJECT}_${GKE_ZONE}_${CLUSTER}" ;;
  existing)
        CTX="${KUBE_CONTEXT:-}"
        # Named, never the current context: that one belongs to whichever session last set it.
        [ -n "$CTX" ] || { echo 'error: CLUSTER_PROVIDER=existing needs KUBE_CONTEXT=<context>' >&2; exit 1; }
        # cleanup deletes PIN_KUBECONFIG, so it must never be a file the caller owns.
        [ -z "${PIN_KUBECONFIG:-}" ] || { echo 'error: with CLUSTER_PROVIDER=existing, set TARGET_KUBECONFIG, not PIN_KUBECONFIG' >&2; exit 1; }
        # Names the private kubeconfig, so no character a context may carry but a path may not.
        CLUSTER="$(printf '%s' "$CTX" | tr -c 'A-Za-z0-9._-' '-')" ;;
  *)    printf 'error: CLUSTER_PROVIDER must be kind, gke or existing, got %s\n' "$CLUSTER_PROVIDER" >&2
        exit 1 ;;
esac
export CTX
SRC_CTX="${SRC_CONTEXT:-kind-aruba-110}"           # where the credential already lives
# WHERE THE CLIENT CREDENTIAL COMES FROM.
#
#   copy       (default) pipe it cluster-to-cluster out of SRC_CTX, as before. Requires
#              that cluster to be RUNNING, which the kind clusters are not by standing
#              directive -- so this is now the exceptional path, not the usual one.
#   bootstrap  an operator creates it here with scripts/eso-bootstrap.sh, which prompts
#              on /dev/tty and never takes the secret from argv or a file. This script
#              then WAITS for the Secret to appear and carries on.
#
# `bootstrap` exists because the credential stopped living in a cluster: it lives with
# the person who owns the account. Copying from a stopped cluster was a dependency on
# machine state nobody needed -- and the one time it mattered, the source cluster held
# the only copy, which is a worse place for a credential than a human's terminal.
CRED_SOURCE="${CRED_SOURCE:-copy}"
CRED_WAIT="${CRED_WAIT:-1800}"                     # seconds to wait in bootstrap mode
CHAIN="${CHAIN:-tests/ga/chains/network-security.yaml}"
# The directory of RestDefinitions to apply. Point it at a prepared copy to try an
# experimental definition without putting it in restdefinitions/, where CI and every
# other run would pick it up. See tests/experimental/.
#
# It is a whole DIRECTORY and not an "apply this one afterwards" overlay. That was the
# first attempt, and at the 0.67.0 pin it did not work, because configurationFields were
# immutable once the CRD had been generated:
#   spec.resource.configurationFields: Invalid value: ConfigurationFields are
#   immutable, you cannot change them once the CRD has been generated
#
# THAT REASON EXPIRED AT THE 0.84.0 PIN. oasgen#837 removed the CEL rule, measured on the
# served CRD: spec.resource.configurationFields now carries no validations at all, so the
# overlay the first attempt wanted WOULD be admitted today. excludedSpecFields went the
# same way in 0.72.0 (#666).
#
# The directory is kept anyway, for a reason that does not depend on the CEL rule: an
# overlay leaves the cluster holding BOTH definitions, and which one a controller used is
# then an inference from ordering rather than a fact about the run. The experimental
# definition being the only one the cluster ever sees is the property worth having, and it
# was true before the rule was removed and is true after. Changing this to an overlay is a
# separate decision with its own argument, not a consequence of #837.
#
# Still immutable at 0.84.0, so an overlay cannot vary these: spec.resourceGroup,
# spec.resource.kind, spec.resource.identifiers.
RESTDEFS_DIR="${RESTDEFS_DIR:-restdefinitions/}"
# Install the charts from a LOCAL directory and run LOCALLY BUILT images instead of
# the released ones. Everything this script exists to prove depends on using neither,
# so all three are empty by default and the log shouts when they are not.
#
# They exist for one job: testing an unreleased controller fix end to end against the
# live API. oasgen#218 (notFoundBody never evaluated on the delete path) is only
# observable that way -- the unit tests cover the helper, the fix is in the wiring,
# and the predicate it switches on is ours.
#
# CHART_SRC is a directory holding oasgen-provider/ and oasgen-provider-crds/. The
# repo's own Chart.yaml carries CHART_VERSION/APP_VERSION placeholders that are
# substituted at release time, so a checkout cannot be installed as-is -- substitute
# them in your copy first (helm rejects them as non-semver).
#
# PROVIDER_IMAGE and RDC_IMAGE take a full registry/repository:tag reference and are
# loaded into the kind node with `kind load docker-image`, so pullPolicy is forced to
# Never: with IfNotPresent a typo in the tag reaches the registry and the failure
# looks like a network problem.
CHART_SRC="${CHART_SRC:-}"
PROVIDER_IMAGE="${PROVIDER_IMAGE:-}"
RDC_IMAGE="${RDC_IMAGE:-}"
# Turn on REST_CONTROLLER_DEBUG in every generated controller. The lines that prove
# which branch of RDC's delete verification ran are all log.Debug, so without this a
# clean teardown and a teardown that silently fell back to trusting the DELETE are
# indistinguishable from the outside. It renders into each controller's ConfigMap via
# rdc.env, so it reaches controllers oasgen generates later too.
#
# This dumps HTTP bodies. Safe from 0.26.1 on; below that the dump included the
# Authorization header (oasgen#214), so do not set it on an older stack.
RDC_DEBUG="${RDC_DEBUG:-0}"
CHAIN_ARGS="${CHAIN_ARGS:-}"                       # e.g. --with-billable
# Install Snowplow and the CloudServer RESTActions. OFF by default: the free
# network-security chain does not need them, and snowplow is a second deployment to
# wait for. Required for any chain touching CloudServer, whose update and delete are
# delegated through *ApiRef -- without it RDC hard-errors with "no snowplow client is
# configured" and the CR wedges on its finalizer with a live billable server behind
# it. This is docs/ga-readiness.md P0-3, which is why those RESTActions had never
# executed before this script learned to install their dependency.
WITH_SNOWPLOW="${WITH_SNOWPLOW:-0}"
# The default lives in scripts/pins.env (shared with the snowplow-911 rig).
. "$(dirname "$0")/pins.env" || { echo "error: cannot read scripts/pins.env" >&2; exit 1; }
SNOWPLOW_VERSION="${SNOWPLOW_VERSION:-$SNOWPLOW_VERSION_DEFAULT}"
# The image digest(s) the chart MUST end up running, space-separated: the check
# passes if the running image matches ANY of them. A tag is a mutable pointer, so
# "we tested 1.12.57" is only true if the bits that ran are the bits that were
# published -- asserted below rather than assumed. Empty disables the check.
#
# WHY A LIST AND NOT ONE DIGEST. A multi-arch tag has an INDEX digest and one
# MANIFEST digest per platform, and which one you see depends on who is reporting.
# containerd's `imageID` on this kubelet reports the INDEX digest even on arm64,
# which cost one aborted run: the host is arm64, so the arm64 manifest digest looked
# like the right thing to assert, and the image was correct all along. Pass every
# digest published for the version and let the match decide, rather than predicting
# which one the runtime will name.
#
# Published for snowplow 1.12.57 (tag at commit 408c9af4):
#   index        sha256:1a1a8ee997ad084462eba462ca01a2715970203dfcb469b62ba084088328592b
#   linux/amd64  sha256:bff1e1e20a94c6b4248a1923cf47f83f0ac2410c87e78bdc9485bfca73b43519
#   linux/arm64  sha256:162659843afbe56b59562b16274f394cf16177a619c613f63b6d926ec8c9bfd6
SNOWPLOW_DIGEST="${SNOWPLOW_DIGEST:-}"
AUTHN_VERSION="${AUTHN_VERSION:-$AUTHN_VERSION_DEFAULT}"
# The endpoint the RESTActions call. Same host the Configurations use; named here
# rather than inherited, because an empty server-url fails at delegation time
# with a live resource already created.
ARUBA_API="${ARUBA_API:-https://api.arubacloud.com}"
# The default is to DELETE the cluster, for every provider. A cluster's lifetime must be
# bounded by the run that created it, and keeping one has to be a choice somebody makes,
# not what happens when nobody chooses.
#
# This used to default to keeping a kind cluster, on the reasoning that it costs only idle
# CPU on a machine you already own. That reasoning failed on a shared host: on 2026-12-05
# the fleet reached a load of 147+ on 8 cores with several kind clusters still running
# long after the tests that built them had finished. Each was idle by intent and was not
# idle in practice, since a kube-apiserver, etcd and the controllers keep running. Nobody
# had decided to keep any of them; they were kept because that was the default.
#
# This script also has an explicit exemption from the fleet's rule to hold a heavy.sh slot
# for the cluster's whole life: with CRED_SOURCE=bootstrap it waits up to 30 minutes for a
# human to type a secret at a tty, and holding one of only three slots on a keyboard is
# worse than not holding one. The exemption was granted on the condition that the cluster
# never outlives the run. A kind default of keep contradicted that condition.
#
# On GKE the case is stronger: an idle cluster bills. Two e2-standard-4 nodes left up
# overnight because someone read a result and moved on is a real cost, and the person who
# forgets is the person who just got the answer they wanted.
#
# What is NOT lost: a kept cluster is still how you debug a failed run without rebuilding,
# and KEEP=1 asks for exactly that, on kind or GKE. Passing KEEP explicitly wins either
# way. Whoever passes KEEP=1 owns deleting the cluster afterwards.
KEEP="${KEEP:-0}"

say() { printf '\n=== %s ===\n' "$*"; }
# Split registry/repository:tag into --set arguments for one of the chart's image
# blocks ("image" or "rdc.image"). Appends to the HELM_SETS array.
# Split an image ref into registry/repository/tag for the chart's values.
#
# A ref with NO registry -- e.g. `rest-dynamic-controller:261-candidate`, which is
# what `docker build -t` produces by default -- has no `/`, so both ${ref%%/*} and
# ${ref#*/} return the WHOLE string: registry and repository would each become
# `rest-dynamic-controller`, and the chart would render
# `rest-dynamic-controller/rest-dynamic-controller:261-candidate`, which does not
# exist. The symptom is an ImagePullBackOff on an image that is present on the node,
# and the hunt starts in the wrong place.
#
# Latent until someone passes a locally built tag, which is exactly when this is used:
# testing an unreleased controller fix. Found while running oasgen's #261 candidate,
# and worked around at the time by retagging under the expected repository -- fixed
# properly here so the next person does not need to know.
img_sets() {
  local prefix="$1" ref="$2" reg repo tag
  tag="${ref##*:}"
  ref="${ref%:*}"
  case "$ref" in
    */*) reg="${ref%%/*}"; repo="${ref#*/}" ;;
    *)   # no registry component: the whole ref is the repository
         reg=""; repo="$ref" ;;
  esac
  if [ -n "$reg" ]; then
    HELM_SETS+=(--set "${prefix}.registry=${reg}")
  else
    # The chart joins registry and repository with a slash, so an empty registry must
    # be passed explicitly as empty rather than left at the chart's default.
    HELM_SETS+=(--set-string "${prefix}.registry=")
  fi
  HELM_SETS+=(--set "${prefix}.repository=${repo}"
              --set "${prefix}.tag=${tag}"
              --set "${prefix}.pullPolicy=Never")
}
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# Keep kind OUT of the shared kubeconfig.
#
# `kind create` and `kind delete` write to ~/.kube/config when nothing says
# otherwise, and they also move `current-context`. On a machine where other
# sessions are working that is a side effect on someone else's tooling, not just
# ours: a run here left the shared config with NO current-context at all and a
# peer had to restore it by hand. Nothing about building a throwaway cluster
# should reach into a file other people depend on.
#
# So kind reads and writes its OWN file, named after the cluster, and KUBECONFIG
# points at that file ALONE.
#
# An earlier version of this put the user's config second in the list so that
# ${SRC_CTX} would resolve. That worked, but it left the shared file in scope for
# every kubectl and helm call in a script whose whole job is creating and
# destroying clusters -- one `kubectl config use-context` anywhere and the user's
# default moves. The credential read is ONE command, so it names the shared file
# explicitly (SRC_KUBECONFIG) instead, and nothing else can reach it.
PIN_KUBECONFIG="${PIN_KUBECONFIG:-${TMPDIR:-/tmp}/${CLUSTER_PROVIDER}-${CLUSTER}.kubeconfig}"
SRC_KUBECONFIG="${SRC_KUBECONFIG:-${HOME}/.kube/config}"
TARGET_KUBECONFIG="${TARGET_KUBECONFIG:-${HOME}/.kube/config}"   # CLUSTER_PROVIDER=existing only
export KUBECONFIG="${PIN_KUBECONFIG}"

# ---------------------------------------------------------------- RETRACTION GATES
#
# TWO gates, deliberately separate, because they say different things.
#
# WHY THIS EXISTS AT ALL. Until now this script's skip list was a COMMENT at the top --
# "It SKIPS 0.66.0, 0.53.0 and 0.54.0". Nothing evaluated it. `OASGEN_VERSION=0.66.0
# ./scripts/pin_verify.sh` would have installed a version we had measured as broken and
# documented as skipped, because prose is not a control. oasgen's own
# retracted-versions.yaml header makes exactly this point about release notes: "nothing
# evaluates it, and the only thing between a cluster and a bad version is a human reading
# prose at the moment of pinning." We had the same defect one layer down.
#
# GATE 1 -- THE PRODUCER'S LIST, fetched at run time from oasgen's repo. It covers
# 0.83.0, 0.77.0, 0.70.0, 0.69.0, 0.66.0 today, and whatever it covers tomorrow without
# anyone here being told. Walking up from this pin, a hand-kept list would have sailed
# through 0.69.0, 0.70.0 and 0.77.0 -- all three published, all three installing cleanly,
# which is the dangerous kind: a version that does not exist fails loudly at fetch.
# It FAILS CLOSED. "Could not read the list" is not evidence a version is safe.
#
# GATE 2 -- THIS REPO'S OWN SKIPS, which are NOT upstream policy and must not read as it.
# 0.53.0 is here rather than in oasgen's list by their decision and ours: 238 of its 240
# stamped paths are inert, and the harm needs a corpus carrying a semantically loaded
# default under an optional object, so retracting it for everyone would push consumers off
# a version that cannot hurt them. 0.54.0 was accepted upstream (oasgen#831) and therefore
# comes from gate 1 now -- it is NOT repeated here, so there is exactly one source of
# truth per version.
# A case, not an indirect variable: `eval "reason=\${LOCAL_SKIP_REASON_${v//./_}}"` works
# and is unreadable, and shellcheck cannot see the use so it warns the reasons are dead.
# The reason belongs beside the version it explains.
# GATE 2 IS CURRENTLY EMPTY, and that is a result rather than an omission.
#
# Both entries this repo once carried are now in the PRODUCER's list, so keeping them here
# would mean two sources of truth per version, and the local copy is the one that rots:
#
#   0.54.0  accepted upstream as oasgen#831, removed from here the same day
#   0.53.0  declined upstream at first -- 238 of its 240 stamped paths are inert, and the
#           harm needs a corpus carrying a semantically loaded default under an optional
#           object, so retracting it for everyone would have pushed consumers off a version
#           that could not hurt them. oasgen later listed it with the grant removal as the
#           stated mechanism, so gate 1 catches it now. Verified, not assumed:
#           `check_retracted.py 0.53.0` returns RETRACTED / use 0.54.1, and the list carries
#           7 entries.
#
# The structure stays because the DISTINCTION stays: the producer's list says "nobody should
# pin this", and this gate says "THIS REPO cannot use this". A future local finding goes
# here, as a `case "$PIN" in <version>) die "..." ;; esac`, and only moves upstream if the
# reason generalises beyond this corpus.

say "retraction gate: asking oasgen whether ${PIN} is retracted"
python3 -I "$(dirname "$0")/check_retracted.py" "$PIN"
retracted_rc=$?
case "$retracted_rc" in
  0) ;;
  1) die "${PIN} is RETRACTED by its producer (see the reason and replacement above).
    Pin the version its entry names under \`use:\` instead. There is no override: a
    retraction is the producer saying this version damages consumers, and a flag to
    ignore it would make the gate decoration." ;;
  2) die "could not determine whether ${PIN} is retracted (see above), so this run
    REFUSES to continue. Failing closed is the whole point: a network error is not
    evidence that a version is safe. Retry when the list is reachable." ;;
  *) die "check_retracted.py exited ${retracted_rc}, which it is not documented to do" ;;
esac

# The three cluster operations, one implementation per provider. Everything below speaks
# only in terms of ${CTX}, so adding a provider means adding a case here and nothing else.
# HOST LOAD GATE. Diego's decision on 2026-11-12, relayed to every session: do not start
# a heavy job on the shared Mac until the 1-minute load average is under 8, and run one
# heavy job per session. Sixteen sessions each running one job had the host near 27, and
# earlier in the day it reached 148 and crashed the Docker VM.
#
# It is a WAIT, not a refusal, because "wait until it drops" is what was asked.
#
# Hard when the cluster runs on this host and informational otherwise, deliberately: a local
# cluster IS the load, while a remote run's local cost is one kubectl and a short credential
# read. An `existing` context counts as local when its API server is on a loopback address.
# Blocking remote work on local load would push every session back onto kind, which is
# the thing the directive exists to stop.
#
# The first field of `sysctl -n vm.loadavg` is the 1-minute average, and on this host it
# is printed with a COMMA decimal separator ({ 50,82 29,19 23,40 }), so it has to be
# normalised before any numeric comparison -- a plain string compare would read "50,82"
# as smaller than "8".
MAX_LOAD="${MAX_LOAD:-8}"
LOAD_WAIT="${LOAD_WAIT:-900}"

host_load1() {
  # LC_ALL=C on BOTH awk calls, not just the gsub. The comma is replaced with a dot and
  # then awk parses the result -- and in a comma locale awk reads "16.93" as 16, stopping
  # at the dot. So the first version of this function truncated the load it had just
  # normalised: the bug was inside the code whose own comment is about this exact hazard.
  sysctl -n vm.loadavg 2>/dev/null | tr -d '{}' \
    | LC_ALL=C awk '{gsub(/,/, ".", $1); print $1+0}'
}

cluster_is_local() {
  case "$CLUSTER_PROVIDER" in
    kind)     return 0 ;;
    existing) case "$(kubectl config view --minify --context "$CTX" \
                        -o jsonpath='{.clusters[0].cluster.server}' 2>/dev/null)" in
                *://127.*|*://localhost*|*://0.0.0.0*|*://\[::1\]*|'') return 0 ;;
              esac ;;
  esac
  return 1
}

wait_for_load() {
  local l waited=0
  l=$(host_load1)
  if ! cluster_is_local; then
    echo "    host 1-min load ${l} (gate ${MAX_LOAD}, not enforced: this run's compute is remote)"
    return 0
  fi
  while :; do
    l=$(host_load1)
    if LC_ALL=C awk -v a="$l" -v b="$MAX_LOAD" 'BEGIN{exit !(a+0 < b+0)}'; then
      echo "    host 1-min load ${l} < ${MAX_LOAD}, proceeding"
      return 0
    fi
    if [ "$waited" -ge "$LOAD_WAIT" ]; then
      die "host 1-min load is ${l}, still at or above ${MAX_LOAD} after ${waited}s.
  Diego's rule is to wait rather than pile on. Raise MAX_LOAD only if you know the load
  is not from containers, or run with CLUSTER_PROVIDER=existing against a remote cluster."
    fi
    echo "    host 1-min load ${l} >= ${MAX_LOAD}; waiting (${waited}s of ${LOAD_WAIT}s)"
    sleep 30
    waited=$((waited + 30))
  done
}

cluster_exists() {
  case "$CLUSTER_PROVIDER" in
    kind) kind get clusters 2>/dev/null | grep -qx "$CLUSTER" ;;
    gke)  gcloud container clusters describe "$CLUSTER" --project "$GKE_PROJECT" \
            --zone "$GKE_ZONE" --format='value(name)' >/dev/null 2>&1 ;;
    existing) kubectl --context "$CTX" get --raw /version >/dev/null 2>&1 ;;
  esac
}

# Copy the one named context into the private kubeconfig, so this run cannot reach, or write
# to, anything else in the caller's file.
existing_credentials() {
  ( umask 077
    kubectl --kubeconfig "$TARGET_KUBECONFIG" config view --raw --minify --flatten \
      --context "$CTX" > "$PIN_KUBECONFIG" ) \
    || die "no context ${CTX} in ${TARGET_KUBECONFIG}"
}

# This script installs its own pinned stack with `helm upgrade --install`, which on a cluster
# that already runs Krateo would replace the versions there.
refuse_existing_stack() {
  local found
  [ "${ALLOW_EXISTING_STACK:-0}" != "1" ] || return 0
  found=$(kubectl --context "$CTX" get crd -o name) \
    || die "could not list the CRDs in ${CTX}, so cannot tell whether it already runs a stack"
  found=$(printf '%s\n' "$found" | grep -E '\.(ogen|core)\.krateo\.io$|\.external-secrets\.io$' | head -5)
  [ -z "$found" ] || die "${CTX} already has Krateo or External Secrets installed:
${found}
  This run would replace those releases with its own pins. Use an empty cluster, or set
  ALLOW_EXISTING_STACK=1 if this is a throwaway cluster from an earlier run."
}

gke_credentials() {
  gcloud container clusters get-credentials "$CLUSTER" \
    --project "$GKE_PROJECT" --zone "$GKE_ZONE" >/dev/null 2>&1 \
    || die "gcloud container clusters get-credentials failed for ${CLUSTER}"
}

cluster_create() {
  case "$CLUSTER_PROVIDER" in
    existing)
      die "cannot reach ${CTX}. CLUSTER_PROVIDER=existing only attaches; it never creates a cluster."
      ;;
    kind)
      kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" \
        --kubeconfig "$PIN_KUBECONFIG" || die "kind create failed"
      ;;
    gke)
      # TWO limits bind here, and only one of them is about clusters.
      #
      # (a) GKE caps clusters per ZONE (3 on this project), and the zone is shared with
      #     every other session's throwaway clusters. Count first: the create otherwise
      #     runs for ~2 minutes and then 403s with a message that reads like a permission
      #     problem.
      # (b) SSD_TOTAL_GB is a REGIONAL quota, and node boot disks count against it. On
      #     2026-11-13 a create passed the cluster-count check and then failed with
      #     `Quota 'SSD_TOTAL_GB' exceeded. Limit: 500.0 in region europe-west3` --
      #     AFTER the control plane existed, leaving a cluster in ERROR state still
      #     holding quota. Zone capacity said yes; the region said no.
      local used
      used=$(gcloud container clusters list --project "$GKE_PROJECT" \
               --filter="location:${GKE_ZONE}" --format='value(name)' 2>/dev/null | grep -c . )
      echo "    ${GKE_ZONE} currently holds ${used} cluster(s)"
      if [ "${used:-0}" -ge 3 ]; then
        echo "    zones with room in this project:" >&2
        gcloud container clusters list --project "$GKE_PROJECT" \
          --format='value(location)' 2>/dev/null | sort | uniq -c \
          | awk '$1 < 3 {printf "      %s (%d used)\n", $2, $1}' >&2
        die "${GKE_ZONE} is at the per-zone cluster limit (${used}/3) and the clusters there
  belong to other sessions. Set GKE_ZONE to a zone with room, or delete one of yours."
      fi
      # (b) the regional disk quota, measured rather than assumed.
      local region need have quota
      region="${GKE_ZONE%-*}"
      # The quota is chosen by disk type -- see GKE_DISK_TYPE at the top. Reading
      # SSD_TOTAL_GB for a pd-standard cluster would refuse it for a limit it doesn't spend.
      quota=$(gke_disk_quota_metric "$GKE_DISK_TYPE") \
        || die "GKE_DISK_TYPE=${GKE_DISK_TYPE} is not one of pd-balanced, pd-ssd, pd-extreme,
  pd-standard, so there is no way to know which regional quota it spends."
      need=$(( GKE_NODES * GKE_DISK_GB ))
      # `describe` has no --filter and its value() form emits every metric on ONE line
      # joined by ';', so a per-row awk match can never fire -- the first version of this
      # guard could not have refused anything. --flatten gives one row per quota.
      have=$(gcloud compute regions describe "$region" --project "$GKE_PROJECT" \
               --flatten='quotas[]' \
               --format='csv[no-heading](quotas.metric,quotas.limit,quotas.usage)' 2>/dev/null \
             | LC_ALL=C awk -F, -v q="$quota" '$1==q{printf "%d", $2-$3}')
      if [ -z "$have" ]; then
        echo "    could not read ${quota} for ${region}; proceeding, but a quota failure"
        echo "    here will look like a cluster defect rather than a limit"
      else
        echo "    ${region} ${quota} headroom ${have}GB, this cluster needs ${need}GB (${GKE_DISK_TYPE})"
        if [ "$have" -lt "$need" ]; then
          die "regional ${quota} quota in ${region} has ${have}GB free and this cluster needs
  ${need}GB (${GKE_NODES} nodes x ${GKE_DISK_GB}GB ${GKE_DISK_TYPE}). The per-zone cluster count was fine;
  the REGION is full. Pick a zone in another region, lower GKE_NODES or GKE_DISK_GB, or
  set GKE_DISK_TYPE=pd-standard to spend DISKS_TOTAL_GB instead, or
  wait for another session to tear down. Failing before the create, because a create that
  fails this way leaves a cluster in ERROR state still holding quota."
        fi
      fi

      # Resolve the newest available patch of the REQUIRED minor, and refuse if it is gone
      # rather than letting GKE pick.
      local ver
      ver=$(gcloud container get-server-config --zone "$GKE_ZONE" --project "$GKE_PROJECT" \
              --format='value(validMasterVersions)' 2>/dev/null \
            | tr ';' '\n' | grep "^${GKE_K8S_MINOR}\." | head -1)
      [ -n "$ver" ] || die "GKE in ${GKE_ZONE} offers no ${GKE_K8S_MINOR}.x master version,
  and the chart requires ${GKE_K8S_MINOR} (see NODE_IMAGE). Choose another zone, or raise
  GKE_K8S_MINOR once the chart supports a newer one."
      echo "    version ${ver}, ${GKE_NODES}x${GKE_MACHINE} in ${GKE_ZONE}, ${GKE_DISK_GB}GB ${GKE_DISK_TYPE} boot disk"
      # --disk-size IS LOAD-BEARING AND WAS MISSING. GKE_DISK_GB fed the SSD quota
      # preflight above and nothing else, so the preflight was computing a number the
      # create did not honour: with GKE_DISK_GB=50 and GKE_NODES=2 the guard computed
      # 100GB, compared it against 118GB of headroom, passed -- and the create then asked
      # for GKE's DEFAULT 100GB per node, 200GB, and died inside the node pool with
      # `Quota 'SSD_TOTAL_GB' exceeded. Limit: 500.0 in region europe-west3`.
      #
      # Worse than a guard that passes on an empty set, which is the other shape found
      # today: this guard did its arithmetic correctly and was MIS-CALIBRATED, in the one
      # direction that admits exactly what it exists to refuse. A variable named for a
      # thing it does not set reads as configuration at every call site.
      if ! gcloud container clusters create "$CLUSTER" \
             --project "$GKE_PROJECT" --zone "$GKE_ZONE" \
             --cluster-version "$ver" --num-nodes "$GKE_NODES" --machine-type "$GKE_MACHINE" \
             --disk-size "$GKE_DISK_GB" --disk-type "$GKE_DISK_TYPE" \
             --no-enable-autoupgrade --no-enable-autorepair \
             --labels=owner=aruba-provider-kog,purpose=pin-verify; then
        # A FAILED create still leaves a cluster object -- in ERROR state, holding its
        # node quota. Measured 2026-11-13: an SSD-quota failure left aruba-pin-0640 at
        # status=ERROR with 2 nodes, and because the run had KEEP=1 nothing removed it.
        # Delete it here regardless of KEEP: a half-built cluster has no debugging value
        # beyond the error text already printed above, and leaving it starves the next
        # run of the same quota.
        if cluster_exists; then
          echo "    create failed and a cluster object exists; deleting it regardless of KEEP=${KEEP}"
          cluster_delete
        fi
        die "gcloud container clusters create failed"
      fi
      # get-credentials writes to $KUBECONFIG, which is the ISOLATED file -- so the GKE
      # context lands in the same private file kind used, and ~/.kube/config is never touched.
      gke_credentials
      ;;
  esac
}

cluster_delete() {
  case "$CLUSTER_PROVIDER" in
    kind) kind delete cluster --name "$CLUSTER" --kubeconfig "$PIN_KUBECONFIG" >/dev/null 2>&1 ;;
    gke)  gcloud container clusters delete "$CLUSTER" --project "$GKE_PROJECT" \
            --zone "$GKE_ZONE" --quiet >/dev/null 2>&1 ;;
  esac
}

cleanup() {
  if [ "$CLUSTER_PROVIDER" = "existing" ]; then
    printf '\n%s was not created by this script and is not deleted.\n' "$CTX"
    printf 'Anything this run installed is still there.\n'
    if [ "$KEEP" = "0" ]; then
      rm -f "$PIN_KUBECONFIG"
    else
      printf 'its private kubeconfig: %s\n' "$PIN_KUBECONFIG"
    fi
  elif [ "$KEEP" = "0" ]; then
    say "deleting cluster ${CLUSTER}"
    cluster_delete
    rm -f "$PIN_KUBECONFIG"
  elif cluster_exists; then
    printf '\ncluster %s left up (KEEP=0 to delete it)\n' "$CLUSTER"
    printf 'its kubeconfig: %s\n' "$PIN_KUBECONFIG"
    printf 'reach it with: KUBECONFIG=%s kubectl --context %s get nodes\n' \
           "$PIN_KUBECONFIG" "$CTX"
  else
    # KEEP=1 but there is nothing to keep. Saying "left up" here sent the first GKE run's
    # reader looking for a cluster whose create had 403'd four lines earlier.
    printf '\ncluster %s does NOT exist -- nothing was left up\n' "$CLUSTER"
  fi
}
trap cleanup EXIT

REQUIRED_BINS=(helm kubectl python3)
case "$CLUSTER_PROVIDER" in
  kind) REQUIRED_BINS+=(kind) ;;
  gke)  REQUIRED_BINS+=(gcloud) ;;
esac
for bin in "${REQUIRED_BINS[@]}"; do
  command -v "$bin" >/dev/null || die "$bin is not on PATH"
done

# THE CHAIN'S REQUIRED VARS, CHECKED BEFORE ANYTHING IS CREATED.
#
# ga_chain.py refuses a chain whose `vars` declare an empty value that the environment does
# not supply -- that is how a secret reaches a run without being committed. But it refuses
# at chain time, which on this script's path is AFTER a GKE cluster exists, the oasgen stack
# is installed and the credential has been copied. Measured 2026-11-18: a reconcile run at
# 0.83.1 built the cluster, installed the stack, asserted the auth CRDs, and only then died
# on an unset PROJECT -- spending a cluster, and a window a colleague had granted for the
# credential read, on a variable that was knowably absent before the first API call.
#
# So the same resolution ga_chain.py performs (NAME or GA_NAME, empty means required) runs
# here, in preflight. Skipped when SKIP_CHAIN=1, because then no chain runs and the vars
# are genuinely not needed.
if [ "${SKIP_CHAIN:-0}" != "1" ]; then
  missing_vars="$(CHAIN="$CHAIN" python3 -I -c '
import os, sys, yaml
chain = yaml.safe_load(open(os.environ["CHAIN"]))
variables = dict(chain.get("vars", {}))
for k in list(variables):
    if k in os.environ:
        variables[k] = os.environ[k]
    elif ("GA_" + k) in os.environ:
        variables[k] = os.environ["GA_" + k]
print(" ".join(k for k, v in variables.items() if v in (None, "")))
')" || die "could not read the chain vars from ${CHAIN}"
  if [ -n "$missing_vars" ]; then
    die "chain $(basename "$CHAIN") needs these vars from the environment and they are unset:
    ${missing_vars}
    Export each as <NAME> or GA_<NAME> and re-run. Refusing BEFORE creating a cluster,
    because ga_chain.py would refuse after one exists -- which is how a run once spent a
    GKE cluster and a credential window on an unset PROJECT."
  fi
fi
# Distinguish "the credential is absent" from "the source cluster did not answer".
# These are different problems with different fixes, and `>/dev/null 2>&1 || die`
# reported both as the first: the evidence cluster's apiserver intermittently returns
#     Unable to connect to the server: net/http: TLS handshake timeout
# under load, and a run aborted claiming the credential did not exist while it was
# sitting there, 9 days old, two keys. The third instance today of a check that cannot
# tell a failed question from a negative answer -- see docs/coverage.md, "What does
# not count as evidence".
#
# stderr is CAPTURED rather than discarded, so the message can be shown and matched.
if [ "$CRED_SOURCE" = "copy" ]; then
src_err=$(kubectl --kubeconfig "$SRC_KUBECONFIG" --context "$SRC_CTX" \
  get secret aruba-client-credentials -n krateo-system 2>&1 >/dev/null)
if [ -n "$src_err" ]; then
  case "$src_err" in
    *NotFound*|*"not found"*)
      die "no aruba-client-credentials in ${SRC_CTX}/krateo-system to copy
  The credential is genuinely absent. Create it with scripts/eso-bootstrap.sh." ;;
    *)
      die "could not ASK ${SRC_CTX} whether aruba-client-credentials exists:
    ${src_err}
  This is not the same as the credential being missing. The evidence cluster's
  apiserver is unreachable or overloaded -- check it is running and retry." ;;
  esac
fi
else
  say "CRED_SOURCE=${CRED_SOURCE} -- not reading ${SRC_CTX}; an operator creates the
    credential in the new cluster instead"
fi

case "$CLUSTER_PROVIDER" in
  kind)     say "creating ${CLUSTER} on ${NODE_IMAGE}" ;;
  gke)      say "creating ${CLUSTER} on GKE in ${GKE_PROJECT}" ;;
  existing) say "attaching to ${CTX}"; existing_credentials ;;
esac
wait_for_load
if cluster_exists; then
  echo "    already exists, reusing"
  if [ "$CLUSTER_PROVIDER" = "existing" ]; then
    refuse_existing_stack
  fi
  if [ "$CLUSTER_PROVIDER" = "gke" ]; then
    gke_credentials
  fi
else
  cluster_create
fi

say "installing external-secrets ${ESO_VERSION}"
helm --kube-context "$CTX" repo add external-secrets \
  https://charts.external-secrets.io >/dev/null 2>&1
helm --kube-context "$CTX" repo update external-secrets >/dev/null 2>&1
helm --kube-context "$CTX" upgrade --install external-secrets \
  external-secrets/external-secrets --version "$ESO_VERSION" \
  --namespace external-secrets --create-namespace --wait --timeout 5m \
  || die "external-secrets install failed"

if [ "$CRED_SOURCE" = "bootstrap" ]; then
  kubectl --context "$CTX" create namespace krateo-system >/dev/null 2>&1
  say "WAITING FOR THE CLIENT CREDENTIAL -- run this in another terminal"
  cat <<EOM

    KUBECONFIG=${PIN_KUBECONFIG} KUBE_CONTEXT=${CTX} scripts/eso-bootstrap.sh

  KUBECONFIG is part of that line, not decoration: this script keeps the cluster in an
  ISOLATED kubeconfig so it never writes ~/.kube/config, so a plain kubectl in another
  shell cannot see this cluster at all. Without it eso-bootstrap.sh would target
  whatever that shell's current context happens to be -- which is the one mistake here
  with a real blast radius.

  It prompts for client_id and client_secret on the terminal, verifies them against
  Aruba BEFORE storing (so a typo fails now rather than every 20 minutes), and applies
  the two labels ESO requires. The secret never reaches disk, argv or any log -- which
  is why this script cannot do it for you.

  Waiting up to ${CRED_WAIT}s. Ctrl-C is safe; the cluster is already built.

EOM
  cred_deadline=$(( $(date +%s) + CRED_WAIT ))
  until kubectl --context "$CTX" get secret aruba-client-credentials -n krateo-system \
          -o name >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$cred_deadline" ]; then
      die "no aruba-client-credentials in ${CTX}/krateo-system after ${CRED_WAIT}s.
  The cluster is built and ESO is installed, so nothing is lost: run eso-bootstrap.sh
  and re-run this script, or raise CRED_WAIT."
    fi
    sleep 10
  done
  echo "    credential present"
else
say "copying the client credential from ${SRC_CTX} (never touches disk)"
kubectl --context "$CTX" create namespace krateo-system >/dev/null 2>&1
# -o yaml straight into apply. The pipe is the point: the secret is never written to a
# file, never passed as an argument, and never echoed.
kubectl --kubeconfig "$SRC_KUBECONFIG" --context "$SRC_CTX" \
  get secret aruba-client-credentials -n krateo-system -o yaml \
  | python3 -c '
import sys, yaml
d = yaml.safe_load(sys.stdin)
m = d["metadata"]
for k in ("resourceVersion", "uid", "creationTimestamp", "managedFields",
          "ownerReferences", "selfLink", "generation"):
    m.pop(k, None)
# The labels are load-bearing: ESO caches only labelled Secrets, and the webhook
# provider needs its own. Copying without them yields a bare "not found".
labels = m.setdefault("labels", {})
labels["reconcile.external-secrets.io/managed"] = "true"
labels["external-secrets.io/type"] = "webhook"
yaml.safe_dump(d, sys.stdout)
' | kubectl --context "$CTX" apply -f - >/dev/null || die "credential copy failed"
echo "    copied"
fi

say "applying the ESO store and the token ExternalSecret"
kubectl --context "$CTX" apply -f eso/clustersecretstore.yaml -f eso/externalsecret.yaml \
  || die "eso manifests failed"
echo "    waiting for ESO to mint a token"
for i in $(seq 1 40); do
  if kubectl --context "$CTX" get secret arubacloud-token -n default \
       -o jsonpath='{.data.token}' 2>/dev/null | grep -q .; then
    echo "    arubacloud-token present after ${i} checks"; break
  fi
  sleep 15
  [ "$i" = 40 ] && die "ESO never produced arubacloud-token -- check the credential"
done

if [ "$WITH_SNOWPLOW" = "1" ]; then
  # authn FIRST, and its CRDs before it. Not optional and not ours to skip:
  # snowplow's seed-authn.yaml renders a serviceaccount.authn.krateo.io CR with no
  # opt-in flag, and its own comment says the chart "FAILS TO INSTALL on a cluster
  # lacking the krateo-authn-crd ... That is INTENDED -- the platform install
  # pipeline sequences authn BEFORE snowplow". pin_verify builds a minimal cluster
  # rather than running that pipeline, so it has to sequence them itself.
  say "installing authn-crds ${AUTHN_VERSION} (snowplow's hard dependency)"
  helm --kube-context "$CTX" upgrade --install authn-crds \
    oci://ghcr.io/krateo-platformops/charts/authn-crds --version "$AUTHN_VERSION" \
    --namespace krateo-system --create-namespace --wait --timeout 5m \
    >/dev/null || die "authn-crds install failed"
  # authn IS REQUIRED. An earlier version of this script said it was not, on the
  # strength of snowplow coming up 1/1 with readyz=200 and only the CRDs present.
  # That tested whether snowplow STARTS, not whether it ANSWERS. When the CloudServer
  # chain finally drove the path, snowplow refused the only endpoint we use:
  #     resolving delete RESTAction .../cloudserver-delete:
  #     snowplow returned 401: {"message":"missing authorization header","code":401}
  # /call needs an authn-issued token. Without authn every *ApiRef delegation fails
  # and the CR wedges on its finalizer -- correctness, not latency.
  say "generating authn's RSA signing key"
  # The chart mounts this Secret and does NOT create it; the platform installer
  # normally does. Its format is documented in authn's own values.yaml, so none of
  # this is guesswork: a PEM-encoded RSA private key (RS256) under the key
  # private.pem, mounted at jwt.mountPath and read as JWT_SIGN_KEY_FILE.
  #
  # Generated into a shell variable and piped to the apiserver -- it never reaches
  # disk, argv or this log, the same handling as the Aruba credential. A throwaway
  # key for a throwaway cluster: it signs tokens only snowplow in this cluster
  # validates, via the JWKS authn publishes from the matching public key.
  AUTHN_KEY="$(openssl genrsa 2048 2>/dev/null)"
  [ -n "$AUTHN_KEY" ] || die "could not generate an RSA key -- is openssl present?"
  kubectl --context "$CTX" create secret generic authn-jwt-signing-key \
    -n krateo-system --from-literal=private.pem="$AUTHN_KEY" \
    --dry-run=client -o yaml | kubectl --context "$CTX" apply -f - >/dev/null \
    || die "could not create the authn signing-key Secret"
  unset AUTHN_KEY

  say "installing authn ${AUTHN_VERSION}"
  helm --kube-context "$CTX" upgrade --install authn \
    oci://ghcr.io/krateo-platformops/charts/authn --version "$AUTHN_VERSION" \
    --namespace krateo-system --create-namespace --wait --timeout 10m \
    --set service.type=ClusterIP \
    >/dev/null || die "authn install failed"

  AUTHN_SVC="$(kubectl --context "$CTX" get svc -n krateo-system \
    -l app.kubernetes.io/name=authn -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
  [ -n "$AUTHN_SVC" ] || die "authn installed but no service found to point RDC at"
  AUTHN_PORT="$(kubectl --context "$CTX" get svc -n krateo-system "$AUTHN_SVC" \
    -o jsonpath='{.spec.ports[0].port}')"
  AUTHN_URL="http://${AUTHN_SVC}.krateo-system.svc.cluster.local:${AUTHN_PORT}"
  say "  authn at ${AUTHN_URL}"

  say "installing snowplow-crds ${SNOWPLOW_VERSION} (defines kind: RESTAction)"
  helm --kube-context "$CTX" upgrade --install snowplow-crds \
    oci://ghcr.io/krateo-platformops/charts/snowplow-crds --version "$SNOWPLOW_VERSION" \
    --namespace krateo-system --create-namespace --wait --timeout 5m \
    >/dev/null || die "snowplow-crds install failed"
  say "installing snowplow ${SNOWPLOW_VERSION} (CloudServer's *ApiRef dependency)"
  say "  ClusterIP (kind has no LB); first boot prewarms for ~8m before readiness"
  helm --kube-context "$CTX" upgrade --install snowplow \
    oci://ghcr.io/krateo-platformops/charts/snowplow --version "$SNOWPLOW_VERSION" \
    --namespace krateo-system --create-namespace --wait --timeout 15m \
    --set service.type=ClusterIP \
    >/dev/null || die "snowplow install failed"
  # The service RDC must call. Named explicitly rather than guessed: a wrong URL
  # fails at delegation time, deep inside a chain, with a live resource already made.
  SNOWPLOW_SVC="$(kubectl --context "$CTX" get svc -n krateo-system \
    -l app.kubernetes.io/name=snowplow -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
  [ -n "$SNOWPLOW_SVC" ] || die "snowplow installed but no service found to point RDC at"
  SNOWPLOW_PORT="$(kubectl --context "$CTX" get svc -n krateo-system "$SNOWPLOW_SVC" \
    -o jsonpath='{.spec.ports[0].port}')"
  SNOWPLOW_URL="http://${SNOWPLOW_SVC}.krateo-system.svc.cluster.local:${SNOWPLOW_PORT}"
  say "  snowplow at ${SNOWPLOW_URL}"

  # Which BITS actually ran. imageID carries the digest the kubelet resolved the tag
  # to, so this is the only statement about the image that survives a tag being
  # moved. Reported always; fatal only when SNOWPLOW_DIGEST names an expectation.
  SP_RUNNING="$(kubectl --context "$CTX" get pods -n krateo-system \
    -l app.kubernetes.io/name=snowplow \
    -o jsonpath='{.items[0].status.containerStatuses[0].imageID}' 2>/dev/null)"
  echo "    running image: ${SP_RUNNING:-<unknown>}"
  if [ -n "$SNOWPLOW_DIGEST" ]; then
    sp_matched=""
    for want in $SNOWPLOW_DIGEST; do
      case "$SP_RUNNING" in *"$want"*) sp_matched="$want"; break ;; esac
    done
    if [ -n "$sp_matched" ]; then
      echo "    digest MATCHES ${sp_matched}"
    else
      die "snowplow is NOT running any accepted digest
    accepted: ${SNOWPLOW_DIGEST}
    running : ${SP_RUNNING:-<unknown>}
  Refusing to report a result attributed to bits that did not run."
    fi
  fi
fi

if [ "$WITH_SNOWPLOW" = "1" ]; then
  say "building the Snowplow endpoint Secret from the ESO-minted token"
  # restactions/compute/endpoint.yaml ships with REPLACE_WITH_ARUBA_JWT, because a
  # live token must never be committed. Built here from the Secret ESO just minted,
  # piped cluster-internally, so the token touches neither disk nor argv nor this
  # log -- the same handling as the client credential above.
  SP_TOKEN="$(kubectl --context "$CTX" get secret arubacloud-token -n default \
    -o jsonpath='{.data.token}' | base64 --decode)"
  [ -n "$SP_TOKEN" ] || die "arubacloud-token is present but empty"
  kubectl --context "$CTX" create secret generic arubacloud-endpoint \
    -n krateo-system \
    --from-literal=server-url="$ARUBA_API" \
    --from-literal=token="$SP_TOKEN" \
    --dry-run=client -o yaml | kubectl --context "$CTX" apply -f - >/dev/null \
    || die "could not create the arubacloud-endpoint Secret"
  unset SP_TOKEN
  say "applying the CloudServer RESTActions"
  # NAMED FILES, never `-f restactions/compute/`. That directory also contains
  # endpoint.yaml -- the Secret, shipping `token: REPLACE_WITH_ARUBA_JWT` because a
  # live token must never be committed -- so a directory apply OVERWRITES the
  # endpoint Secret built from the ESO token eight lines above, with the placeholder.
  #
  # It used to do exactly that, behind `>/dev/null 2>&1 ||` with a named-file apply as
  # the fallback. The first command SUCCEEDS (every file is valid), so the fallback
  # never ran, the clobber was silent, and the swallowed stderr meant there was
  # nothing to notice. A delegated call would then authenticate to snowplow correctly
  # and fail at Aruba with a bogus bearer token -- an auth failure two layers from
  # its cause.
  #
  # Found by an audit prompted by a peer's finding about checks that cannot fail:
  # `|| fallback` with stderr discarded is not a safety net, it is a way to not know.
  for f in restactions/compute/cloudserver-create.restaction.yaml \
           restactions/compute/cloudserver-update.restaction.yaml \
           restactions/compute/cloudserver-delete.restaction.yaml; do
    kubectl --context "$CTX" apply -n krateo-system -f "$f" >/dev/null \
      || die "RESTAction ${f} failed to apply -- expected kind RESTAction (templates.krateo.io/v1) from snowplow-crds"
  done
  # And prove the Secret still holds a real token rather than the placeholder, because
  # the whole point of the above is that this can be clobbered without a word.
  if kubectl --context "$CTX" get secret arubacloud-endpoint -n krateo-system \
       -o jsonpath='{.data.token}' 2>/dev/null | base64 --decode \
       | grep -q 'REPLACE_WITH_ARUBA_JWT'; then
    die "the arubacloud-endpoint Secret holds the committed PLACEHOLDER, not a live token"
  fi
fi

HELM_SETS=()
if [ -n "$PROVIDER_IMAGE" ] || [ -n "$RDC_IMAGE" ]; then
  [ "$CLUSTER_PROVIDER" = "kind" ] || die "PROVIDER_IMAGE/RDC_IMAGE need a node to side-load
  into and only kind has one -- the image would have to go through a registry the cluster can
  pull from. Refusing, rather than installing the RELEASED image and reporting the run as a
  local build. Use CLUSTER_PROVIDER=kind for local-image runs."
  say "loading locally built images into the kind node"
  for ref in "$PROVIDER_IMAGE" "$RDC_IMAGE"; do
    [ -n "$ref" ] || continue
    kind load docker-image "$ref" --name "$CLUSTER" >/dev/null \
      || die "kind load failed for ${ref} -- is it built?"
    echo "    loaded ${ref}"
  done
  [ -n "$PROVIDER_IMAGE" ] && img_sets image "$PROVIDER_IMAGE"
  [ -n "$RDC_IMAGE" ] && img_sets rdc.image "$RDC_IMAGE"
fi
if [ "$RDC_DEBUG" != "0" ]; then
  # --set-string, not --set: the values schema types rdc.env as string=>string, and
  # plain --set coerces `true` to a boolean, which the chart then rejects --
  #   at '/rdc/env/REST_CONTROLLER_DEBUG': got boolean, want string
  HELM_SETS+=(--set-string rdc.env.REST_CONTROLLER_DEBUG=true)
fi
if [ "$WITH_SNOWPLOW" = "1" ]; then
  # RDC's -snowplow-url defaults to the URL_SNOWPLOW env var, and EMPTY MEANS
  # DISABLED -- mutate_restaction.go then hard-errors on any *ApiRef. No chart sets
  # it (docs/adversarial-review.md row 3), which is the whole reason CloudServer's
  # RESTActions had never run anywhere.
  HELM_SETS+=(--set-string "rdc.env.URL_SNOWPLOW=${SNOWPLOW_URL}")
  # URL_AUTHN as well, and BOTH are required. Setting only URL_SNOWPLOW gets RDC as
  # far as reaching snowplow and no further -- /call then answers
  #     401 {"message":"missing authorization header"}
  # because RDC has nowhere to obtain the token snowplow demands. Our own
  # docs/adversarial-review.md row 3 says the chart sets "neither URL_SNOWPLOW nor
  # URL_AUTHN", and docs/ga-plan.md carries it as an explicit task; I wired one of
  # the two and spent a cluster build rediscovering the other.
  HELM_SETS+=(--set-string "rdc.env.URL_AUTHN=${AUTHN_URL}")
  # ...and the projected ServiceAccount TOKEN, which is the third prerequisite and
  # the only one no amount of env-var configuration reaches. RDC does not
  # authenticate as a human. It reads an AUDIENCE-BOUND projected token from
  #     /var/run/secrets/krateo.io/serviceaccount/token     (RDC DefaultTokenPath)
  # and POSTs it to authn's /serviceaccount/login to be exchanged for the JWT it
  # then presents to snowplow, re-reading the file on each cache miss because
  # projected tokens rotate on disk. The chart mounts NOTHING there -- rdc.volumes
  # and rdc.volumeMounts are both [] in values.yaml -- so with both URLs set and no
  # mount the exchange fails before snowplow is ever reached:
  #     reading projected service account token ".../token": no such file or directory
  #
  # The audience MUST be "authn": authn verifies the token with a Kubernetes
  # TokenReview, which enforces the audience, so the pod's default token is refused
  # even though it is a perfectly valid token. mountPath is the DIRECTORY and the
  # projected source's `path` is the filename, which together make the path above.
  #
  # --set-json, not --set: these are arrays of objects and --set cannot express one.
  # values.schema.json types both as {"type":"array","items":{"type":"object"}}.
  HELM_SETS+=(--set-json 'rdc.volumes=[{"name":"authn-token","projected":{"sources":[{"serviceAccountToken":{"audience":"authn","expirationSeconds":3600,"path":"token"}}]}}]')
  HELM_SETS+=(--set-json 'rdc.volumeMounts=[{"name":"authn-token","mountPath":"/var/run/secrets/krateo.io/serviceaccount","readOnly":true}]')
fi

if [ -n "$CHART_SRC" ]; then
  say "installing oasgen-provider from ${CHART_SRC} -- NOT A RELEASED STACK"
  echo "    overrides: ${HELM_SETS[*]:-none}"
  CRDS_CHART="${CHART_SRC}/oasgen-provider-crds"
  PROV_CHART="${CHART_SRC}/oasgen-provider"
  VERSION_ARGS=()
else
  say "installing oasgen-provider ${PIN} (RELEASED images, no overrides)"
  CRDS_CHART="oci://ghcr.io/krateo-platformops/charts/oasgen-provider-crds"
  PROV_CHART="oci://ghcr.io/krateo-platformops/charts/oasgen-provider"
  VERSION_ARGS=(--version "$PIN")
fi
# upgrade --install, not install: this script reuses an existing cluster when one is
# already there, and a plain install then fails with "cannot re-use a name that is
# still in use". The whole point is that it can be run again.
helm --kube-context "$CTX" upgrade --install oasgen-provider-crds \
  "$CRDS_CHART" ${VERSION_ARGS[@]+"${VERSION_ARGS[@]}"} \
  --namespace krateo-system --create-namespace --wait \
  || die "crds chart failed"
# Back to --timeout 5m. oasgen-provider#271 shipped in 0.41.0: the runtime stage was
# `FROM golang:1.26-trixie`, a whole Go toolchain, for two CGO_ENABLED=0 binaries that
# never shell out. It is distroless now.
#
# Measured from the registry manifests, which is what actually crosses the wire --
# compressed layer bytes, not the on-disk size `docker images` reports:
#
#   oasgen-provider:0.41.0  arm64    32 MB / 16 layers
#   oasgen-provider:0.41.0  amd64    36 MB / 16 layers
#   oasgen-provider:0.36.0  arm64   316 MB / 11 layers
#
# So ~10x less on the wire here, not the 2.8x that 331->117 MB implies; 117 MB is the
# uncompressed figure. PREDICTION ON RECORD, so this is falsifiable: if bandwidth was
# the dominant term, 32 MB should pull in roughly 27s against the 4m29s measured for
# 316 MB -- and snowplow independently gives 23 MB in 18.6s, which is the same rate.
# If it still takes minutes, bandwidth was NOT the dominant term, layer count went
# 11 -> 16, and that is a new finding to take back to #271 rather than a reason to
# raise this number again.
#
# One operational consequence of distroless, because it cost me a diagnostic: there is
# no shell, so `kubectl exec <pod> -- env` no longer works on a generated controller.
# Read the env off the pod spec and the ConfigMap behind envFrom instead.
#
# The 0.36.0 measurement that made #271 diagnosable, kept because it is the evidence:
#
#   oasgen-provider:0.36.0   331229426 bytes   pulled in 4m29.113s   <-- timed out at 5m
#   snowplow:1.12.57          23209366 bytes   pulled in    18.615s
#   authn:0.27.3              14224445 bytes   pulled in     6.514s
#
# The deployment was Ready about a minute after helm gave up, so the symptom was
# `Error: context deadline exceeded` against a chart that was in fact fine -- which
# reads exactly like a broken release and is not one. A reused cluster has the image
# cached and installs in seconds; it is only the first pull of a new pin that is slow,
# so this bites precisely when the pin moves, which is when it is most confusing.
helm --kube-context "$CTX" upgrade --install oasgen-provider \
  "$PROV_CHART" ${VERSION_ARGS[@]+"${VERSION_ARGS[@]}"} ${HELM_SETS[@]+"${HELM_SETS[@]}"} \
  --namespace krateo-system --wait --timeout 5m \
  || die "provider chart failed"

say "images actually running (this is the whole point of the exercise)"
kubectl --context "$CTX" get deploy -n krateo-system \
  -o jsonpath='{range .items[*]}    {.metadata.name}{"\t"}{.spec.template.spec.containers[0].image}{"\n"}{end}'

say "applying OAS ConfigMaps and RestDefinitions"
# -n krateo-system is not decoration: the manifests declare no namespace, and oasgen
# deploys each generated controller into its RestDefinition's namespace.
kubectl --context "$CTX" apply -n krateo-system -f configmaps/ >/dev/null \
  || die "configmaps failed"
[ "$RESTDEFS_DIR" = "restdefinitions/" ] || say "RestDefinitions from ${RESTDEFS_DIR}"

# ONLY the RestDefinitions this chain needs, by default.
#
# Applying all 36 spawns 36 controller Deployments, and a single kind node cannot
# bring them up together: pods wedge in ContainerCreating with
#     Timeout waiting for systemd to create kubelet-kubepods-besteffort-pod<...>.slice
# and it gets WORSE while you wait -- 29 stuck, not 29 draining. The node is not
# short of CPU or memory when this happens (36% and 27% allocated), so it reads like
# a provider fault and is not one. One chain never needs more than a handful.
#
# RESTDEFS_SCOPE=all restores applying every definition, which is what CI's smoke
# test wants: there, applying all of them IS the test.
RESTDEFS_SCOPE="${RESTDEFS_SCOPE:-chain}"

say "waiting for the controllers ${CHAIN} needs"
# Derived from the chain itself rather than hardcoded, so this works for any chain
# passed in CHAIN. A hardcoded list silently waits for the wrong controllers the
# moment the chain changes, and then times out for a reason that looks like a
# provider fault.
KINDS=$(python3 -c "
import sys, yaml
c = yaml.safe_load(open('$CHAIN'))
print(' '.join(sorted({r['kind'].lower() for r in (c.get('resources') or [])})))
") || die "could not read kinds from $CHAIN"
echo "    kinds: ${KINDS}"

if [ "$RESTDEFS_SCOPE" = "all" ]; then
  # -R: restdefinitions/ is one directory per provider, and without it kubectl
  # refuses the directory outright ("recognized file extensions are ...").
  say "applying EVERY RestDefinition (RESTDEFS_SCOPE=all)"
  kubectl --context "$CTX" apply -n krateo-system -R -f "$RESTDEFS_DIR" >/dev/null \
    || die "restdefinitions failed"
else
  # The kind -> file mapping is read from each file's spec.resource.kind, NOT from
  # its filename, so renaming a generated file cannot silently drop a definition the
  # chain needs. Values arrive through the environment rather than being interpolated
  # into the program text: KINDS is shell-built, and quoting it into a Python literal
  # is how this got written wrong the first time.
  RD_FILES=$(KINDS="$KINDS" RESTDEFS_DIR="$RESTDEFS_DIR" python3 -c '
import glob, os, sys, yaml
wanted = {k.strip().lower() for k in os.environ["KINDS"].split()}
hits, seen = [], set()
for f in sorted(glob.glob(os.path.join(os.environ["RESTDEFS_DIR"], "**", "*.yaml"), recursive=True)):
    for doc in yaml.safe_load_all(open(f)):
        if not doc or doc.get("kind") != "RestDefinition":
            continue
        k = ((doc.get("spec") or {}).get("resource") or {}).get("kind", "")
        if k.lower() in wanted:
            hits.append(f)
            seen.add(k.lower())
missing = wanted - seen
if missing:
    sys.stderr.write("no RestDefinition declares kind(s): " + ", ".join(sorted(missing)) + "\n")
    sys.exit(1)
print("\n".join(hits))
') || die "could not map the chain's kinds onto RestDefinitions in ${RESTDEFS_DIR}"
  say "applying only what the chain needs, not every definition"
  printf '%s\n' "$RD_FILES" | sed 's|^|    |'
  # One -f per file: a chain's definitions live in different provider directories.
  APPLY_ARGS=()
  while IFS= read -r f; do [ -n "$f" ] && APPLY_ARGS+=(-f "$f"); done <<< "$RD_FILES"
  kubectl --context "$CTX" apply -n krateo-system "${APPLY_ARGS[@]}" >/dev/null \
    || die "restdefinitions failed"
fi

for kind in $KINDS; do
  for i in $(seq 1 40); do
    # Anchored on `-<kind>-controller$`: a bare `-vpc` also matches
    # `-vpcpeering-controller`, and `head -1` would then wait on the wrong one.
    d=$(kubectl --context "$CTX" get deploy -n krateo-system -o name 2>/dev/null \
        | grep -i -- "-${kind}-controller$" | head -1)
    if [ -n "$d" ] && kubectl --context "$CTX" rollout status "$d" -n krateo-system \
         --timeout=20s >/dev/null 2>&1; then
      echo "    ${kind}: $(basename "$d") ready"; break
    fi
    sleep 15
    [ "$i" = 40 ] && die "no ready controller for ${kind} after 10m"
  done
done

if [ "$WITH_SNOWPLOW" = "1" ]; then
  say "granting each delegating controller an authn identity"
  # The fourth prerequisite, and the only one that is a Kubernetes OBJECT rather than
  # a setting. authn does not trust a ServiceAccount token merely because it verifies.
  # It looks for a serviceaccount.authn.krateo.io ServiceAccount CR in its OWN
  # namespace whose spec.serviceAccountRef matches the calling SA --
  #     "The CR's existence is the allowlist; an SA with no matching ServiceAccount
  #      CR cannot exchange"
  # -- which is the CRD's own schema description, not an inference. With no CR the
  # exchange is 403 at authn and RDC never reaches snowplow at all.
  #
  # Two things here cost a cluster build each to learn, so they are written down:
  #
  #   * the issued USERNAME is the CR's metadata.name, NOT the ServiceAccount's name.
  #     That username is also what names the <username>-clientconfig Secret authn
  #     writes on a successful login, and snowplow reads that Secret to act on the
  #     apiserver AS this identity (CN=username, O=groups). Nobody creates it by
  #     hand; if it is absent after a delegated call, the LOGIN failed -- look in
  #     authn's log, not snowplow's.
  #
  #   * "authn never authors RBAC" (same schema). The groups become the client
  #     certificate's O=, so ordinary RBAC bound to the group is what lets snowplow
  #     read the RESTActions and their endpointRef Secret. Missing RBAC surfaces as
  #     an authorization error from snowplow, NOT as a 401 -- a different symptom
  #     from every other step here, which is the point of separating them.
  #
  # One identity per DELEGATING resource, derived from the RestDefinitions rather
  # than hardcoded, so a resource that gains an *ApiRef later is covered without
  # anyone remembering this block exists.
  DELEGATING=$(python3 -c "
import glob, os, yaml
kinds = set()
for f in glob.glob(os.path.join('${RESTDEFS_DIR}', '**', '*.yaml'), recursive=True):
    txt = open(f).read()
    if 'ApiRef' not in txt:
        continue
    for doc in yaml.safe_load_all(txt):
        if not doc or doc.get('kind') != 'RestDefinition':
            continue
        res = ((doc.get('spec') or {}).get('resource')) or {}
        if any(k.endswith('ApiRef') for k in res):
            kinds.add(res['kind'])
print(' '.join(sorted(kinds)))
") || die "could not read the delegating kinds from ${RESTDEFS_DIR}"
  echo "    delegating kinds: ${DELEGATING:-none}"

  # The group's RBAC, once. Narrow on purpose: snowplow resolves RESTActions and
  # reads the one endpoint Secret they reference. A wildcard on secrets would hide
  # the moment a new RESTAction starts reading a credential nobody authorised.
  if [ -n "$DELEGATING" ]; then
    kubectl --context "$CTX" apply -f - >/dev/null <<'RBAC' \
      || die "could not grant the krateo-rdc group its RBAC"
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: krateo-rdc-restactions
  namespace: krateo-system
rules:
  # Snowplow resolves the requested RESTAction as this identity, and writes its
  # progress back onto the object's status as it walks the stages.
  - apiGroups: ["templates.krateo.io"]
    resources: ["restactions"]
    verbs: ["get", "list", "watch"]
  - apiGroups: ["templates.krateo.io"]
    resources: ["restactions/status"]
    verbs: ["get", "update", "patch"]
  # Every api[] entry carries an endpointRef, and that Secret holds the Aruba
  # server-url and Bearer token. Named explicitly rather than granted wholesale.
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["arubacloud-endpoint"]
    verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: krateo-rdc-restactions
  namespace: krateo-system
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: krateo-rdc-restactions
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: Group
    name: krateo-rdc
RBAC
  fi

  for kind in $DELEGATING; do
    lower=$(printf '%s' "$kind" | tr '[:upper:]' '[:lower:]')
    dep=$(kubectl --context "$CTX" get deploy -n krateo-system -o name 2>/dev/null \
          | grep -i -- "-${lower}-controller$" | head -1)
    [ -n "$dep" ] || die "no generated controller for ${kind} -- cannot grant it an identity"
    # READ the ServiceAccount name; do not compute it. oasgen names it
    # <plural>-<group>-v1alpha1 even where the CRD's served version is v1-0-0
    # (CloudServer's is), so the obvious formula produces a name that does not exist
    # and the mapping silently matches nothing -- a 403 with no clue why.
    sa=$(kubectl --context "$CTX" get "$dep" -n krateo-system \
         -o jsonpath='{.spec.template.spec.serviceAccountName}')
    [ -n "$sa" ] || die "${dep} declares no serviceAccountName"
    user="rdc-${lower}"
    echo "    ${kind}: sa/${sa} -> authn user '${user}' (group krateo-rdc)"
    kubectl --context "$CTX" apply -f - >/dev/null <<EOF \
      || die "could not create the authn identity for ${kind}"
apiVersion: serviceaccount.authn.krateo.io/v1alpha1
kind: ServiceAccount
metadata:
  name: ${user}
  namespace: krateo-system
spec:
  displayName: rest-dynamic-controller (${kind})
  serviceAccountRef:
    namespace: krateo-system
    name: ${sa}
  groups:
    - krateo-rdc
EOF
  done
fi

say "images actually running, including the RDCs"
# Printed again here on purpose. The earlier print runs before any RestDefinition
# exists, so there are no generated controllers yet and it can only show the provider
# -- while the RDC image is the more interesting half of the question.
kubectl --context "$CTX" get deploy -n krateo-system \
  -o jsonpath='{range .items[*]}{.spec.template.spec.containers[0].image}{"\n"}{end}' \
  | sort | uniq -c | sed 's/^/    /'

say "applying the generated Configurations (and ONLY those)"
# Deliberately not `apply -f samples/`. That directory also holds a CR sample per
# resource -- applying them would create live, billable resources on the account --
# and samples/arubacloud-token-secret.yaml, which would clobber the Secret ESO owns.
# Only the 34 *-configuration.yaml objects are wanted here.
# A missing CRD is NOT fatal here, and insisting it was cost a whole run: oasgen 0.32.0
# refused to generate `Job`, whose plural collides with batch/jobs (oasgen#200), so
# job-configuration.yaml could never apply on a FRESH cluster and `|| die` aborted
# before the chain -- for a resource the chain does not use. That particular collision
# is gone (the kind is `ScheduledJob` now), but the hazard is not: any resource oasgen
# declines to generate takes the whole run down with it. Each failure is named instead,
# and the run only dies if a configuration THIS CHAIN references is among them.
# Under RESTDEFS_SCOPE=chain only the chain's CRDs exist, so applying all 36
# configurations means 31 of them fail ONE AT A TIME through API discovery -- slow,
# noisy, and correctly non-fatal but for a reason that no longer applies. The set the
# chain actually needs is derived from the same `configurationRef`s the check below
# verifies, so it drives the apply too instead of filtering failures afterwards.
if [ "$RESTDEFS_SCOPE" = "all" ]; then
  CFG_FILES=$(find samples -name '*-configuration.yaml' | sort)
else
  CFG_FILES=$(CHAIN="$CHAIN" python3 -c '
import glob, os, sys, yaml
chain = yaml.safe_load(open(os.environ["CHAIN"]))
kinds = {r["kind"].lower() for r in (chain.get("resources") or [])}
hits, seen = [], set()
for f in sorted(glob.glob("samples/**/*-configuration.yaml", recursive=True)):
    k = os.path.basename(f)[: -len("-configuration.yaml")].lower()
    if k in kinds:
        hits.append(f); seen.add(k)
missing = kinds - seen
if missing:
    sys.stderr.write("no configuration sample for kind(s): " + ", ".join(sorted(missing)) + "\n")
    sys.exit(1)
print("\n".join(hits))
') || die "could not map the chain's kinds onto configuration samples"
fi
applied=0 missing=""
while IFS= read -r f; do
  [ -n "$f" ] || continue
  if kubectl --context "$CTX" apply -n default -f "$f" >/dev/null 2>&1; then
    applied=$((applied + 1))
  else
    missing="${missing} $(basename "$f")"
  fi
done <<< "$CFG_FILES"
echo "    applied ${applied} of $(printf '%s\n' "$CFG_FILES" | grep -c .)"
[ -n "$missing" ] && echo "    NOT applied (no CRD -- fatal only if the chain needs it):${missing}"
python3 - "$CHAIN" <<'EOF' || die "a configuration this chain references did not apply"
import sys, yaml
chain = yaml.safe_load(open(sys.argv[1]))
need = set()
for r in chain.get("resources") or []:
    ref = (r.get("spec") or {}).get("configurationRef") or {}
    if ref.get("name"):
        need.add((r["kind"], ref["name"]))
import subprocess, os
ctx = os.environ["CTX"]
bad = []
for kind, name in sorted(need):
    rc = subprocess.run(["kubectl", "--context", ctx, "get",
                         f"{kind.lower()}configurations.arubacloud.ogen.krateo.io",
                         name, "-n", "default"],
                        capture_output=True).returncode
    if rc != 0:
        bad.append(f"{kind}Configuration/{name}")
if bad:
    print("    MISSING, and the chain needs them: " + ", ".join(bad))
    sys.exit(1)
print(f"    all {len(need)} configurations this chain references are present")
EOF

# LOAD GATE, for billable chains only. Lives here rather than in a scratch script
# because it has prevented two false verdicts and would otherwise vanish with the
# session that wrote it.
#
# Why it exists: a loaded host turns a timing-sensitive poll into a timeout, and a
# timeout in a billable chain reads exactly like a vendor defect. One drift verdict and
# one delete verdict were both lost to contention before this existed, and the delete
# one cost a wedged resource that can never be removed.
#
# Why 9: this host has 8 logical cores, so load 9 is ~1.1 runnable processes per core --
# the line past which a poll loop starts competing rather than sleeping. Measured
# 2026-10-31 with hw.logicalcpu; adjust it with LOAD_MAX if your core count differs,
# and keep the ratio rather than the number.
#
# Three CONSECUTIVE samples, because a momentary dip is not a quiet host.
#
# LC_ALL=C is load-bearing: under it_IT `sysctl -n vm.loadavg` prints `13,54`, and awk
# reading a dot-decimal in that locale truncates at the dot -- so 14.38 compares as 14
# and the gate opens on a busy machine. Verified on both sides of the threshold.
LOAD_MAX="${LOAD_MAX:-9.0}"
DISK_MIN_G="${DISK_MIN_G:-12}"
GATE_SAMPLES="${GATE_SAMPLES:-3}"
GATE_MAX_WAIT="${GATE_MAX_WAIT:-60}"      # samples, 90s apart
case "${CHAIN_ARGS:-}" in
  *--with-billable*)
    if [ "${SKIP_LOAD_GATE:-0}" = "1" ]; then
      say "load gate SKIPPED by SKIP_LOAD_GATE=1 -- a billable chain on an unmeasured host"
    else
      say "load gate: need load1 < ${LOAD_MAX} and ${DISK_MIN_G}G free, ${GATE_SAMPLES}x consecutive"
      _ok=0
      for _i in $(seq 1 "$GATE_MAX_WAIT"); do
        _l=$(LC_ALL=C sysctl -n vm.loadavg | LC_ALL=C awk '{print $2+0}')
        _d=$(df -g / | awk 'NR==2{print $4}')
        _below=$(LC_ALL=C awk -v l="$_l" -v t="$LOAD_MAX" 'BEGIN{print (l<t)?1:0}')
        if [ "$_below" = "1" ] && [ "$_d" -ge "$DISK_MIN_G" ]; then
          _ok=$((_ok+1))
        else
          _ok=0
        fi
        echo "    gate $(date +%H:%M:%S) load1=${_l} disk=${_d}G consecutive=${_ok}"
        [ "$_ok" -ge "$GATE_SAMPLES" ] && break
        sleep 90
      done
      if [ "$_ok" -lt "$GATE_SAMPLES" ]; then
        die "load gate never opened after ${GATE_MAX_WAIT} samples -- refusing to start a
    billable chain on a contended host. Raise LOAD_MAX if this host is bigger, or
    SKIP_LOAD_GATE=1 to override deliberately."
      fi
      say "load gate open at load1=${_l}, disk ${_d}G"
    fi
    ;;
esac

# SKIP_CHAIN builds the cluster, installs the RestDefinitions this chain names, applies
# the Configurations, and STOPS -- for a chain that an external probe must drive rather
# than ga_chain.py. tests/ga/chains/job.yaml is the case: it needs CS_ID, the id of a
# CloudServer that a RestDefinition CANNOT create because its POST lives in the 1.1 OAS
# document (oasgen#108), so scripts/ga_job_probe.py creates the server over the API,
# runs the chain itself, and removes the server in a finally.
#
# This exists so that flow does not have to rely on the chain FAILING on an empty CS_ID
# to leave a cluster behind. A setup step whose success condition is an error is not a
# setup step.
# The auth-CRD shape, asserted before the chain runs.
#
# WHY IT BELONGS HERE. 0.54.0 rendered perfectly and could not reconcile at all: its
# auth-secret RBAC collector missed `apiKey.tokenRef`, which is 25 of our 36 kinds
# (oasgen#500), and the blanket `secrets` ClusterRole that had been masking the gap was
# removed in 0.53.0 by oasgen#475. Nothing in this harness asserted that axis -- apiKey
# appeared only in a comment at the top of this file. The chain reaches four kinds; this
# reaches every kind whose Configuration CRD is installed, for free, read-only, with no
# vendor API and no credentials.
#
# It asserts EQUALITY, not membership: `got == ["apiKey"]` is a completeness claim, while
# `"apiKey" in got` passes on a CRD that ALSO carries bearer. The idea is
# openstack-nova-operator-kog's.
#
# NOTE ON SCOPE, so a failure is read correctly: with RESTDEFS_SCOPE=chain (the default)
# only the chain's definitions are applied, so the other kinds' Configuration CRDs are
# ABSENT and the script reports them as failures. That is "not installed", not "wrong".
# Run RESTDEFS_SCOPE=all for a fleet-wide verdict; the offline equivalent that needs no
# cluster at all is TestFleetAuthShape in tests/probes/.
say "asserting auth-CRD shape (equality) on the installed Configuration CRDs"
if KUBE_CONTEXT="$CTX" python3 scripts/assert_auth_crds.py; then
  say "auth-CRD shape OK"
elif [ "${RESTDEFS_SCOPE}" = "all" ]; then
  say "FAILED: auth-CRD shape assertion failed with every definition applied"
  exit 1
else
  say "auth-CRD assertion reported failures; with RESTDEFS_SCOPE=${RESTDEFS_SCOPE} the"
  say "absent kinds are expected -- check the OK lines above for the installed ones"
fi

if [ "${SKIP_CHAIN:-0}" = "1" ]; then
  say "SKIP_CHAIN=1 -- cluster ready, not running ${CHAIN}"
  say "drive it yourself, e.g. KUBE_CONTEXT=${CTX} python3 -u scripts/ga_job_probe.py"
  if [ "$KEEP" = "0" ]; then
    say "NOTE: KEEP=0, so this cluster is deleted the moment this script exits."
    say "      Set KEEP=1 if an external probe needs to reach it."
  fi
  exit 0
fi

say "running ${CHAIN} on the released stack"
# CHAIN_ARGS carries flags through to the runner, e.g. --with-billable. Unquoted on
# purpose so it word-splits into separate arguments.
# shellcheck disable=SC2086
KUBE_CONTEXT="$CTX" python3 -u scripts/ga_chain.py "$CHAIN" ${CHAIN_ARGS:-}
rc=$?
say "chain exited ${rc}"
exit $rc
