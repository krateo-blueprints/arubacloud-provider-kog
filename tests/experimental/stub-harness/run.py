#!/usr/bin/env python3
"""Stage 2: deploy the stub, point the AlertRule RestDefinition at it via spec.serverURL, apply one
AlertRule CR, wait for the controller to observe, dump the captured requests and the CR.

usage: run.py <repo> <outdir> [--cluster NAME] [--teardown]
       python3 -I run.py --self-test        (offline: no cluster, no sleeping)
Exit 2 (VOID): the findby GET + create POST never both arrived (a timeout is not "not sent"), or the saved
CR's status.observedGeneration disagrees with metadata.generation (#253). An ABSENT observedGeneration is
not an error: the stamp is withheld on a non-converged pass.
--teardown deletes the cluster when this run ends, however it ends (run in a child, deleted by
this process in a finally). Re-running is safe: namespace, configmap and secret are applied.
No repo file and nothing under openapi/ is modified: spec.serverURL is patched onto the live
RestDefinition object only.
"""
import json, subprocess, sys, time, os, yaml
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
from waits import wait_until, parse_stub_log, create_followed_findby, deploy_available
SELF_TEST = sys.argv[1:] == ["--self-test"]
CL, _argv = harness.take_cluster([] if SELF_TEST else sys.argv[1:], "kog-stub-harness")
TEARDOWN, _argv = harness.take_flag(_argv, "--teardown")
if not SELF_TEST and len(_argv) != 2:
    sys.exit(__doc__)
if TEARDOWN and not SELF_TEST:
    sys.exit(harness.run_then_teardown(CL, [sys.executable, os.path.abspath(__file__), *_argv, "--cluster", CL]))
REPO, OUT = _argv if not SELF_TEST else (None, None)
CTX = f"kind-{CL}"
K = ["kubectl", "--context", CTX]
SENT = "SENTINEL-TYPOLOGY-7f3a"
STUB_HOST = "aruba-stub.aruba-stub.svc.cluster.local:8080"


def sh(*a, inp=None, check=True, quiet=False):
    if not quiet:
        print("+", " ".join(a), flush=True)
    r = subprocess.run(a, input=inp, text=True, capture_output=True)
    if r.stdout.strip() and not quiet:
        print(r.stdout.strip()[-1500:])
    if r.returncode and check:
        print(r.stderr[-1500:]); raise SystemExit(f"failed: {a}")
    return r


def create_idem(kubectl, create_args):
    """kubectl create that a re-run survives (#241): dry-run to YAML, then apply."""
    return harness.idempotent_create(kubectl, create_args, lambda argv, inp=None: sh(*argv, inp=inp).stdout)


def wait(desc, fn, secs=300, step=5):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    raise SystemExit(f"timeout waiting for {desc}")


CAPTURE_TIMEOUT = 240.0


def controller_available(deploy_json_text):
    """The AlertRule controller Deployment exists AND has an available replica (#241 item 4: the old wait was
    `count("alertrule") > 0` over `get deploy -o name`, which matches a NAME, so a Deployment with zero ready
    pods satisfied it)."""
    return deploy_available(deploy_json_text, RD)


def capture_requests(fetch_log_text, waiter=None, timeout=CAPTURE_TIMEOUT, step=8.0):
    """Poll the stub log until it holds a findby GET and a later create POST (#241 item 4: this replaces
    `lg.count('"method"') >= 2`, a substring count standing in for a request count, and the fixed sleep(20)
    that stood in for "the create has arrived"). Returns (records, met); met False is a TIMEOUT."""
    return (waiter or wait_until)(lambda: parse_stub_log(fetch_log_text()), create_followed_findby,
                                  timeout=timeout, step=step)


RD = "arubacloud-metering-alertrule"

# At column 0 on purpose: an indented `---` is not a document separator, and kubectl then refuses the whole input.
STUB_MANIFEST = """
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
"""


