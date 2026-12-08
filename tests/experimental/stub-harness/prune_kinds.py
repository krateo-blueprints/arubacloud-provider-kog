#!/usr/bin/env python3
"""#201: does the PINNED controller prune the update body, for MANY kinds on ONE cluster?

    heavy.sh python3 prune_kinds.py up   REPO [Kind,Kind]            # default: every kind
    heavy.sh python3 prune_kinds.py run  REPO OUTDIR [Kind,Kind]   # default: every kind
    python3 prune_kinds.py finish REPO OUTDIR [Kind,Kind]          # re-run run's second half (kubectl only)
    heavy.sh python3 prune_kinds.py add  REPO Kind,Kind            # RestDefinitions for a late kind
    python3 prune_kinds.py down              # delete the cluster and verify it is gone
Any form takes `--cluster NAME` (default kog-prune-kinds). A failed `up` deletes its own cluster.
    python3 -I prune_kinds_compare.py OUTDIR  # offline verdict per kind

`up`  : kind + oasgen-provider(+crds) at the CI pin (read from validate.yaml, a missing pin raises),
        the storage/container/network ConfigMaps, and one RestDefinition per kind in
        prune_kinds_table.TABLE (plus Image, as a positive control). spec.serverURL is set on the
        applied copy only; no file under openapi/ or restdefinitions/ is touched.
`run` : ONE stub serving every route in the table, a fake token, every *Configuration, then every
        CR at once (a request is attributed to its kind by path, so there is no cross-talk). Waits
        for the CONDITION "every kind has received an update" or a deadline, then saves per kind:
        the stub log, the live CR (annotations), Events, pods and every controller's log.
There is no UpdateBody* status condition at this pin: the durable artifact is the CR annotation
krateo.io/prune-announced, and the Event.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import yaml  # noqa: E402
from prune_kinds_table import TABLE, coll_re  # noqa: E402
from prune_image import SPEC as IMAGE_SPEC  # noqa: E402
from waits import wait_until  # noqa: E402
import harness  # noqa: E402

# The cluster name is `--cluster NAME` on any form (#241); PRUNE_KINDS_CLUSTER stays honoured so v1110_compare.py's
# driver works unchanged. PRUNE_KINDS_OASGEN is a SUBJECT oasgen chart version for that comparison; unset, it is the CI pin.
CL, _ARGV = harness.take_cluster(sys.argv[1:], "kog-prune-kinds", legacy_env="PRUNE_KINDS_CLUSTER")
CTX = f"kind-{CL}"
K = ["kubectl", "--context", CTX]
STUB_URL = "http://aruba-stub.aruba-stub.svc.cluster.local:8080"
CMS = {"storage": "storage-openapi", "container": "container-openapi", "network": "network-openapi"}
IMAGE = {"kind": "Image", "prov": "storage", "rd": "image", "cfg": "image", "control": True,
         "coll": "/projects/{p}/providers/Aruba.Storage/images", "parents": {}, "drift": {},
         "spec": {k: IMAGE_SPEC[k] for k in ("metadata", "properties")}}
ALL = TABLE + [IMAGE]


def sh(*a, inp=None, check=True, quiet=False):
    if not quiet:
        print("+", " ".join(a)[:160], flush=True)
    r = subprocess.run(a, input=inp, text=True, capture_output=True)
    if r.stdout.strip() and not quiet:
        print(r.stdout.strip()[-800:])
    if r.returncode and check:
        print(r.stderr[-1500:])
        raise SystemExit(f"failed: {a[:4]}")
    return r


def rd_name(t):
    return f"arubacloud-{t['prov']}-{t['rd']}"


def up(repo, kinds=None):
    oasgen, node = harness.read_pins_from_repo(repo)     # VOIDs on a pin it cannot read
    subject = os.environ.get("PRUNE_KINDS_OASGEN")
    if subject and subject != oasgen:
        print(f"SUBJECT oasgen {subject} (NOT the pin {oasgen}: a measurement subject, not an adoption)")
        oasgen = subject
    print(f"pins: OASGEN_VERSION={oasgen} KIND_NODE_IMAGE={node} cluster={CL}")
    rows = select(kinds)
    harness.create_cluster(CL, node)                     # refuses a name that is taken
    with harness.teardown_guard(CL):                     # a failed `up` deletes the cluster it made
        for name in ("oasgen-provider-crds", "oasgen-provider"):
            sh("helm", "--kube-context", CTX, "install", name, f"oci://ghcr.io/krateo-platformops/charts/{name}",
               "--version", oasgen, "--namespace", "krateo-system", "--create-namespace", "--wait", "--timeout", "5m")
        for prov in sorted({t["prov"] for t in rows}):
            sh(*K, "apply", "--server-side", "-n", "krateo-system", "-f", f"{repo}/configmaps/{CMS[prov]}.yaml")
        for t in rows:
            apply_rd(repo, t)


def apply_rd(repo, t):
    rd = yaml.safe_load(open(f"{repo}/restdefinitions/{t['prov']}/{t['rd']}.yaml"))
    if rd["spec"]["resource"]["kind"] != t["kind"] or rd["metadata"]["name"] != rd_name(t):
        raise SystemExit(f"table row {t['kind']} does not match its RestDefinition file")
    rd["spec"]["serverURL"] = STUB_URL
    sh(*K, "apply", "-n", "krateo-system", "-f", "-", inp=yaml.safe_dump(rd))


def select(arg):
    """Rows named in a comma list (default: all). An unknown name raises, it does not shrink the run."""
    if not arg:
        return ALL
    want = arg.split(",")
    bad = [w for w in want if w not in {t["kind"] for t in ALL}]
    if bad:
        raise SystemExit(f"unknown kind(s) {bad}")
    return [t for t in ALL if t["kind"] in want]


def add(repo, kinds):
    """Add RestDefinitions for the named kinds to a cluster that is already up (their ConfigMaps
    are applied too, since a late kind may need one `up` did not)."""
    rows = select(kinds)
    for prov in sorted({t["prov"] for t in rows}):
        sh(*K, "apply", "--server-side", "-n", "krateo-system", "-f", f"{repo}/configmaps/{CMS[prov]}.yaml")
    for t in rows:
        apply_rd(repo, t)


def stub_lines():
    out = sh(*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub", check=False, quiet=True).stdout
    # The stub is threaded and print() writes the text and the newline separately, so two records
    # can land on one line. Decode every object on a line; a fragment that does not decode is
    # counted and raised, never skipped silently (a skipped record is a missed request).
    dec, recs = json.JSONDecoder(), []
    for x in out.splitlines():
        i = 0
        while i < len(x):
            if x[i] != "{":
                raise SystemExit(f"stub log has an undecodable fragment: {x[i:i + 80]!r}")
            r, i = dec.raw_decode(x, i)
            recs.append(r)
    return recs


def run(repo, out, kinds=None):
    ALL = select(kinds)     # shadows the module list: every loop below is over the selection
    os.makedirs(out, exist_ok=True)
    kinds_json = json.dumps([{"coll": t["coll"], "drift": t["drift"]} for t in TABLE])
    sh("docker", "pull", "-q", "python:3.12-alpine", check=False)
    sh("kind", "load", "docker-image", "python:3.12-alpine", "--name", CL)
    sh(*K, "create", "ns", "aruba-stub", check=False)
    sh(*K, "-n", "aruba-stub", "delete", "configmap", "stub-src", check=False)
    open(f"{out}/kinds.json", "w").write(kinds_json)
    sh(*K, "-n", "aruba-stub", "create", "configmap", "stub-src", f"--from-file=stub.py={HERE}/stub.py",
       f"--from-file=kinds.json={out}/kinds.json")
    sh(*K, "apply", "-f", "-", inp="""
