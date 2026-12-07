#!/usr/bin/env python3
"""Offline verdict per kind for a prune_kinds.py run (#201). Reads a run directory, no cluster.

    python3 -I tests/experimental/stub-harness/prune_kinds_compare.py OUTDIR [--only Kind,Kind] [--json-out F]
    python3 -I tests/experimental/stub-harness/prune_kinds_compare.py --self-test

For each kind: the stub's requests are attributed to it by collection path (prune_kinds_table.coll_re),
put_compare.compare() classifies every sentinel leaf in the create POST and in the first update
PUT, and the leaves are grouped under the CENSUS paths that scripts/prune_capture.py derives from
the vendored OAS (never typed here). A census path is

  PRUNED      every leaf under it is PRESENT in the POST and ABSENT from the PUT
  SENT        every leaf under it reaches the PUT (the census predicted a prune that did not happen)
  MIXED       some of each
  UNTESTED    the CR carries no leaf under it, or the POST did not carry it (no contrast control)

and every NON-census leaf must be PRESENT in the PUT (else: more absent than the census says).
The CR annotation krateo.io/prune-announced and the UpdateBodyPruned Event are read as well.

      exit 0  every kind: census paths all PRUNED and every other leaf PRESENT
      exit 1  a disagreement with the census, in either direction, on at least one kind
      exit 2  VOID: a kind has no update / no POST / no sentinels, or the log leaks a credential
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import capture  # noqa: E402
import put_compare  # noqa: E402
import prune_capture as pc  # noqa: E402
from prune_kinds_table import TABLE, coll_re  # noqa: E402

ANNOTATION = "krateo.io/prune-announced"


def under(path, census):
    return path == census or path.startswith(census + ".") or path.startswith(census + "[")


def census_state(rows, census_path):
    ls = [r for r in rows if under(r[0], census_path)]
    if not ls or any(r[2] != "PRESENT" for r in ls):
        return "UNTESTED", ls
    n_abs = sum(1 for r in ls if r[3] == "ABSENT")
    if n_abs == len(ls):
        return "PRUNED", ls
    return ("SENT" if n_abs == 0 and all(r[3] == "PRESENT" for r in ls) else "MIXED"), ls


def event_paths(events, name):
    for e in events:
        if e.get("reason") == "UpdateBodyPruned" and (e.get("involvedObject") or {}).get("name") == name:
            p = pc.parse_message(e.get("message", ""))
            return p
    return None


def judge(kind, spec, recs, expected, cr_live, events):
    """-> dict verdict for one kind. spec is {'coll','spec'}; cr is built from it."""
    pat = coll_re(spec["coll"])
    mine = [r for r in recs if pat.match(r["path"])]
    cr = {"spec": spec["spec"]}
    code, head, rows = put_compare.compare(mine, cr, "")
    v = {"kind": kind, "code": code, "head": head, "census": expected.get(kind, []), "rows": rows}
    if code == 2:
        v["verdict"] = "VOID"
        return v
    v["states"] = {c: census_state(rows, c)[0] for c in v["census"]}
    cen_leaves = lambda p: any(under(p, c) for c in v["census"])
    v["non_census_absent"] = [r[0] for r in rows if not cen_leaves(r[0]) and r[3] != "PRESENT"]
    v["non_census_absent_in_post"] = [r[0] for r in rows if not cen_leaves(r[0]) and r[3] != "PRESENT" and r[2] == "PRESENT"]
    ok = all(s == "PRUNED" for s in v["states"].values()) and not v["non_census_absent"]
    v["verdict"] = "AGREES" if ok else "DISAGREES"
    ann = ((cr_live or {}).get("metadata") or {}).get("annotations", {}).get(ANNOTATION)
    v["annotation"] = ann
    ep = event_paths(events, spec["spec"]["metadata"]["name"])
    v["event"] = None if ep is None else (ep.get("removed") if ep.get("parsed") else "UNPARSED")
    return v


def run(out, only=None):
    recs = capture.load(os.path.join(out, "requests.jsonl"))
    bad = capture.leaks(recs)
    if bad:
        print("VOID: credential-named field(s) not redacted:", ", ".join(bad))
        return 2, []
    expected = pc.derive_expected()
    events = json.load(open(os.path.join(out, "events.json"))).get("items", [])
    rows_out = []
    for t in [t for t in TABLE if not only or t['kind'] in only]:
        p = os.path.join(out, "cr-live", t["kind"] + ".json")
        live = json.load(open(p)) if os.path.exists(p) and os.path.getsize(p) else None
        rows_out.append(judge(t["kind"], t, recs, expected, live, events))
    return (2 if any(v["verdict"] == "VOID" for v in rows_out)
            else (1 if any(v["verdict"] == "DISAGREES" for v in rows_out) else 0)), rows_out


def show(vs):
    for v in vs:
        print(f"== {v['kind']}: {v['verdict']}  ({v['head']})")
        if v["verdict"] == "VOID":
            continue
        print(f"   census {v['census']}")
        print(f"   per census path: {v['states']}")
        print(f"   non-census leaves not PRESENT in PUT: {v['non_census_absent'] or 'none'}")
        print(f"   annotation {ANNOTATION}: {v['annotation']}  | UpdateBodyPruned event removed: {v['event']}")


def self_test():
    fails = []

    def arm(name, ok):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
        if not ok:
            fails.append(name)
    t = {"coll": "/projects/{p}/providers/Aruba.X/things", "spec": {"metadata": {"name": "n"},
         "properties": {"keep": "K1", "gone": {"a": "G1", "b": "G2"}}}}

    def rec(m, path, body):
        return {"method": m, "path": path, "raw_query": "", "query": [], "headers": {}, "body": body}
    base = "/projects/p/providers/Aruba.X/things"
    post = rec("POST", base, t["spec"])
    pruned = rec("PUT", base + "/i", {"metadata": {"name": "n"}, "properties": {"keep": "K1"}})
    full = rec("PUT", base + "/i", t["spec"])
    ex = {"K": ["properties.gone"]}
    v = judge("K", t, [post, pruned], ex, None, [])
    arm("planted prune of exactly the census path -> AGREES, state PRUNED", v["verdict"] == "AGREES" and v["states"] == {"properties.gone": "PRUNED"})
    v = judge("K", t, [post, full], ex, None, [])
    arm("census predicts a prune but the PUT carries it -> DISAGREES, state SENT", v["verdict"] == "DISAGREES" and v["states"] == {"properties.gone": "SENT"})
    v = judge("K", t, [post, rec("PUT", base + "/i", {"metadata": {"name": "n"}, "properties": {"gone": {"a": "G1", "b": "G2"}}})], ex, None, [])
    arm("a non-census leaf missing from the PUT -> DISAGREES and named", v["verdict"] == "DISAGREES" and v["non_census_absent"] == ["properties.keep"])
    v = judge("K", t, [post, rec("PUT", base + "/i", {"metadata": {"name": "n"}, "properties": {"keep": "K1", "gone": {"a": "G1"}}})], ex, None, [])
    arm("half of a census path pruned -> MIXED, not PRUNED", v["states"] == {"properties.gone": "MIXED"})
    v = judge("K", t, [post], ex, None, [])
    arm("no PUT at all -> VOID, never 'nothing pruned'", v["verdict"] == "VOID")
    v = judge("K", t, [pruned], ex, None, [])
    arm("no POST contrast -> VOID", v["verdict"] == "VOID")
    other = rec("PUT", "/projects/p/providers/Aruba.X/things/i/sub/j", {"properties": {"keep": "K1"}})
    v = judge("K", t, [post, other], ex, None, [])
    arm("a PUT to a nested collection is not this kind's update", v["verdict"] == "VOID")
    peer = coll_re("/projects/{p}/providers/Aruba.Network/vpcs/{v}/vpcPeerings")
    arm("vpcPeerings does not claim vpcPeeringRoutes requests",
        not peer.match("/projects/p/providers/Aruba.Network/vpcs/v/vpcPeerings/g/vpcPeeringRoutes"))
    print("self-test: the committed evidence, if present")
    ev = os.path.join(HERE, "evidence-prune-kinds")
    if os.path.exists(os.path.join(ev, "requests.jsonl")):
        code, vs = run(ev)
        arm("evidence: every one of the 11 kinds has a non-VOID verdict", code != 2 and len(vs) == len(TABLE))
        by = {v["kind"]: v for v in vs}
        arm("evidence: 9 kinds AGREE with the census, exactly the census paths absent from the PUT",
            sorted(k for k, v in by.items() if v["verdict"] == "AGREES") ==
            sorted(set(by) - {"VpcPeering", "VpcPeeringRoute"}))
        arm("evidence: VpcPeering and VpcPeeringRoute lose their WHOLE properties section (census names only metadata.location)",
            by["VpcPeering"]["non_census_absent"] == ["properties.remoteVpc.uri"]
            and sorted(by["VpcPeeringRoute"]["non_census_absent"]) == ["properties.billingPlan.billingPeriod",
                "properties.localNetworkAddress", "properties.remoteNetworkAddress"]
            and all(v["non_census_absent_in_post"] == v["non_census_absent"] for v in (by["VpcPeering"], by["VpcPeeringRoute"])))
        arm("evidence: every kind carries the krateo.io/prune-announced annotation and an UpdateBodyPruned Event naming the census paths",
            all(v["annotation"] and v["event"] == v["census"] for v in vs))
        arm("evidence: the Kaas create POST carries the client secret only in redacted form",
            all(isinstance(r["body"]["properties"]["identity"]["clientSecret"], str)
                and r["body"]["properties"]["identity"]["clientSecret"].startswith("<redacted:")
                for r in capture.load(os.path.join(ev, "requests.jsonl"))
                if r["method"] == "POST" and r["path"].endswith("/Aruba.Container/kaas")))
        arm("evidence: every kind's census list equals the derived one",
            all(v["census"] == pc.derive_expected()[v["kind"]] for v in vs))
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--self-test"]:
        sys.exit(self_test())
    if a and not a[0].startswith("-"):
        only = a[a.index("--only") + 1].split(",") if "--only" in a else None
        code, vs = run(a[0], only)
        show(vs)
        if "--json-out" in a:
            json.dump(vs, open(a[a.index("--json-out") + 1], "w"), indent=1, default=list)
        sys.exit(code)
    sys.exit(__doc__)
