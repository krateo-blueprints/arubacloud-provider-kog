#!/usr/bin/env python3
"""Positive controls on the live harness. usage: control.py <outdir> [--cluster NAME]

Step A: Configuration findby api-version '1.0' -> '9.9', plus findby.serviceTypology = CONFIG-TYPOLOGY-C1,
        which the Configuration no longer has (#203). Read the Configuration back (the API server must
        have dropped it), then apply a NEW CR (new CR => immediate findby) and read the findby query:
        api-version 9.9 shows that a Configuration value reaches it, serviceTypology must not.
Step B: a CR whose spec serviceTypology differs again (SPEC-TYPOLOGY-B2), to show the spec value is not
        what moves the query.

Every step is JUDGED (#241): the control exits 0 only if each assertion in `judge_step` holds, 1 if any
fails, 2 (VOID) if a step's wait timed out, because an incomplete capture proves nothing either way.
`python3 -I control.py --self-test` is offline and proves the judge can fail. Default cluster:
kog-stub-harness.
"""
import copy, json, os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
from waits import is_request, wait_until
SELF_TEST = sys.argv[1:] == ["--self-test"]
CL, _argv = harness.take_cluster([] if SELF_TEST else sys.argv[1:], "kog-stub-harness")
OUT = _argv[0] if _argv else None
K = ["kubectl", "--context", f"kind-{CL}"]
LIST = "/alertRules"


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
    """Return (records, met) when the controller's findby GET (exact list path, carrying `query_has`)
    has been followed by its create POST, or when the timeout fires. Both are real conditions; the old
    version returned after the first GET plus a fixed sleep (#241)."""
    def pred(recs):
        new = recs[before:]
        g = [i for i, r in enumerate(new) if is_request(r, "GET", LIST, query_has)]
        return bool(g) and any(is_request(r, "POST", LIST) for r in new[g[0]:])
    recs, met = wait_until(stub_lines, pred, timeout=120, step=4)
    if not met:
        print(f"WARNING {name}: condition not met in 120s (findby GET with {query_has!r} then POST); "
              f"what follows is INCOMPLETE, not 'not sent'")
    return recs[before:], met


def show(tag, recs):
    print(f"--- {tag}")
    for r in recs:
        print(f'  {r["method"]} {r["path"]}?{r["raw_query"]}  -> {r["status"]}')


def judge_step(recs, query_has, query_absent, post_has):
    """[(assertion, ok)] for one control window. The first and last assertions require the findby GET and
    the POST to EXIST, so a window without them cannot pass on its 'absent' assertions alone."""
    gets = [r for r in recs if is_request(r, "GET", LIST)]
    out = [("a findby GET carrying " + " and ".join(query_has) + " was sent",
            any(all(is_request(r, "GET", LIST, q) for q in query_has) for r in gets))]
    for q in query_absent:
        out.append((f"{q!r} is ABSENT from every findby GET query",
                    all(q not in (r.get("raw_query") or "") for r in gets)))
    out.append((f"{post_has!r} reached a create POST body (the channel is live, so the absence above is real)",
                any(is_request(r, "POST", LIST) and post_has in json.dumps(r.get("body")) for r in recs)))
    return out


STEP_A = (["api-version=9.9"], ["CONFIG-TYPOLOGY-C1", "SPEC-TYPOLOGY-A1"], "SPEC-TYPOLOGY-A1")
STEP_B = (["api-version=1.0"], ["CONFIG-TYPOLOGY-C1", "SPEC-TYPOLOGY-B2"], "SPEC-TYPOLOGY-B2")


def report(tag, results):
    for n, ok in results:
        print(f"  [{'ok' if ok else 'FAIL'}] {tag}: {n}")
    return [n for n, ok in results if not ok]


