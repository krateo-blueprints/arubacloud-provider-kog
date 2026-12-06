#!/usr/bin/env python3
"""Self-checking harness for the oasgen-provider#1177 fixture pair.

    python3 -I tests/oasgen-1177/check_1177.py
    python3 -I tests/oasgen-1177/check_1177.py --self-test

      exit 0  every row of the calibration table matches the offline resolver, and both
              fixtures declare exactly the keys the table assigns to them
      exit 1  a row disagrees (resolver or table is wrong; NEVER adjust the table to fit:
              the LIVE column was measured on a cluster)
      exit 2  VOID: the walk read zero schemas / a document would not resolve

The resolver is scripts/type_drift_sweep.py's (load_configmaps, doc_for, op_of,
response_schema, walk), which flattens allOf and resolves $ref.

CALIBRATION. LIVE is what the oasgen-provider renderer did in a real render against the
vendored schedule.json (warned / did not warn). The resolver column is the offline
reachability the LIVE column was cross-checked against. Five for five, including the
negative row.
"""
import copy
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import yaml  # noqa: E402
import type_drift_sweep as tds  # noqa: E402

WARNS = os.path.join(HERE, "backuppolicyassignment-warns.yaml")
CLEAN = os.path.join(HERE, "backuppolicyassignment-clean.yaml")

# key -> (live renderer warned?, reachable from get response schema?, fixture)
CALIBRATION = {
    "linkedResources":             (True,  False, "warns"),
    "properties.linkedResources":  (True,  False, "warns"),
    "location":                    (True,  False, "warns"),
    "thisKeyDoesNotExistAnywhere": (True,  False, "warns"),
    "properties.backupPolicy":     (False, True,  "clean"),
}
# The kind's own declared fields: reachable, in the clean fixture, not in the live table.
DECLARED_REACHABLE = ["metadata.id", "status.failureReason", "status.error"]
EXPECT_REACHABLE_PATHS = 40   # measured on this document
WANT_OAS = "configmap://krateo-system/arubacloud-schedule-openapi/schedule.json"


class Void(Exception):
    pass


def reachable_paths(walk=tds.walk):
    """Resolve the get response schema of the warns fixture and walk it."""
    cms = tds.load_configmaps()
    with open(WARNS, encoding="utf-8") as fh:
        d = yaml.safe_load(fh)
    spec = d["spec"]
    verbs = {v["action"]: v for v in spec["resource"]["verbsDescription"]}
    problems = []
    doc = tds.doc_for(spec["oasPath"], cms, problems, "fixture")
    if doc is None:
        raise Void("; ".join(problems))
    op = tds.op_of(doc, verbs["get"])
    rs = tds.response_schema(doc, op) if op else None
    if rs is None:
        raise Void("get verb / response schema did not resolve in %s" % spec["oasPath"])
    stats = {}
    paths = walk(doc, rs, stats=stats)
    if stats.get("schemas", 0) == 0 or not paths:
        raise Void("walk read zero schemas")
    return set(paths), stats["schemas"]


def fixture_keys(path):
    with open(path, encoding="utf-8") as fh:
        d = yaml.safe_load(fh)
    return d["spec"]["resource"]["additionalStatusFields"], d["spec"]["oasPath"]