apiVersion: apps/v1
kind: Deployment
metadata: {name: aruba-stub, namespace: aruba-stub}
spec:
  replicas: 1
  selector: {matchLabels: {app: aruba-stub}}
  template:
    metadata: {labels: {app: aruba-stub}}
    spec:
      containers:
      - name: stub
        image: python:3.12-alpine
        imagePullPolicy: IfNotPresent
        env: [{name: DRIFT_DESC, value: STUB-DRIFTED-DESCRIPTION}]
        command: [python3, -u, /src/stub.py, "8080"]
        volumeMounts: [{name: src, mountPath: /src}]
      volumes: [{name: src, configMap: {name: stub-src}}]
---
apiVersion: v1
kind: Service
metadata: {name: aruba-stub, namespace: aruba-stub}
spec:
  selector: {app: aruba-stub}
  ports: [{port: 8080, targetPort: 8080}]
""")
    sh(*K, "-n", "aruba-stub", "rollout", "restart", "deploy/aruba-stub")
    sh(*K, "-n", "aruba-stub", "rollout", "status", "deploy/aruba-stub", "--timeout=120s")

    def rds_ready():
        r = sh(*K, "-n", "krateo-system", "get", "restdefinition", "-o", "json", check=False, quiet=True)
        try:
            items = json.loads(r.stdout)["items"]
        except (ValueError, KeyError):
            return []
        ok = {i["metadata"]["name"] for i in items for c in i.get("status", {}).get("conditions", [])
              if c.get("type") == "Ready" and c.get("status") == "True"}
        return [1] if all(rd_name(t) in ok for t in ALL) else []
    _, ok = wait_until(rds_ready, bool, timeout=900, step=10)
    if not ok:
        raise SystemExit("not every RestDefinition became Ready")

    def ctls_up():
        r = sh(*K, "-n", "krateo-system", "get", "deploy", "-o", "json", check=False, quiet=True)
        try:
            d = {i["metadata"]["name"]: i for i in json.loads(r.stdout)["items"]}
        except (ValueError, KeyError):
            return []
        need = [rd_name(t) + "-controller" for t in ALL]
        return [1] if all(n in d and d[n].get("status", {}).get("availableReplicas") for n in need) else []
    _, ok = wait_until(ctls_up, bool, timeout=900, step=10)
    if not ok:
        raise SystemExit("not every controller deployment is available")

    apply_and_collect(repo, out, ALL)


def apply_and_collect(repo, out, ALL):
    """Everything after the controllers are up. Idempotent (kubectl apply), so `finish` can redo it
    on a cluster where `run` stopped part-way, with no heavy slot: it only talks to kubectl."""
    sh(*K, "create", "secret", "generic", "arubacloud-token", "--from-literal=token=HARNESS-FAKE-TOKEN-not-a-credential", check=False)
    crs = []
    for t in ALL:
        sh(*K, "apply", "-f", f"{repo}/samples/{t['prov']}/{t['cfg']}-configuration.yaml")
        if t.get("secret_key"):      # FAKE value, written via stdin: never in argv, logs or evidence
            sh(*K, "apply", "-f", "-", quiet=True, inp=yaml.safe_dump({
                "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": t["spec"]["metadata"]["name"], "namespace": "default"},
                "stringData": {t["secret_key"]: "HARNESS-FAKE-SECRET-not-a-credential"}}))
        spec = {"projectId": "stub-project",
                "configurationRef": {"name": f"{t['cfg']}-config", "namespace": "default"}, **t["parents"], **t["spec"]}
        crs.append({"apiVersion": "arubacloud.ogen.krateo.io/v1-0-0", "kind": t["kind"],
                    "metadata": {"name": t["spec"]["metadata"]["name"], "namespace": "default"}, "spec": spec})
    json.dump({"apiVersion": "v1", "kind": "List", "items": crs}, open(f"{out}/crs.json", "w"), indent=1)
    sh(*K, "apply", "-f", f"{out}/crs.json")

    pats = {t["kind"]: coll_re(t["coll"]) for t in ALL}

    def all_updated(recs):
        got = {k for k, p in pats.items() for r in recs
               if r["method"] in ("PUT", "PATCH") and p.match(r["path"])}
        print("kinds with an update so far:", len(got), "/", len(pats), flush=True)
        return got == set(pats)
    recs, met = wait_until(stub_lines, all_updated, timeout=1500, step=15)
    print("every kind received an update:", met)
    recs = stub_lines()
    open(f"{out}/requests.jsonl", "w").write("\n".join(json.dumps(r, sort_keys=True) for r in recs) + "\n")
    os.makedirs(f"{out}/cr-live", exist_ok=True)
    for t in ALL:
        open(f"{out}/cr-live/{t['kind']}.json", "w").write(
            sh(*K, "get", f"{t['kind'].lower()}.arubacloud.ogen.krateo.io", t["spec"]["metadata"]["name"], "-o", "json",
               check=False, quiet=True).stdout)
    open(f"{out}/events.json", "w").write(sh(*K, "get", "events", "-A", "-o", "json", check=False, quiet=True).stdout)
    open(f"{out}/pods.json", "w").write(sh(*K, "-n", "krateo-system", "get", "pods", "-o", "json", check=False, quiet=True).stdout)
    os.makedirs(f"{out}/controller-logs", exist_ok=True)
    for t in ALL:
        r = sh(*K, "-n", "krateo-system", "logs", f"deploy/{rd_name(t)}-controller", "--tail=-1", check=False, quiet=True)
        open(f"{out}/controller-logs/{t['kind']}.log", "w").write(r.stdout + r.stderr)
    print(f"saved {len(recs)} stub records; all_updated={met}")


def down():
    sh("kind", "delete", "cluster", "--name", CL, check=False)
    left = sh("kind", "get", "clusters", quiet=True).stdout.split()
    ctxs = sh("kubectl", "config", "get-contexts", "-o", "name", quiet=True).stdout.split()
    print("clusters now:", left, "| context present:", CTX in ctxs)
    if CL in left or CTX in ctxs:
        raise SystemExit("TEARDOWN INCOMPLETE")
    print("teardown verified: cluster and context are gone")


if __name__ == "__main__":
    a = _ARGV
    if a[:1] == ["up"] and len(a) in (2, 3):
        up(a[1], a[2] if len(a) == 3 else None)
    elif a[:1] == ["run"] and len(a) in (3, 4):
        run(a[1], a[2], a[3] if len(a) == 4 else None)
    elif a[:1] == ["finish"] and len(a) in (3, 4):
        apply_and_collect(a[1], a[2], select(a[3] if len(a) == 4 else None))
    elif a[:1] == ["add"] and len(a) == 3:
        add(a[1], a[2])
    elif a == ["down"]:
        down()
    else:
        sys.exit(__doc__)
