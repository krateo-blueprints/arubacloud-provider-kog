#!/usr/bin/env python3
"""Positive controls on the live harness. usage: control.py <outdir>

Step A: Configuration findby api-version '1.0' -> '9.9' and findby.serviceTypology -> CONFIG-TYPOLOGY-C1.
        Read the Configuration back (does the API server keep the field?), then apply a NEW CR
        (new CR => immediate findby) and diff the findby query.
Step B: a CR whose spec serviceTypology differs again (SPEC-TYPOLOGY-B2), to show the spec value is not
        what moves the query.
"""
import json, os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from waits import is_request, wait_until
OUT = sys.argv[1]
K = ["kubectl", "--context", "kind-kog-stub-harness"]


def run(*a, inp=None):
    r = subprocess.run([*K, *a], input=inp, text=True, capture_output=True)
    return r.stdout + r.stderr


def stub_lines():
    out = run("-n", "aruba-stub", "logs", "deploy/aruba-stub")
    return [json.loads(l) for l in out.splitlines() if l.startswith("{")]


def new_cr(name, typ):
    cr = json.load(open(f"{OUT}/cr.json"))
    cr["metadata"]["name"] = name
    cr["spec"]["metadata"]["name"] = name
    cr["spec"]["properties"]["alertInfo"]["serviceTypology"] = typ
    return json.dumps(cr)


def wait_for(name, before, query_has):
    """Return when the controller's findby GET (exact list path, carrying `query_has`) has been
    followed by its create POST, or when the timeout fires. Both are real conditions; the old
    version returned after the first GET plus a fixed sleep (#241)."""
    def pred(recs):
        new = recs[before:]
        g = [i for i, r in enumerate(new) if is_request(r, "GET", "/alertRules", query_has)]
        return bool(g) and any(is_request(r, "POST", "/alertRules") for r in new[g[0]:])
    recs, met = wait_until(stub_lines, pred, timeout=120, step=4)
    if not met:
        print(f"WARNING {name}: condition not met in 120s (findby GET with {query_has!r} then POST); "
              f"what follows is INCOMPLETE, not 'not sent'")
    return recs[before:]


def show(tag, recs):
    print(f"--- {tag}")
    for r in recs:
        print(f'  {r["method"]} {r["path"]}?{r["raw_query"]}  -> {r["status"]}')


# Step A
cfg = json.loads(run("get", "alertruleconfiguration", "alertrule-config", "-o", "json"))
cfg["spec"]["configuration"]["query"]["findby"] = {"api-version": "9.9", "serviceTypology": "CONFIG-TYPOLOGY-C1"}
for k in ("resourceVersion", "uid", "creationTimestamp", "generation", "managedFields"):
    cfg["metadata"].pop(k, None)
print(run("apply", "-f", "-", inp=json.dumps(cfg)))
back = json.loads(run("get", "alertruleconfiguration", "alertrule-config", "-o", "json"))
print("Configuration stored findby =", json.dumps(back["spec"]["configuration"]["query"].get("findby")))
n0 = len(stub_lines())
print(run("apply", "-f", "-", inp=new_cr("control-a", "SPEC-TYPOLOGY-A1")))
ra = wait_for("control-a", n0, "api-version=9.9")
show("A: Configuration findby={api-version:9.9, serviceTypology:CONFIG-TYPOLOGY-C1}, spec typology SPEC-TYPOLOGY-A1", ra)

# Step B: restore config findby to the sample's, new CR with different spec value
cfg["spec"]["configuration"]["query"]["findby"] = {"api-version": "1.0"}
print(run("apply", "-f", "-", inp=json.dumps(cfg)))
n1 = len(stub_lines())
print(run("apply", "-f", "-", inp=new_cr("control-b", "SPEC-TYPOLOGY-B2")))
rb = wait_for("control-b", n1, "api-version=1.0")
show("B: Configuration as sample, spec typology SPEC-TYPOLOGY-B2", rb)
json.dump(stub_lines(), open(f"{OUT}/requests-all.json", "w"), indent=1)