def check(table=CALIBRATION, walk=tds.walk, verbose=True):
    """Return (failures, schemas_walked). Raises Void."""
    paths, nschemas = reachable_paths(walk)
    fails = []
    if len(paths) != EXPECT_REACHABLE_PATHS:
        fails.append("reachable path count %d != calibrated %d"
                     % (len(paths), EXPECT_REACHABLE_PATHS))
    for key, (live_warned, reach, fx) in table.items():
        got = key in paths
        ok = got == reach and (not got) == live_warned
        if verbose:
            print("  %-4s %-30s live=%-9s table-reachable=%-5s resolver-reachable=%s"
                  % ("ok" if ok else "FAIL", key, "warned" if live_warned else "no-warn",
                     reach, got))
        if not ok:
            fails.append("%s: table says reachable=%s live-warned=%s, resolver says "
                         "reachable=%s" % (key, reach, live_warned, got))
    for key in DECLARED_REACHABLE:
        if key not in paths:
            fails.append("declared field %s is not reachable" % key)
    wk, woas = fixture_keys(WARNS)
    ck, coas = fixture_keys(CLEAN)
    want_w = sorted(k for k, v in table.items() if v[2] == "warns")
    want_c = sorted([k for k, v in table.items() if v[2] == "clean"] + DECLARED_REACHABLE)
    if sorted(wk) != want_w:
        fails.append("warns fixture keys %s != table %s" % (sorted(wk), want_w))
    if sorted(ck) != want_c:
        fails.append("clean fixture keys %s != table %s" % (sorted(ck), want_c))
    for k in ck:
        if k not in paths:
            fails.append("clean fixture key %s is unreachable" % k)
    for k in wk:
        if k in paths:
            fails.append("warns fixture key %s is reachable" % k)
    if woas != WANT_OAS or coas != WANT_OAS:
        fails.append("oasPath is not %s" % WANT_OAS)
    # The table needs both outcomes, or it cannot tell warn-always from warn-never.
    if not any(v[0] for v in table.values()) or all(v[0] for v in table.values()):
        fails.append("table has only one live outcome: it cannot pin behaviour")
    return fails, nschemas


def run(table=CALIBRATION, walk=tds.walk, verbose=True):
    try:
        fails, n = check(table, walk, verbose)
    except Void as e:
        print("VOID: %s" % e)
        return 2, 0
    if fails:
        for f in fails:
            print("  ! %s" % f)
        print("FAILED")
        return 1, n
    print("OK: schemas walked %d, reachable paths %d, %d calibration rows reproduce"
          % (n, EXPECT_REACHABLE_PATHS, len(table)))
    return 0, n


def broken_walk(doc, schema, *a, **kw):
    """A resolver that resolves $ref but does not descend into nested objects.

    NOTE this document declares no allOf at all (grep -c allOf configmaps/*schedule*.yaml is
    0), so the allOf-skipping walk that has misled this repo twice is INERT here: planted, it
    still returns all 40 paths. It cannot be this harness's broken-resolver plant.
    """
    f = tds.flatten(doc, schema)
    if kw.get("stats") is not None:
        kw["stats"]["schemas"] = 1
    return {n: (frozenset(), False) for n in f.get("properties", {})}


def _refuse_under_optimize():
    """Bare asserts are the control layer here; `python -O` / PYTHONOPTIMIZE strips them
    and the run would exit 0 having checked nothing. A control that cannot run must not
    report success (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("check_1177.py --self-test: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def self_test():
    _refuse_under_optimize()
    print("-- clean run")
    rc, _ = run(verbose=False)
    assert rc == 0, "clean run exit %d" % rc
    print("-- plant 1: corrupted expectation (flip properties.backupPolicy to warned)")
    bad = copy.deepcopy(CALIBRATION)
    bad["properties.backupPolicy"] = (True, True, "clean")
    rc1, _ = run(bad, verbose=False)
    print("   run exit %d" % rc1)
    print("-- plant 2: broken resolver (walk that does not descend into nested objects)")
    rc2, _ = run(walk=broken_walk, verbose=False)
    print("   run exit %d" % rc2)
    print("-- plant 3: resolver that reads zero schemas")
    rc3, _ = run(walk=lambda *a, **k: {}, verbose=False)
    print("   run exit %d" % rc3)
    assert rc1 != 0, "corrupted expectation went undetected"
    assert rc2 != 0, "broken resolver went undetected"
    assert rc3 == 2, "zero-schema walk was not VOID"
    print("self-test OK: clean=0, corrupted expectation=%d, broken resolver=%d, "
          "zero schemas=%d" % (rc1, rc2, rc3))
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    sys.exit(run()[0])
