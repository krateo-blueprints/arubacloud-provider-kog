#!/usr/bin/env python3
"""Positive controls on the live harness. usage: control.py <outdir>

Step A: Configuration findby api-version '1.0' -> '9.9' and findby.serviceTypology -> CONFIG-TYPOLOGY-C1.
        Read the Configuration back (does the API server keep the field?), then apply a NEW CR
        (new CR => immediate findby) and diff the findby query.
Step B: a CR whose spec serviceTypology differs again (SPEC-TYPOLOGY-B2), to show the spec value is not
        what moves the query.
"""
import json, subprocess, sys, time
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


def wait_for(name, before):
    end = time.time() + 120
    while time.time() < end:
        new = stub_lines()[before:]
        if any(r["method"] == "GET" and r["raw_query"] and "/alertRules?" in r["path"] + "?" for r in new) and len(new) >= 1:
            time.sleep(8)
            return stub_lines()[before:]
        time.sleep(4)
    return stub_lines()[before:]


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
ra = wait_for("control-a", n0)
show("A: Configuration findby={api-version:9.9, serviceTypology:CONFIG-TYPOLOGY-C1}, spec typology SPEC-TYPOLOGY-A1", ra)

# Step B: restore config findby to the sample's, new CR with different spec value
cfg["spec"]["configuration"]["query"]["findby"] = {"api-version": "1.0"}
print(run("apply", "-f", "-", inp=json.dumps(cfg)))
n1 = len(stub_lines())
print(run("apply", "-f", "-", inp=new_cr("control-b", "SPEC-TYPOLOGY-B2")))
rb = wait_for("control-b", n1)
show("B: Configuration as sample, spec typology SPEC-TYPOLOGY-B2", rb)
json.dump(stub_lines(), open(f"{OUT}/requests-all.json", "w"), indent=1)
