#!/usr/bin/env python3
"""#201 offline: does the PINNED controller prune fields from the Image update body?

    heavy.sh python3 prune_image.py up   REPO
    heavy.sh python3 prune_image.py run  REPO OUTDIR
    python3 prune_image.py down              # delete the cluster and verify it is gone
Any form takes `--cluster NAME` (default kog-prune-offline). A failed `up` deletes its own cluster.

`up`  : kind (KIND_NODE_IMAGE) + oasgen-provider(+crds) at OASGEN_VERSION, both read from
        .github/workflows/validate.yaml (a missing pin raises, it does not default), then the
        storage ConfigMap and the Image RestDefinition.
`run` : deploy the stub, patch spec.serverURL on the live RestDefinition, apply a fake token, the
        ImageConfiguration and ONE Image CR carrying sentinels. The stub plants a drifted
        description on create, so the controller observes a difference and issues an update. We wait
        for the CONDITION "a PUT/PATCH reached the stub", then for the CR's own status conditions,
        and save: the stub log, the CR, its Events, the controller log.
Nothing under openapi/ or restdefinitions/ is touched: serverURL is patched on the live object.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from waits import is_request, wait_until  # noqa: E402
import harness  # noqa: E402

CL, _ARGV = harness.take_cluster(sys.argv[1:], "kog-prune-offline")
CTX = f"kind-{CL}"
K = ["kubectl", "--context", CTX]
RD = "arubacloud-storage-image"
STUB_HOST = "aruba-stub.aruba-stub.svc.cluster.local:8080"
DRIFT = "STUB-DRIFTED-DESCRIPTION"

# Distinct sentinel per leaf. KEEP-* are fields ImageUpdateDto lists; PRUNE-* are the eight the
# census says the update schema omits (properties.bootable cpu hd os ram sha source users).
SPEC = {
    "projectId": "stub-project",
    "configurationRef": {"name": "image-config", "namespace": "default"},
    "metadata": {"name": "prune-probe", "location": {"value": "SENT-LOC-KEEP"}},
    "properties": {
        "description": "SENT-DESC-KEEP", "isDefault": True, "icon": "SENT-ICON-KEEP",
        "iconType": "SENT-ICONTYPE-KEEP", "iconName": "SENT-ICONNAME-KEEP", "iconSize": 4242,
        "allowsCustomScript": True,
        "bootable": True,
        "os": {"type": "SENT-OS-TYPE-PRUNE", "username": "SENT-OS-USER-PRUNE", "version": "SENT-OS-VER-PRUNE"},
        "sha": "SENT-SHA-PRUNE",
        "source": {"type": "Volume", "value": "SENT-SRC-PRUNE"},
        "cpu": {"min": 11, "max": 12}, "ram": {"min": 21, "max": 22}, "hd": {"min": 31, "max": 32},
        "users": [{"username": "SENT-USER-PRUNE"}],
    },
}


def sh(*a, inp=None, check=True, quiet=False):
    if not quiet:
        print("+", " ".join(a)[:200], flush=True)
    r = subprocess.run(a, input=inp, text=True, capture_output=True)
    if r.stdout.strip() and not quiet:
        print(r.stdout.strip()[-1200:])
    if r.returncode and check:
        print(r.stderr[-1500:])
        raise SystemExit(f"failed: {a[:4]}")
    return r


def up(repo):
    oasgen, node = harness.read_pins_from_repo(repo)     # VOIDs on a pin it cannot read
    print(f"pins: OASGEN_VERSION={oasgen} KIND_NODE_IMAGE={node} cluster={CL}")
    harness.create_cluster(CL, node)                     # refuses a name that is taken
    with harness.teardown_guard(CL):                     # a failed `up` deletes the cluster it made
        for name, chart in (("oasgen-provider-crds", "oasgen-provider-crds"), ("oasgen-provider", "oasgen-provider")):
            sh("helm", "--kube-context", CTX, "install", name, f"oci://ghcr.io/krateo-platformops/charts/{chart}",
               "--version", oasgen, "--namespace", "krateo-system", "--create-namespace", "--wait", "--timeout", "5m")
        # 133 KB: over the client-side-apply annotation comfort zone, so server-side
        sh(*K, "apply", "--server-side", "-n", "krateo-system", "-f", f"{repo}/configmaps/storage-openapi.yaml")
        sh(*K, "apply", "-n", "krateo-system", "-f", f"{repo}/restdefinitions/storage/image.yaml")


def stub_lines():
    out = sh(*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub", check=False, quiet=True).stdout
    return [json.loads(x) for x in out.splitlines() if x.startswith("{")]


def conditions():
    r = sh(*K, "get", "images.arubacloud.ogen.krateo.io", "prune-probe", "-o", "json", check=False, quiet=True)
    try:
        return json.loads(r.stdout).get("status", {}).get("conditions", []) or []
    except ValueError:
        return []


def run(repo, out):
    os.makedirs(out, exist_ok=True)
    sh("docker", "pull", "-q", "python:3.12-alpine", check=False)
    # Only saves a pull: it fails with a containerd image store, and the node then pulls the image itself.
    sh("kind", "load", "docker-image", "python:3.12-alpine", "--name", CL, check=False)
    sh(*K, "create", "ns", "aruba-stub", check=False)
    sh(*K, "-n", "aruba-stub", "delete", "configmap", "stub-src", check=False)
    sh(*K, "-n", "aruba-stub", "create", "configmap", "stub-src", f"--from-file=stub.py={HERE}/stub.py")
    sh(*K, "apply", "-f", "-", inp=f"""