def main():
    sh("docker", "pull", "-q", "python:3.12-alpine", check=False)
    # Only saves a pull: it fails with a containerd image store, and the node then pulls the image itself.
    sh("kind", "load", "docker-image", "python:3.12-alpine", "--name", CL, check=False)
    create_idem(K, ["ns", "aruba-stub"])
    create_idem([*K, "-n", "aruba-stub"], ["configmap", "stub-src", f"--from-file=stub.py={HERE}/stub.py"])
    sh(*K, "apply", "-f", "-", inp=STUB_MANIFEST)
    sh(*K, "-n", "aruba-stub", "rollout", "status", "deploy/aruba-stub", "--timeout=120s")

    wait("RestDefinition Ready", lambda: sh(*K, "-n", "krateo-system", "get", "restdefinition", RD, "-o",
         "jsonpath={.status.conditions[?(@.type=='Ready')].status}", check=False).stdout.strip() == "True", 600, 10)
    wait("CRD established", lambda: sh(*K, "get", "crd", "alertrules.arubacloud.ogen.krateo.io", "-o",
         "jsonpath={.status.conditions[?(@.type=='Established')].status}", check=False).stdout.strip() == "True")
    wait("controller deployment AVAILABLE (availableReplicas >= 1, not merely named)",
         lambda: controller_available(sh(*K, "-n", "krateo-system", "get", "deploy", "-o", "json", check=False, quiet=True).stdout))
    sh(*K, "-n", "krateo-system", "patch", "restdefinition", RD, "--type=merge", "-p",
       json.dumps({"spec": {"serverURL": f"http://{STUB_HOST}"}}))
    print("serverURL now:", sh(*K, "-n", "krateo-system", "get", "restdefinition", RD, "-o", "jsonpath={.spec.serverURL}").stdout)

    # fake credential: generated here, valid nowhere. The stub logs only its length.
    create_idem(K, ["secret", "generic", "arubacloud-token", "--from-literal=token=HARNESS-FAKE-TOKEN-not-a-credential"])
    sh(*K, "apply", "-f", f"{REPO}/samples/metering/alertrule-configuration.yaml")
    cr = yaml.safe_load(open(f"{REPO}/samples/metering/alertrule.yaml"))
    cr["spec"]["projectId"] = "stub-project"
    cr["spec"]["properties"]["alertInfo"]["serviceTypology"] = SENT
    cr["spec"]["properties"]["alertInfo"]["serviceCategory"] = "SENTINEL-CATEGORY-7f3a"
    json.dump(cr, open(f"{OUT}/cr.json", "w"), indent=1)
    sh(*K, "apply", "-f", f"{OUT}/cr.json")

    # Wait for the CONDITION the capture is for (a findby GET and, later, the create POST), counted over
    # decoded RECORDS. A timeout is a VOID after the evidence is saved: it never reads as "not sent".
    recs, met = capture_requests(lambda: sh(*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub", check=False, quiet=True).stdout)
    open(f"{OUT}/requests.jsonl", "w").write("\n".join(json.dumps(r, sort_keys=True) for r in recs) + ("\n" if recs else ""))
    ctl = subprocess.run([*K, "-n", "krateo-system", "logs", "deploy/arubacloud-metering-alertrule-v1-0-controller",
                          "--tail=200"], capture_output=True, text=True)
    open(f"{OUT}/controller.log", "w").write(ctl.stdout + ctl.stderr)
    print("captured records:", len(recs), "| findby GET then create POST seen:", met)
    # #253: the saved CR and its generation. Absent observedGeneration is not an error (not converged); a mismatch VOIDs.
    cr_txt = sh(*K, "get", "alertrules.arubacloud.ogen.krateo.io", cr["metadata"]["name"], "-n",
                cr["metadata"].get("namespace", "default"), "-o", "json", check=False, quiet=True).stdout
    open(f"{OUT}/cr-live.json", "w").write(cr_txt)
    print(harness.attribute_saved(cr_txt, f"alertrules/{cr['metadata']['name']}")[1])
    if not met:
        raise harness.Void(f"timed out after {CAPTURE_TIMEOUT:.0f}s: the findby GET followed by the create POST never both "
                           f"arrived. That is a measurement that did not complete, NOT evidence that they were not sent")


# ------------------------------------------------------------------ self-test
def self_test():
    """Offline. The waits are exercised with a fake clock; main() is run end to end with `sh` faked, so the
    controller wait, the capture wait and the generation wiring are tested where they are CALLED."""
    import contextlib
    import io
    import tempfile
    import types
    import shutil
    import waits
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)
    L = "/projects/p/providers/Aruba.Insight/alertRules"
    rec = lambda m, path, **kw: dict({"method": m, "path": path, "raw_query": "api-version=1.0", "body": None}, **kw)
    text = lambda *rs: "\n".join(json.dumps(r) for r in rs) + "\n"
    deploy = lambda name, avail: json.dumps({"items": [{"metadata": {"name": name},
                                                         "status": ({"availableReplicas": avail} if avail is not None else {})}]})

    print("self-test: the stub's manifest")
    docs = list(yaml.safe_load_all(STUB_MANIFEST))
    arm("it parses as a Deployment and a Service", [d["kind"] for d in docs] == ["Deployment", "Service"])
    print("self-test: controller wait (#241 4) -- readiness, not a name")
    arm("a Deployment NAMED for the kind with 0 available replicas is NOT available (the old name match said yes)",
        not controller_available(deploy(RD + "-v1-0-0-controller", 0)))
    arm("... with no status at all: not available", not controller_available(deploy(RD + "-controller", None)))
    arm("... with 1 available replica: available", controller_available(deploy(RD + "-controller", 1)))
    arm("... an available Deployment for ANOTHER kind does not count", not controller_available(deploy("arubacloud-x-controller", 1)))
    arm("unparseable input is not available (never True)", not controller_available("error: not json"))

    print("self-test: capture wait (#241 4) -- records, a condition, a verdict on timeout")

    class Clock:
        def __init__(self):
            self.t = 0.0

        def __call__(self):
            return self.t

        def sleep(self, s):
            self.t += s

    def cap(texts, timeout=240.0):
        """capture_requests over a log that grows through `texts`, on a fake clock."""
        clk, seq, n = Clock(), list(texts), [0]

        def fetch():
            v = seq[min(n[0], len(seq) - 1)]
            n[0] += 1
            return v
        w = lambda f, p, timeout, step: waits.wait_until(f, p, timeout=timeout, step=step, clock=clk, sleep=clk.sleep)
        return capture_requests(fetch, waiter=w, timeout=timeout) + (clk.t, n[0])
    findby, post = rec("GET", L), rec("POST", L)
    recs, met, t, polls = cap([text(findby, post)])
    arm("findby GET then create POST -> met on the first poll, 0s waited", met and len(recs) == 2 and t == 0.0, f"t={t}")
    saved_sleep = time.sleep
    calls = []
    time.sleep = lambda s: calls.append(s)
    try:
        cap([text(findby, post)])
    finally:
        time.sleep = saved_sleep
    arm("a satisfied condition is not followed by a fixed sleep (the old code slept 20s regardless)", calls == [], str(calls))
    recs, met, t, polls = cap([text(findby), text(findby, post)])
    arm("the POST arrives on a later poll -> met, after waiting for it", met and t > 0 and polls == 2, f"t={t}")
    recs, met, t, polls = cap([text(findby, rec("GET", L + "/abc"))])
    arm("TWO records, neither the create (old count('\"method\"') >= 2 said yes) -> NOT met", not met)
    recs, met, t, polls = cap([text(rec("GET", L, body={"method": "x", "n": {"method": "y"}}))])
    arm("ONE record whose body holds the key \"method\" twice (a substring count of 3) -> NOT met", not met and len(recs) == 1)
    recs, met, t, polls = cap([text(post, findby)])
    arm("the POST BEFORE the findby does not satisfy 'POST after findby'", not met)
    recs, met, t, polls = cap([text(findby)], timeout=60.0)
    arm("never satisfied -> (records, met=False) at the deadline: a timeout is reported, not read as 'not sent'",
        not met and len(recs) == 1 and t >= 60.0, f"t={t}")
    recs, met, _, _ = cap([json.dumps(findby) + json.dumps(post) + "\n"])
    arm("two records on ONE line (the threaded stub does this) are both decoded", met and len(recs) == 2)
    try:
        cap(['{"method": "GET"} garbage'])
        raised = False
    except ValueError:
        raised = True
    arm("an undecodable fragment raises; it is not skipped", raised)

    print("self-test: main() end to end with kubectl faked (the wiring is exercised where it is called)")
    nm = {"name": "example-alertrule", "generation": 2}
    cr_fix = {"equal": {"metadata": nm, "status": {"observedGeneration": 2}},
              "absent": {"metadata": nm, "status": {}},
              "mismatch": {"metadata": nm, "status": {"observedGeneration": 1}}}
    g = globals()
    keep = {k: g[k] for k in ("sh", "REPO", "OUT", "time", "wait_until")}

    def drive(log_text, cr, avail=1):
        out = tempfile.mkdtemp(prefix="run-selftest-")
        clk = Clock()

        class Res:
            def __init__(self, o=""):
                self.stdout, self.stderr, self.returncode = o, "", 0

        def fake_sh(*a, inp=None, check=True, quiet=False):
            if "crd" in a or ("restdefinition" in a and "get" in a):
                return Res("True")
            if "deploy" in a and "get" in a:
                return Res(deploy(RD + "-v1-0-controller", avail))
            if "logs" in a:
                return Res(log_text)
            if "get" in a and "alertrules.arubacloud.ogen.krateo.io" in a:
                return Res(json.dumps(cr) if cr is not None else "")
            return Res("")
        g.update(sh=fake_sh, REPO=os.path.join(HERE, "..", "..", ".."), OUT=out)
        g["time"] = types.SimpleNamespace(time=clk, sleep=clk.sleep, monotonic=clk)
        g["wait_until"] = lambda f, p, timeout=120.0, step=4.0: waits.wait_until(f, p, timeout=timeout, step=step, clock=clk, sleep=clk.sleep)
        real_run = subprocess.run
        subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout="ctl-log", stderr="", returncode=0)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                try:
                    main()
                    return "returned", buf.getvalue(), out
                except harness.Void:
                    return "void", buf.getvalue(), out
                except SystemExit as e:
                    return f"exit: {e}", buf.getvalue(), out
        finally:
            subprocess.run = real_run
            g.update(keep)
    full = text(findby, post, rec("GET", L + "/abc"))
    outs = []
    try:
        r = drive(full, cr_fix["equal"])
        outs.append(r)
        arm("complete capture + equal generations -> main() returns and reports 'verified at generation 2'",
            r[0] == "returned" and "verified at generation 2" in r[1], r[0])
        nlines = lambda d: len(open(d + "/requests.jsonl").read().splitlines()) if os.path.exists(d + "/requests.jsonl") else -1
        arm("... requests.jsonl holds the 3 RECORDS, one per line", nlines(r[2]) == 3, f"lines={nlines(r[2])}")
        arm("... and the CR it attributed is saved (cr-live.json)", os.path.exists(r[2] + "/cr-live.json") and json.load(open(r[2] + "/cr-live.json")) == cr_fix["equal"])
        r = drive(full, cr_fix["absent"])
        outs.append(r)
        arm("observedGeneration ABSENT -> main() returns (NOT a VOID), 'NOT converged'",
            r[0] == "returned" and "NOT converged" in r[1] and "verified at" not in r[1], r[0])
        r = drive(full, cr_fix["mismatch"])
        outs.append(r)
        arm("generation 2 vs observed 1 -> main() VOIDs", r[0] == "void", r[0])
        r = drive(full, None)
        outs.append(r)
        arm("the CR came back EMPTY -> main() VOIDs (not 'nothing to attribute')", r[0] == "void", r[0])
        r = drive(text(findby), cr_fix["equal"])
        outs.append(r)
        arm("capture never completes -> main() VOIDs with the 'NOT evidence that they were not sent' text",
            r[0] == "void" and "NOT evidence that they were not sent" in r[1], r[0])
        arm("... AFTER saving what it had (requests.jsonl has the 1 record, cr-live.json is there)",
            nlines(r[2]) == 1 and os.path.exists(r[2] + "/cr-live.json"), f"lines={nlines(r[2])}")
        r = drive(full, cr_fix["equal"], avail=0)
        outs.append(r)
        arm("controller Deployment present with 0 available replicas -> main() stops at the controller wait",
            r[0].startswith("exit: timeout waiting for controller deployment"), r[0])
    finally:
        g.update(keep)
        for o in outs:
            shutil.rmtree(o[2], ignore_errors=True)
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(self_test()) if SELF_TEST else main()
