#!/usr/bin/env bash
# Run the live pin check on a fresh Ubuntu 24.04 machine (amd64, sudo), from a copy of this repo.
#
#     printf '%s\n' "$PROJECT" "$CLIENT_ID" "$CLIENT_SECRET" | bash scripts/pin_verify_vm.sh [RESULTS_DIR]
#
# The three values are read from stdin and nowhere else: a machine tool may log a command, and
# there is no terminal there for eso-bootstrap.sh to prompt on. The secret stays in this shell
# and in the cluster's own Secret.
#
#   1. scripts/pin_verify.sh: the pinned stack on kind, and the free network-security chain,
#      which creates four Aruba resources, tests them and deletes them
#   2. scripts/paging_probe.py --walk: read-only, does `offset` reach every item of a long list?
#   3. one key pair list, read-only: does Aruba return the `total` its document omits?
#
# Another chain: set CHAIN, CHAIN_ARGS and WITH_SNOWPLOW, which scripts/pin_verify.sh reads. For
# the paid CloudServer: CHAIN=tests/ga/chains/cloudserver.yaml CHAIN_ARGS=--with-billable WITH_SNOWPLOW=1
#
# Exit 0 only if 1 and 2 both pass. The logs are in RESULTS_DIR (default /tmp/results).
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-/tmp/results}"; mkdir -p "$OUT"
TOKEN_URL="${TOKEN_URL:-https://mylogin.aruba.it/auth/realms/cmp-new-apikey/protocol/openid-connect/token}"
KIND_V=v0.33.0 KUBECTL_V=v1.36.4 HELM_V=v3.19.0

IFS= read -r GA_PROJECT; IFS= read -r CLIENT_ID; IFS= read -r CLIENT_SECRET
[ -n "$GA_PROJECT" ] && [ -n "$CLIENT_ID" ] && [ -n "$CLIENT_SECRET" ] \
  || { echo "error: stdin must hold the project id, the client id and the client secret" >&2; exit 2; }

echo "=== checking the credential before building anything"
code=$(printf '%s' "$CLIENT_SECRET" | curl -sS -o /dev/null -w '%{http_code}' "$TOKEN_URL" \
  -d grant_type=client_credentials --data-urlencode "client_id=$CLIENT_ID" --data-urlencode client_secret@-)
[ "$code" = 200 ] || { echo "error: Aruba refused the credential (HTTP $code)" >&2; exit 2; }

echo "=== installing docker, kind, kubectl and helm"
export DEBIAN_FRONTEND=noninteractive
command -v docker >/dev/null || { sudo -E apt-get -qq update; sudo -E apt-get -qq install -y docker.io >/dev/null; }
python3 -c 'import yaml' 2>/dev/null || sudo -E apt-get -qq install -y python3-yaml >/dev/null
sudo sysctl -qw fs.inotify.max_user_instances=1024 fs.inotify.max_user_watches=524288
sudo chmod 666 /var/run/docker.sock      # a single-user machine that is deleted after this run
D=$(mktemp -d)
fetch() { # url sha256-url name
  curl -fsSLo "$D/$3" "$1"
  echo "$(curl -fsSL "$2" | awk '{print $1}')  $D/$3" | sha256sum -c --quiet -
}
fetch "https://kind.sigs.k8s.io/dl/$KIND_V/kind-linux-amd64" "https://kind.sigs.k8s.io/dl/$KIND_V/kind-linux-amd64.sha256sum" kind
fetch "https://dl.k8s.io/release/$KUBECTL_V/bin/linux/amd64/kubectl" "https://dl.k8s.io/release/$KUBECTL_V/bin/linux/amd64/kubectl.sha256" kubectl
fetch "https://get.helm.sh/helm-$HELM_V-linux-amd64.tar.gz" "https://get.helm.sh/helm-$HELM_V-linux-amd64.tar.gz.sha256sum" helm.tgz
tar -xzf "$D/helm.tgz" -C "$D" --strip-components=1 linux-amd64/helm
sudo install "$D/kind" "$D/kubectl" "$D/helm" /usr/local/bin/

export CLUSTER=aruba-pin GA_PROJECT KEEP=1 CRED_SOURCE=bootstrap PIN_KUBECONFIG="$D/kubeconfig"
export KUBE_CONTEXT="kind-$CLUSTER"
export SKIP_LOAD_GATE=1      # nothing else runs on this machine, and the gate reads macOS tools
trap 'kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true' EXIT

# pin_verify.sh builds the cluster and then waits for this Secret to appear.
store_credential() {
  k() { kubectl --kubeconfig "$PIN_KUBECONFIG" --context "$KUBE_CONTEXT" "$@"; }
  until k get namespace krateo-system >/dev/null 2>&1; do sleep 5; done
  printf '%s\n' "$CLIENT_ID" "$CLIENT_SECRET" | python3 -I -c '
import json, sys
i, s = sys.stdin.read().splitlines()
print(json.dumps({"apiVersion": "v1", "kind": "Secret",
    "metadata": {"name": "aruba-client-credentials", "namespace": "krateo-system", "labels": {
        "reconcile.external-secrets.io/managed": "true", "external-secrets.io/type": "webhook"}},
    "stringData": {"client_id": i, "client_secret": s}}))' | k apply -f - >/dev/null
}
store_credential & writer=$!

pin=0; bash scripts/pin_verify.sh > "$OUT/pin_verify.log" 2>&1 || pin=$?
kill "$writer" 2>/dev/null || true
tail -40 "$OUT/pin_verify.log"

export KUBECONFIG="$PIN_KUBECONFIG" PROJECT="$GA_PROJECT"
walk=0; python3 -I scripts/paging_probe.py --walk > "$OUT/walk.log" 2>&1 || walk=$?
tail -5 "$OUT/walk.log"
python3 -I scripts/paging_probe.py --path "/projects/$PROJECT/providers/Aruba.Compute/keyPairs" \
  > "$OUT/keypairs.log" 2>&1 || true      # a short list fails its own check; the `total` column is what we want
sed -n 1,8p "$OUT/keypairs.log"

echo "RESULT pin_verify=$pin walk=$walk"
[ "$pin" = 0 ] && [ "$walk" = 0 ]
