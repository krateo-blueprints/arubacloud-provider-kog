#!/usr/bin/env python3
"""Stage 2: deploy the stub, point the AlertRule RestDefinition at it via spec.serverURL, apply one
AlertRule CR, wait for the controller to observe, dump the captured requests.

usage: run.py <repo> <outdir> [--cluster NAME] [--teardown]
--teardown deletes the cluster when this run ends, however it ends (run in a child, deleted by
this process in a finally). Re-running is safe: namespace, configmap and secret are applied.
No repo file and nothing under openapi/ is modified: spec.serverURL is patched onto the live
RestDefinition object only.
"""
import json, subprocess, sys, time, os, yaml
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import harness
CL, _argv = harness.take_cluster(sys.argv[1:], "kog-stub-harness")
TEARDOWN, _argv = harness.take_flag(_argv, "--teardown")
if len(_argv) != 2:
    sys.exit(__doc__)
if TEARDOWN:
    sys.exit(harness.run_then_teardown(CL, [sys.executable, os.path.abspath(__file__), *_argv, "--cluster", CL]))
REPO, OUT = _argv
CTX = f"kind-{CL}"
K = ["kubectl", "--context", CTX]
SENT = "SENTINEL-TYPOLOGY-7f3a"
STUB_HOST = "aruba-stub.aruba-stub.svc.cluster.local:8080"


def sh(*a, inp=None, check=True):
    print("+", " ".join(a), flush=True)
    r = subprocess.run(a, input=inp, text=True, capture_output=True)
    if r.stdout.strip():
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


sh("docker", "pull", "-q", "python:3.12-alpine", check=False)
sh("kind", "load", "docker-image", "python:3.12-alpine", "--name", CL)
create_idem(K, ["ns", "aruba-stub"])
create_idem([*K, "-n", "aruba-stub"], ["configmap", "stub-src", f"--from-file=stub.py={HERE}/stub.py"])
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

RD = "arubacloud-metering-alertrule"
wait("RestDefinition Ready", lambda: sh(*K, "-n", "krateo-system", "get", "restdefinition", RD, "-o",
     "jsonpath={.status.conditions[?(@.type=='Ready')].status}", check=False).stdout.strip() == "True", 600, 10)
wait("CRD established", lambda: sh(*K, "get", "crd", "alertrules.arubacloud.ogen.krateo.io", "-o",
     "jsonpath={.status.conditions[?(@.type=='Established')].status}", check=False).stdout.strip() == "True")
wait("controller deployment available", lambda: sh(*K, "-n", "krateo-system", "get", "deploy", "-o", "name",
     check=False).stdout.count("alertrule") > 0)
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

# wait until the stub has seen a findby GET and a following request
def seen():
    lg = sh(*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub", check=False).stdout
    return lg if lg.count('"method"') >= 2 else None
try:
    wait("captured requests", seen, 240, 8)
except SystemExit as e:
    print(e)
time.sleep(20)
lg = subprocess.run([*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub"], capture_output=True, text=True).stdout
open(f"{OUT}/requests.jsonl", "w").write(lg)
ctl = subprocess.run([*K, "-n", "krateo-system", "logs", "deploy/arubacloud-metering-alertrule-v1-0-controller",
                      "--tail=200"], capture_output=True, text=True)
open(f"{OUT}/controller.log", "w").write(ctl.stdout + ctl.stderr)
print("captured lines:", lg.count("\n"))
