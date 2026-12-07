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


def update_verb(spec, root=ROOT):
    """'native' | 'delegated' | 'none' for the kind's update verb, read from its RestDefinition. A
    delegated update (`updateApiRef`, a Snowplow RESTAction) never sends the native body, so a
    reading from it would be vacuous: the caller reports NOT_APPLICABLE, not 'nothing pruned'."""
    import yaml
    with open(os.path.join(root, "restdefinitions", spec["prov"], spec["rd"] + ".yaml")) as fh:
        res = yaml.safe_load(fh)["spec"]["resource"]
    if "updateApiRef" in res:
        return "delegated"
    return "native" if any(v.get("action") == "update" for v in res.get("verbsDescription", [])) else "none"


def judge(kind, spec, recs, expected, cr_live, events):
    """-> dict verdict for one kind. spec is {'coll','spec'}; cr is built from it. A spec that names
    its RestDefinition (prov, rd) must have a NATIVE update verb, else NOT_APPLICABLE (distinct from
    'measured, nothing pruned')."""
    if "rd" in spec:
        uv = update_verb(spec)
        if uv != "native":
            return {"kind": kind, "verdict": "NOT_APPLICABLE", "update_verb": uv,
                    "head": f"update verb is {uv}: no native update body exists to measure"}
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
    v["update_verb"] = "native" if "rd" in spec else "n/a"
    # ONE BIT read straight off the wire (no schema resolver involved): is the `properties` key in the
    # first PUT body at all? ABSENT = never assembled; PRESENT = assembled, then thinned a layer down.
    put0 = [r for r in mine if r["method"] in ("PUT", "PATCH")][0]["body"]
    v["put_has_properties_key"] = "properties" in put0
    # every UpdateBody* status condition the live CR carries, VERBATIM ([] at the 1.8.3 pin: none exist)
    v["update_body_conditions"] = [c for c in ((cr_live or {}).get("status") or {}).get("conditions", [])
                                   if str(c.get("type", "")).startswith("UpdateBody")]
    # what the body really lost: in the POST (visible to the instrument), absent from the PUT
    v["dropped"] = [r[0] for r in rows if r[2] == "PRESENT" and r[3] == "ABSENT"]
    named = v["event"] if isinstance(v["event"], list) else []
    v["unannounced"] = [p for p in v["dropped"] if not any(under(p, pc.norm_path(n)) for n in named)]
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
        if v["verdict"] in ("VOID", "NOT_APPLICABLE"):
            continue
        print(f"   update verb: {v['update_verb']}; dropped from the PUT (in the POST, absent from the PUT): {v['dropped']}")
        print(f"   PUT body carries a `properties` key: {v['put_has_properties_key']}  | UpdateBody* conditions on the CR: "
              f"{json.dumps(v['update_body_conditions']) if v['update_body_conditions'] else 'none'}")
        print(f"   NOT named by the Event (the announcement under-reports): {v['unannounced'] or 'none'}")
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
    K246 = ["Backup", "BlockStorage", "Snapshot", "KaasBackup", "Registry", "SecurityGroup", "Subnet",
            "VpcPeering", "VpcPeeringRoute", "VpnTunnel", "Kaas"]
    K247 = ["Restore", "SecurityRule", "VpnRoute"]

    def anchored(v):
        """The wire-anchored CENSUS (typed in prune_capture.py, NOT derived) equals what the PUT lost:
        every CENSUS path PRUNED, nothing else dropped. The derivation is a third party here."""
        cen = list(pc.CENSUS.get(v["kind"], ()))
        return (cen == sorted(cen) and v["census"] == cen
                and all(census_state(v["rows"], c)[0] == "PRUNED" for c in cen)
                and all(any(under(d, c) for c in cen) for d in v["dropped"])
                and not v["non_census_absent"])
    ev = os.path.join(HERE, "evidence-prune-kinds")
    if os.path.exists(os.path.join(ev, "requests.jsonl")):
        code, vs = run(ev, K246)
        arm("evidence #246: every one of the 11 kinds has a non-VOID verdict", code != 2 and len(vs) == len(K246))
        by = {v["kind"]: v for v in vs}
        arm("evidence #246: all 11 kinds AGREE with the corrected census (9 unchanged, VpcPeering and VpcPeeringRoute "
            "now carry their lost properties leaves)", all(v["verdict"] == "AGREES" for v in vs))
        arm("evidence #246: the typed CENSUS equals what the PUT lost, for every kind (anchored to the wire, not the derivation)",
            all(anchored(v) for v in vs))
        arm("evidence #246: the wire bit -- the PUT carries NO `properties` key for VpcPeering/VpcPeeringRoute, and does for Subnet/Kaas",
            by["VpcPeering"]["put_has_properties_key"] is False and by["VpcPeeringRoute"]["put_has_properties_key"] is False
            and by["Subnet"]["put_has_properties_key"] is True and by["Kaas"]["put_has_properties_key"] is True)
        arm("evidence #246: VpcPeering and VpcPeeringRoute lose their WHOLE properties section, all present in the POST",
            by["VpcPeering"]["unannounced"] == ["properties.remoteVpc.uri"]
            and sorted(by["VpcPeeringRoute"]["unannounced"]) == ["properties.billingPlan.billingPeriod",
                "properties.localNetworkAddress", "properties.remoteNetworkAddress"])
        arm("evidence #246: every kind carries the krateo.io/prune-announced annotation; the Event names every census path "
            "for the 9 whole-agreeing kinds and UNDER-REPORTS for the two whole-section kinds",
            all(v["annotation"] for v in vs)
            and all(v["event"] == v["census"] for v in vs if v["kind"] not in ("VpcPeering", "VpcPeeringRoute"))
            and all(v["event"] == ["metadata.location"] for v in (by["VpcPeering"], by["VpcPeeringRoute"])))
        arm("evidence #246: the Kaas create POST carries the client secret only in redacted form",
            all(isinstance(r["body"]["properties"]["identity"]["clientSecret"], str)
                and r["body"]["properties"]["identity"]["clientSecret"].startswith("<redacted:")
                for r in capture.load(os.path.join(ev, "requests.jsonl"))
                if r["method"] == "POST" and r["path"].endswith("/Aruba.Container/kaas")))
        arm("evidence #246: every kind's census list equals the derived one",
            all(v["census"] == pc.derive_expected()[v["kind"]] for v in vs))
    ev = os.path.join(HERE, "evidence-prune-kinds-247")
    if os.path.exists(os.path.join(ev, "requests.jsonl")):
        code, vs = run(ev, K247)
        by = {v["kind"]: v for v in vs}
        arm("evidence #247: Restore, SecurityRule and VpnRoute each have a non-VOID verdict, update verb NATIVE",
            code != 2 and len(vs) == 3 and all(v["update_verb"] == "native" for v in vs))
        arm("evidence #247: all three AGREE with the wire-anchored census (SecurityRule/VpnRoute) or the recorded wire clean (Restore)",
            all(v["verdict"] == "AGREES" and anchored(v) for v in vs))
        arm("evidence #247: SecurityRule and VpnRoute lose their WHOLE properties section (every leaf in the POST, `properties` key absent from the PUT)",
            all(by[k]["dropped"] and by[k]["put_has_properties_key"] is False
                and all(d.startswith("properties.") for d in by[k]["dropped"]) for k in ("SecurityRule", "VpnRoute")))
        arm("evidence #247: Restore's PUT carries `properties` INTACT (key present, leaf PRESENT, nothing dropped): a measured clean, not a blind one",
            by["Restore"]["put_has_properties_key"] is True and by["Restore"]["dropped"] == []
            and "Restore" in pc.WIRE_CLEAN and "Restore" not in pc.CENSUS)
        arm("evidence #247: SecurityRule and VpnRoute are announced NOWHERE (no Event, no annotation, no UpdateBody* condition) while the CR reads Ready/Synced",
            all(by[k]["event"] is None and by[k]["annotation"] is None and by[k]["update_body_conditions"] == []
                and by[k]["unannounced"] == by[k]["dropped"] for k in ("SecurityRule", "VpnRoute")))
        arm("evidence #247: the instrument sees an Event when one exists (Image, the positive control, announced its 8 paths)",
            any(e.get("reason") == "UpdateBodyPruned" and e["involvedObject"]["kind"] == "Image"
                for e in json.load(open(os.path.join(ev, "events.json")))["items"]))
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