def main():
    # Step A
    cfg = json.loads(run("get", "alertruleconfiguration", "alertrule-config", "-o", "json"))
    cfg["spec"]["configuration"]["query"]["findby"] = {"api-version": "9.9", "serviceTypology": "CONFIG-TYPOLOGY-C1"}
    for k in ("resourceVersion", "uid", "creationTimestamp", "generation", "managedFields"):
        cfg["metadata"].pop(k, None)
    # kubectl refuses an unknown field by itself; ignore lets the API server decide, as another client would.
    print(run("apply", "--validate=ignore", "-f", "-", inp=json.dumps(cfg)))
    back = json.loads(run("get", "alertruleconfiguration", "alertrule-config", "-o", "json"))
    stored = back["spec"]["configuration"]["query"].get("findby")
    print("Configuration stored findby =", json.dumps(stored))
    failed = report("A", [("the API server kept api-version and dropped serviceTypology", stored == {"api-version": "9.9"})])
    n0 = len(stub_lines())
    print(run("apply", "-f", "-", inp=new_cr("control-a", "SPEC-TYPOLOGY-A1")))
    ra, met_a = wait_for("control-a", n0, "api-version=9.9")
    show("A: Configuration findby={api-version:9.9}, serviceTypology dropped, spec typology SPEC-TYPOLOGY-A1", ra)

    # Step B: restore config findby to the sample's, new CR with different spec value
    cfg["spec"]["configuration"]["query"]["findby"] = {"api-version": "1.0"}
    print(run("apply", "-f", "-", inp=json.dumps(cfg)))
    n1 = len(stub_lines())
    print(run("apply", "-f", "-", inp=new_cr("control-b", "SPEC-TYPOLOGY-B2")))
    rb, met_b = wait_for("control-b", n1, "api-version=1.0")
    show("B: Configuration as sample, spec typology SPEC-TYPOLOGY-B2", rb)
    json.dump(stub_lines(), open(f"{OUT}/requests-all.json", "w"), indent=1)

    if not (met_a and met_b):
        print("VOID: a wait timed out; the capture is incomplete, so nothing is concluded")
        return 2
    failed += report("A", judge_step(ra, *STEP_A)) + report("B", judge_step(rb, *STEP_B))
    print("control:", f"FAILED {failed}" if failed else "every assertion held")
    return 1 if failed else 0


def self_test():
    fails = []

    def arm(name, ok):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
        if not ok:
            fails.append(name)
    here = os.path.dirname(os.path.abspath(__file__))

    def windows(folder):
        """Step A's and step B's requests in a saved run: each a findby GET and the create POST after it."""
        ev = json.load(open(os.path.join(here, folder, "requests-all.json")))
        ia = next(i for i, r in enumerate(ev) if is_request(r, "GET", LIST, "api-version=9.9"))
        ib = next(i for i, r in enumerate(ev) if i > ia and is_request(r, "GET", LIST, "api-version=1.0")
                  and any(is_request(x, "POST", LIST) and "SPEC-TYPOLOGY-B2" in json.dumps(x.get("body")) for x in ev[i:]))
        return ev[ia:ib], ev[ib:]
    A, B = windows("evidence-203")

    def planted(recs, method, f):
        """A copy with f applied to EVERY such list request: findby reads page by page, so there are several GETs."""
        m = copy.deepcopy(recs)
        if not [f(x) for x in m if is_request(x, method, LIST)]:
            raise SystemExit(f"nothing planted: no {method} {LIST} in the evidence")
        return m
    holds = lambda recs, spec: all(o for _, o in judge_step(recs, *spec))
    print("self-test: the judge on the committed evidence (the real run)")
    arm("step A holds on the evidence", holds(A, STEP_A))
    arm("step B holds on the evidence", holds(B, STEP_B))
    print("self-test: the judge must be ABLE TO FAIL (planted breakage)")
    arm("the run from BEFORE #203, where the Configuration still had the field -> step A FAILS",
        not holds(windows("evidence")[0], STEP_A))
    m = planted(A, "GET", lambda x: x.update(raw_query="api-version=1.0"))
    arm("planted: the Configuration value did NOT reach the query -> step A FAILS", not holds(m, STEP_A))
    m = planted(A, "GET", lambda x: x.update(raw_query=x["raw_query"] + "&x=SPEC-TYPOLOGY-A1"))
    arm("planted: the SPEC value leaked into the findby query -> step A FAILS", not holds(m, STEP_A))
    m = planted(A, "POST", lambda x: x.update(body={"metadata": {}}))
    arm("planted: the POST lacks the spec value (channel dead) -> step A FAILS, absence is not trusted",
        not holds(m, STEP_A))
    arm("planted: an EMPTY window FAILS (absence assertions must not pass vacuously)", not holds([], STEP_B))
    posts = [x for x in B if is_request(x, "POST", LIST)]
    if not posts:
        raise SystemExit("no create POST in step B's evidence")
    arm("planted: a window with the POST but NO findby GET FAILS (the GET-exists assertion is what stops it)",
        not holds(posts, STEP_B) and not all(o for _, o in judge_step(posts, *STEP_B)[:1]))
    m = planted(B, "GET", lambda x: x.update(raw_query=x["raw_query"] + "&serviceTypology=CONFIG-TYPOLOGY-C1"))
    arm("planted: step B still carries step A's Configuration value (restore failed) -> step B FAILS",
        not holds(m, STEP_B))
    m = planted(B, "GET", lambda x: x.update(path=x["path"] + "/abc"))
    arm("planted: every GET is on a sub-path, not the list -> step B FAILS", not holds(m, STEP_B))
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    if SELF_TEST:
        sys.exit(self_test())
    if not OUT:
        sys.exit(__doc__)
    sys.exit(main())