apiVersion: apps/v1
kind: Deployment
metadata: {{name: aruba-stub, namespace: aruba-stub}}
spec:
  replicas: 1
  selector: {{matchLabels: {{app: aruba-stub}}}}
  template:
    metadata: {{labels: {{app: aruba-stub}}}}
    spec:
      containers:
      - name: stub
        image: python:3.12-alpine
        imagePullPolicy: IfNotPresent
        env: [{{name: DRIFT_DESC, value: {DRIFT}}}]
        command: [python3, -u, /src/stub.py, "8080"]
        volumeMounts: [{{name: src, mountPath: /src}}]
      volumes: [{{name: src, configMap: {{name: stub-src}}}}]
---
apiVersion: v1
kind: Service
metadata: {{name: aruba-stub, namespace: aruba-stub}}
spec:
  selector: {{app: aruba-stub}}
  ports: [{{port: 8080, targetPort: 8080}}]
""")
    sh(*K, "-n", "aruba-stub", "rollout", "status", "deploy/aruba-stub", "--timeout=120s")

    def rd_ready():
        return sh(*K, "-n", "krateo-system", "get", "restdefinition", RD, "-o",
                  "jsonpath={.status.conditions[?(@.type=='Ready')].status}", check=False, quiet=True).stdout.strip() == "True"
    _, ok = wait_until(lambda: [1] if rd_ready() else [], bool, timeout=600, step=10, )
    if not ok:
        raise SystemExit("RestDefinition never Ready")
    ctl = None

    def find_ctl():
        nonlocal ctl
        names = sh(*K, "-n", "krateo-system", "get", "deploy", "-o", "name", check=False, quiet=True).stdout.split()
        c = [n for n in names if RD in n]
        ctl = c[0] if c else None
        return [1] if ctl else []
    _, ok = wait_until(find_ctl, bool, timeout=300, step=5)
    if not ok:
        raise SystemExit(f"no controller deployment containing {RD!r}")
    sh(*K, "-n", "krateo-system", "rollout", "status", ctl, "--timeout=300s")
    sh(*K, "-n", "krateo-system", "patch", "restdefinition", RD, "--type=merge", "-p",
       json.dumps({"spec": {"serverURL": f"http://{STUB_HOST}"}}))
    print("serverURL now:", sh(*K, "-n", "krateo-system", "get", "restdefinition", RD, "-o", "jsonpath={.spec.serverURL}", quiet=True).stdout)
    # the patch re-renders the controller: wait for it again before the CR goes in
    time.sleep(5)
    sh(*K, "-n", "krateo-system", "rollout", "status", ctl, "--timeout=300s")

    sh(*K, "create", "secret", "generic", "arubacloud-token", "--from-literal=token=HARNESS-FAKE-TOKEN-not-a-credential", check=False)
    sh(*K, "apply", "-f", f"{repo}/samples/storage/image-configuration.yaml")
    cr = {"apiVersion": "arubacloud.ogen.krateo.io/v1-0-0", "kind": "Image",
          "metadata": {"name": "prune-probe", "namespace": "default"}, "spec": SPEC}
    json.dump(cr, open(f"{out}/cr.json", "w"), indent=1)
    sh(*K, "apply", "-f", f"{out}/cr.json")

    # the condition we need: an UPDATE arrived (strictly later than the first read)
    upd = lambda recs: any(r["method"] in ("PUT", "PATCH") and "/images/" in r["path"] for r in recs)
    recs, got_put = wait_until(stub_lines, upd, timeout=900, step=10)
    print("update reached the stub:", got_put)
    # then the durable status: wait until the CR carries an UpdateBody* condition (or a deadline)
    has_cond = lambda cs: any(str(c.get("type", "")).startswith("UpdateBody") or
                              str(c.get("reason", "")).startswith("UpdateBody") for c in cs)
    cs, got_cond = wait_until(conditions, has_cond, timeout=300 if got_put else 30, step=10)
    print("UpdateBody* condition present:", got_cond)
    recs = stub_lines()
    open(f"{out}/requests.jsonl", "w").write("\n".join(json.dumps(r, sort_keys=True) for r in recs) + "\n")
    cr_txt = sh(*K, "get", "images.arubacloud.ogen.krateo.io", "prune-probe", "-o", "json", check=False, quiet=True).stdout
    open(f"{out}/cr-live.json", "w").write(cr_txt)
    open(f"{out}/events.json", "w").write(sh(*K, "get", "events", "-A", "-o", "json", check=False, quiet=True).stdout)
    open(f"{out}/pods.json", "w").write(sh(*K, "-n", "krateo-system", "get", "pods", "-o", "json", check=False, quiet=True).stdout)
    r = sh(*K, "-n", "krateo-system", "logs", ctl, "--tail=-1", check=False, quiet=True)
    open(f"{out}/controller.log", "w").write(r.stdout + r.stderr)
    print(f"saved {len(recs)} stub records; put={got_put} condition={got_cond}")
    # #253: the conditions above are only a verdict about a known spec if the generations agree. Evidence is
    # already saved; a mismatch VOIDs the reading, it does not discard the files.
    print(attribute_saved_cr(out)[1])


def attribute_saved_cr(out):
    """Attribute the saved cr-live.json to a generation (#253): (state, line), or a VOID on a mismatch or on a
    file that is empty / not JSON. Separate from run() so an offline arm can feed it a saved CR."""
    return harness.attribute_saved(open(f"{out}/cr-live.json").read(), "images/prune-probe")


def down():
    sh("kind", "delete", "cluster", "--name", CL, check=False)
    left = sh("kind", "get", "clusters", quiet=True).stdout.split()
    ctxs = sh("kubectl", "config", "get-contexts", "-o", "name", quiet=True).stdout.split()
    print("clusters now:", left, "| context present:", CTX in ctxs)
    if CL in left or CTX in ctxs:
        raise SystemExit("TEARDOWN INCOMPLETE")
    print("teardown verified: cluster and context are gone")


# ------------------------------------------------------------------ self-test
def self_test():
    """Offline. The generation wiring of run() is exercised end to end against SAVED CRs (real ones from
    evidence-v1110 plus one planted mismatch): run() is called with `sh` and the waits faked, so its last
    step reads a fixture instead of a cluster. No kubectl, no cluster, no sleeping."""
    import contextlib
    import io
    import shutil
    import tempfile
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)
    ev = os.path.join(HERE, "evidence-v1110", "1.8.3", "cr-live")
    fixtures = {"equal": open(os.path.join(ev, "Image.json")).read(),            # generation 1, observed 1
                "absent": open(os.path.join(ev, "Backup.json")).read()}          # generation 1, no stamp
    cr = json.loads(fixtures["equal"])
    arm("fixture sanity: the 'equal' CR really has generation == observedGeneration, the 'absent' one no stamp",
        cr["metadata"]["generation"] == cr["status"]["observedGeneration"]
        and "observedGeneration" not in json.loads(fixtures["absent"])["status"])
    cr["status"]["observedGeneration"] = cr["metadata"]["generation"] + 1
    fixtures["mismatch"] = json.dumps(cr)
    fixtures["empty"] = ""

    class R:
        def __init__(self, stdout=""):
            self.stdout, self.stderr, self.returncode = stdout, "", 0
    g = globals()
    saved = {k: g[k] for k in ("sh", "wait_until")}
    saved_sleep = time.sleep

    def drive_run(kind):
        """run() with every kubectl/docker/kind call faked; `get images ... -o json` returns the fixture."""
        def fake_sh(*a, inp=None, check=True, quiet=False):
            return R(fixtures[kind] if a[-3:-1] == ("prune-probe", "-o") or "prune-probe" in a else "")
        out = tempfile.mkdtemp(prefix="prune-image-selftest-")
        g["sh"], g["wait_until"] = fake_sh, lambda fetch, pred, **kw: (fetch(), True)
        time.sleep = lambda s: None
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                try:
                    run(os.path.join(HERE, "..", "..", ".."), out)
                    return "returned", buf.getvalue(), out
                except harness.Void:
                    return "void", buf.getvalue(), out
        finally:
            g.update(saved)
            time.sleep = saved_sleep
    try:
        res = {k: drive_run(k) for k in fixtures}
        arm("run() ends by saving the CR it will attribute (cr-live.json holds the fixture)",
            open(os.path.join(res["equal"][2], "cr-live.json")).read() == fixtures["equal"])
        arm("equal generations -> run() returns and prints 'verified at generation'",
            res["equal"][0] == "returned" and "verified at generation 1" in res["equal"][1])
        arm("observedGeneration ABSENT -> run() returns (NOT a VOID) and prints 'NOT converged'",
            res["absent"][0] == "returned" and "NOT converged" in res["absent"][1]
            and "verified at" not in res["absent"][1])
        arm("planted mismatch (generation 1, observed 2) -> run() VOIDs", res["mismatch"][0] == "void")
        arm("... and the evidence was saved BEFORE the VOID (cr-live.json holds the mismatching CR)",
            open(os.path.join(res["mismatch"][2], "cr-live.json")).read() == fixtures["mismatch"])
        arm("an empty saved CR -> run() VOIDs (an empty file is not 'nothing to attribute')", res["empty"][0] == "void")
        d = res["equal"][2]
        arm("attribute_saved_cr reads the file run() wrote", attribute_saved_cr(d)[0] == harness.GEN_VERIFIED)
        for v in res.values():
            shutil.rmtree(v[2], ignore_errors=True)
    finally:
        g.update(saved)
        time.sleep = saved_sleep
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    a = _ARGV
    if a[:1] == ["up"] and len(a) == 2:
        up(a[1])
    elif a[:1] == ["run"] and len(a) == 3:
        run(a[1], a[2])
    elif a == ["down"]:
        down()
    elif a == ["--self-test"]:
        sys.exit(self_test())
    else:
        sys.exit(__doc__)
