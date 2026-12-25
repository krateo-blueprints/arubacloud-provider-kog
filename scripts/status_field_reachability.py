#!/usr/bin/env python3
"""Which declared additionalStatusFields can the declarations reach, and which are merely unobserved? (#198)

    python3 -I scripts/status_field_reachability.py               # counts + verdict
    python3 -I scripts/status_field_reachability.py --markdown    # the per-field table
    python3 -I scripts/status_field_reachability.py --check-doc docs/status-field-reachability.md
    python3 -I scripts/status_field_reachability.py --self-test

      exit 0  every declaration resolves in its get AND findby response schema; every control held
      exit 1  FINDING -- a declaration that no response schema carries (UNREACHABLE BY DECLARATION),
              or the committed doc's table differs from the one computed here
      exit 2  VOID -- the instrument could not see what it counts: zero definitions, zero
              declarations, a document that would not resolve, an empty schema walk, or a control
              that did not fire. NOT a pass.

OFFLINE. Reads restdefinitions/, configmaps/ (the documents the runtime loads) and tests/ga/chains/, plus the
committed CONTROLLER-HALF result file (tests/experimental/stub-harness/evidence-status-fields/results.json, written
by status_fields.py). No cluster, no credential, no network.

THE CONTROLLER-HALF COLUMN is evidence that the controller lifts a declared field out of a response that CONTAINS
it (a stub served it), and leaves it empty when the stub omitted it. It is NOT evidence that Aruba sends the field,
which is what the next column is for. The result file must cover EXACTLY the 64 in-scope declarations (the
failure-only 55 and the 9 unread-kind identifiers) or the run is VOID.

THE "READ FROM ARUBA" COLUMN is recorded, not re-derived: LIVE_ID and LIVE_FAILED below carry what live runs showed,
with the date. A field without an entry prints "no".

WHAT IT SEPARATES (the two groups have different dispositions):
  UNREACHABLE BY DECLARATION  the path is in no response schema of the get/findby verb. A declaration
                              question for us or the vendor. Measured count at origin/main: 0.
  REACHABLE, UNOBSERVED       the path resolves; nothing has been read because a live resource of a
                              particular kind has not existed. Only a scheduling question.

DENOMINATORS (the issue's numbers were three different ones):
  36 kinds; 88 declarations on 33 kinds; 5 distinct names.
  "23" is a count of KINDS with a parameterless findby ({projectId} only), every one of which declares
  fields. The other 13 kinds have a parent-scoped findby; 10 of those declare fields (26 declarations).

THE CENSUS OUTCOME IS RECORDED, NOT RE-DERIVED. Which 11 of the 23 kinds a live census could not read
(2026-11-14) cannot be recomputed offline; RECORDED_UNREAD below carries it with the reason. What the
script DOES compute is every declaration fact that bears on it (verbs present, billable chain
resource, parameter sources) and it asserts the recorded set is consistent with them.
"""
import argparse
import glob
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile

try:
    import yaml
except ImportError:
    sys.exit("status_field_reachability: PyYAML is required")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

FAILURE_ONLY = ("status.error", "status.failureReason")   # sent by the vendor only for a FAILED resource
BEGIN, END = "<!-- BEGIN status-field-table -->", "<!-- END status-field-table -->"

# 2026-11-14 live census (docs/ and #198): 12 of the 23 parameterless-findby kinds were read. These 11
# were not. basis: "declared" = re-checked below from the definitions; "recorded" = a live or
# decision fact that no file here can re-derive.
RECORDED_UNREAD = {
    "AiKey": ("declared", "declares no create verb, so a CR can never create one; readable only if the account already holds one"),
    "LoadBalancer": ("declared", "declares no create verb, so a CR can never create one; readable only if the account already holds one"),
    "CloudServer": ("recorded", "billable chain resource; excluded as expensive (owner decision, 2026-11-14)"),
    "Dbaas": ("recorded", "billable chain resource; excluded as expensive (owner decision, 2026-11-14)"),
    "Kaas": ("recorded", "billable chain resource; excluded as expensive (owner decision, 2026-11-14)"),
    "ScheduledJob": ("recorded", "its chain (tests/ga/chains/job.yaml) needs a CloudServer"),
    "Registry": ("recorded", "its chain (tests/ga/chains/registry.yaml) needs a VPC, a Subnet and a SecurityGroup"),
    "VpnTunnel": ("recorded", "its chain (tests/ga/chains/vpn.yaml) needs a PSK secret"),
    "DatabaseBackup": ("recorded", "its chain builds a Dbaas first"),
    "AlertRule": ("recorded", "the collection GET answers 404 on every project (Arubacloud/api#24); a vendor question, see docs/aruba-api-blockers.md"),
    "Hpc": ("recorded", "the collection GET answers 404 on every project (Arubacloud/api#24); a vendor question, see docs/aruba-api-blockers.md"),
}


# LIVE evidence, after the 2026-11-14 census. LIVE_ID: the declared identifier was filled in a CR from Aruba's own
# answer (sources: docs/live-cluster-test.md and docs/coverage.md). A kind without an entry has no such record.
LIVE_ID = {
    "CloudServer": "2026-12-24", "Subnet": "2026-12-24", "SecurityGroup": "2026-12-24",
    "Kaas": "2026-12-25", "VpnTunnel": "2026-12-25", "VpcPeering": "2026-12-25", "VpcPeeringRoute": "2026-12-25",
    "KaasBackup": "2026-10-23", "Kmip": "2026-10-23", "VpnRoute": "2026-10-20",
    "ScheduledJob": "yes, as `Job`, its earlier name", "DatabaseBackup": "2026-10-21",
    "Dbaas": "yes, database chain", "SecurityRule": "yes, network-security chain", "Key": "yes, security chain", "Restore": "yes, storage chain",
}
NOT_ON_ACCOUNT = "no: cannot be created over the API, and none on the account"
LIVE_NO_ID = {
    "AiKey": NOT_ON_ACCOUNT, "LoadBalancer": NOT_ON_ACCOUNT,
    "AlertRule": "no: Aruba answers 404", "Hpc": "no: Aruba answers 404",
    "Registry": "not recorded: it was created, its id was not written down",
}
# A resource of the kind reached Failed on Aruba, and what the declared failure fields held.
LIVE_FAILED = {
    ("Kms", "status.failureReason"): "sent: `Ecommerce` (2026-10-26, read from the API, not through a CR)",
    ("Registry", "status.failureReason"): "resource `Failed`, field empty", ("Registry", "status.error"): "resource `Failed`, field empty",
    ("KaasBackup", "status.failureReason"): "resource `Failed`, field empty", ("KaasBackup", "status.error"): "resource `Failed`, field empty",
}


# CONTROLLER-HALF evidence (#198, part of): the verdict per in-scope declaration from the stub-harness run
# tests/experimental/stub-harness/status_fields.py. It proves "the controller populates a declared field GIVEN A
# RESPONSE THAT CONTAINS IT", never that Aruba sends it.
RESULTS = os.path.join(ROOT, "tests", "experimental", "stub-harness", "evidence-status-fields", "results.json")
CTL_GROUPS = ("FAILURE", "UNREAD")          # the groups the stub run exercises (the 64); PARENT and VENDOR are out of scope


# Kinds whose collection GET answers 404 on every project (docs/aruba-api-blockers.md, Arubacloud/api#24):
# the documented path is declared and exists in the OAS, and the vendor does not serve it.
VENDOR_404 = ("AlertRule", "Hpc")


class Void(Exception):
    pass


def _load_sweep():
    spec = importlib.util.spec_from_file_location("type_drift_sweep", os.path.join(HERE, "type_drift_sweep.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _configmaps(root):
    out = {}
    for f in sorted(glob.glob(os.path.join(root, "configmaps", "*.yaml"))):
        cm = yaml.safe_load(open(f, encoding="utf-8"))
        if cm and (cm.get("metadata") or {}).get("name"):
            out[cm["metadata"]["name"]] = cm.get("data") or {}
    return out


def _billable_kinds(root):
    out = set()
    for f in sorted(glob.glob(os.path.join(root, "tests", "ga", "chains", "*.yaml"))):
        d = yaml.safe_load(open(f, encoding="utf-8")) or {}
        for r in d.get("resources") or []:
            if isinstance(r, dict) and r.get("billable") is True and r.get("kind"):
                out.add(r["kind"])
    return out


def measure(root=ROOT, extra_field=None):
    """Return the model. `extra_field` plants a (kind, field) declaration for the self-test."""
    t = _load_sweep()
    cms = _configmaps(root)
    problems, kinds = [], []
    for f in sorted(glob.glob(os.path.join(root, "restdefinitions", "*", "*.yaml"))):
        d = yaml.safe_load(open(f, encoding="utf-8")) or {}
        if d.get("kind") != "RestDefinition":
            continue
        sp = d["spec"]
        r = sp["resource"]
        verbs = {v["action"]: v for v in r.get("verbsDescription") or []}
        fields = list(r.get("additionalStatusFields") or [])
        if extra_field and extra_field[0] == r["kind"]:
            fields.append(extra_field[1])
        doc = t.doc_for(sp["oasPath"], cms, problems, r["kind"])
        if doc is None:
            raise Void("document for %s did not resolve: %s" % (r["kind"], problems))
        walks = {}
        for act in ("get", "findby"):
            if act in verbs:
                sch = t.response_schema(doc, t.op_of(doc, verbs[act]))
                walks[act] = t.walk(doc, sch) if sch else {}
        for act, w in walks.items():
            if not w:
                raise Void("%s %s response schema walked to ZERO nodes: the resolver saw nothing" % (r["kind"], act))
        fb = verbs.get("findby")
        fb_params = re.findall(r"\{(\w+)\}", fb["path"]) if fb else []
        parent = [p for p in fb_params if p != "projectId"]
        excluded = set(r.get("excludedSpecFields") or [])
        decl = []
        for fld in fields:
            in_get = fld in walks.get("get", {})
            in_fb = any(k == fld or k.endswith("." + fld) for k in walks.get("findby", {}))
            decl.append((fld, in_get, in_fb))
        kinds.append(dict(kind=r["kind"], provider=os.path.basename(os.path.dirname(f)), verbs=sorted(verbs),
                          fields=decl, parent=parent, parent_excluded=sorted(set(parent) & excluded),
                          has_findby=fb is not None))
    # controls
    if not kinds:
        raise Void("zero RestDefinitions read: nothing was counted")
    if sum(len(k["fields"]) for k in kinds) == 0:
        raise Void("zero declared status fields: nothing was counted")
    if not all(k["has_findby"] for k in kinds):
        raise Void("a definition without a findby verb: the census classification cannot be applied")
    return dict(kinds=kinds, billable=_billable_kinds(root))


def load_ctl(rows, path=RESULTS):
    """{(kind, field): result row} from the committed controller-half evidence. VOID, not 'none', when the file is
    missing or unreadable, and VOID when its keys are not exactly the in-scope declarations computed here: a
    declaration added or removed since the run would otherwise show a stale verdict or none."""
    try:
        d = json.load(open(path, encoding="utf-8"))
        ctl = {(r["kind"], r["field"]): r for r in d["rows"]}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Void("the controller-half evidence %s cannot be read (%s)" % (os.path.relpath(path, ROOT), e))
    want = {(k, f) for k, f, g, _ in rows if g in CTL_GROUPS}
    if set(ctl) != want:
        raise Void("the controller-half evidence covers %d declarations and the definitions have %d in scope; differing: %s"
                   % (len(ctl), len(want), sorted(set(ctl) ^ want)[:6]))
    return ctl


def classify(m):
    """Per-declaration rows: (kind, field, group, fact). group in OBSERVED-IDENT / FAILURE / UNREAD / PARENT / UNREACHABLE."""
    rows = []
    for k in m["kinds"]:
        param_less = not k["parent"]
        for fld, in_get, in_fb in k["fields"]:
            if not (in_get and in_fb):
                rows.append((k["kind"], fld, "UNREACHABLE",
                             "in no %s response schema" % ("get or findby" if not in_get and not in_fb else "get" if not in_get else "findby")))
            elif fld in FAILURE_ONLY:
                rows.append((k["kind"], fld, "FAILURE", "resolves in the get and findby response schemas; the vendor sends it only for a FAILED resource"
                             + ("; the collection also answers 404 (Arubacloud/api#24)" if k["kind"] in VENDOR_404 else "")))
            elif k["kind"] in VENDOR_404:
                rows.append((k["kind"], fld, "VENDOR", "resolves in the get and findby response schemas, and the path is declared in the OAS; "
                             "the vendor answers 404 for the collection on every project (Arubacloud/api#24), a vendor question and not a declaration one"))
            elif param_less and k["kind"] in RECORDED_UNREAD:
                rows.append((k["kind"], fld, "UNREAD", "resolves in the get and findby response schemas; %s" % RECORDED_UNREAD[k["kind"]][1]))
            elif param_less:
                rows.append((k["kind"], fld, "OBSERVED", "read from a live resource in the 2026-11-14 census"))
            else:
                rows.append((k["kind"], fld, "PARENT",
                             "resolves in the get and findby response schemas; findby path needs %s, which are spec path parameters (settable once a parent exists), not excluded"
                             % ", ".join("`{%s}`" % p for p in k["parent"])))
    return rows


def live(kind, fld):
    """What live runs showed for one declaration that the census did not read."""
    if fld in FAILURE_ONLY:
        return LIVE_FAILED.get((kind, fld), "no: no failed resource of this kind recorded")
    if kind in LIVE_ID:
        v = LIVE_ID[kind]
        return v if v.startswith("yes") else "yes, " + v
    return LIVE_NO_ID[kind]


def check_live(rows, ids=None, no_ids=None, failed=None):
    """Every unread identifier has exactly one live entry, and no entry names a declaration that is not there."""
    ids, no_ids, failed = (LIVE_ID if ids is None else ids), (LIVE_NO_ID if no_ids is None else no_ids), (LIVE_FAILED if failed is None else failed)
    want = {k for k, f, g, _ in rows if g in ("UNREAD", "PARENT", "VENDOR")}
    if set(ids) & set(no_ids) or set(ids) | set(no_ids) != want:
        raise Void("the live record and the definitions name different kinds: %s" % sorted((set(ids) & set(no_ids)) | ((set(ids) | set(no_ids)) ^ want)))
    extra = set(failed) - {(k, f) for k, f, g, _ in rows if g == "FAILURE"}
    if extra:
        raise Void("LIVE_FAILED names declarations that do not exist: %s" % sorted(extra))


def check_consistency(m):
    by = {k["kind"]: k for k in m["kinds"]}
    for kind, (basis, _why) in RECORDED_UNREAD.items():
        if kind not in by:
            raise Void("RECORDED_UNREAD names %s, which is not a kind here" % kind)
        if by[kind]["parent"]:
            raise Void("%s is recorded as an unread parameterless kind but its findby needs %s" % (kind, by[kind]["parent"]))
        if basis == "declared" and "create" in by[kind]["verbs"]:
            raise Void("%s is recorded as having no create verb but declares one" % kind)
    for kind in ("CloudServer", "Dbaas", "Kaas"):
        if kind not in m["billable"]:
            raise Void("%s is recorded as a billable chain resource but no chain flags it" % kind)
    for k in m["kinds"]:
        if k["parent_excluded"]:
            raise Void("%s: parent path parameter(s) %s are in excludedSpecFields, so the CR could not supply them" % (k["kind"], k["parent_excluded"]))
    return True


def controls(m):
    """Positive: a known-good declaration resolves. Negative: an invented one does NOT."""
    ok = [r for r in classify(m) if r[0] == "Vpc" and r[1] == "metadata.id"]
    if not ok or ok[0][2] == "UNREACHABLE":
        raise Void("positive control failed: Vpc metadata.id did not resolve")
    bad = classify(measure(extra_field=("Vpc", "thisKeyDoesNotExistAnywhere")))
    if not any(r[0] == "Vpc" and r[1] == "thisKeyDoesNotExistAnywhere" and r[2] == "UNREACHABLE" for r in bad):
        raise Void("negative control failed: an invented field was not reported unreachable")


def counts(m, rows):
    ks = m["kinds"]
    c = dict(kinds=len(ks), decls=len(rows), kinds_with_fields=sum(1 for k in ks if k["fields"]),
             names=len({r[1] for r in rows}),
             pl_kinds=sum(1 for k in ks if not k["parent"]), pl_with_fields=sum(1 for k in ks if not k["parent"] and k["fields"]),
             ps_kinds=sum(1 for k in ks if k["parent"]), ps_with_fields=sum(1 for k in ks if k["parent"] and k["fields"]),
             ps_decls=sum(len(k["fields"]) for k in ks if k["parent"]))
    for g in ("OBSERVED", "FAILURE", "UNREAD", "VENDOR", "PARENT", "UNREACHABLE"):
        c[g] = sum(1 for r in rows if r[2] == g)
    c["unread_kinds"] = len(RECORDED_UNREAD)
    c["read_kinds"] = c["pl_kinds"] - c["unread_kinds"]
    c["failure_kinds"] = len({r[0] for r in rows if r[2] == "FAILURE"})
    c["parent_kinds"] = len({r[0] for r in rows if r[2] == "PARENT"})
    return c


def markdown(m, rows, ctl):
    out = [BEGIN, "",
           "| Kind | Field path | Group | Declaration fact | Controller half (stub; NOT Aruba) | Read from Aruba |", "|---|---|---|---|---|---|"]
    label = {"FAILURE": "reachable; failure-only", "UNREAD": "reachable; needs a live resource", "VENDOR": "declared and unserved: vendor 404",
             "PARENT": "reachable; needs a live parent and child", "UNREACHABLE": "UNREACHABLE BY DECLARATION"}
    for kind, fld, g, fact in rows:
        if g == "OBSERVED":
            continue
        if g in CTL_GROUPS:
            r = ctl[(kind, fld)]
            half = "%s (`%s` vs `%s`)" % (r["verdict"], r["positive_arm"], r["negative_arm"])
        else:
            half = "not exercised (%s)" % ("parent-scoped" if g == "PARENT" else "vendor 404" if g == "VENDOR" else "unreachable")
        out.append("| `%s` | `%s` | %s | %s | %s | %s |" % (kind, fld, label[g], fact, half, live(kind, fld)))
    out += ["", END]
    return "\n".join(out) + "\n"


def summary(m, rows, ctl=None):
    c = counts(m, rows)
    lines = [
        "kinds examined: %(kinds)d; declarations examined: %(decls)d on %(kinds_with_fields)d kinds; distinct names: %(names)d" % c,
        "parameterless findby: %(pl_kinds)d kinds (%(pl_with_fields)d declare fields); parent-scoped findby: %(ps_kinds)d kinds (%(ps_with_fields)d declare fields, %(ps_decls)d declarations)" % c,
        "skipped: 0 kinds, 0 declarations (every definition and every declaration is classified)",
        "recorded census: %(read_kinds)d of %(pl_kinds)d parameterless kinds read; %(unread_kinds)d unread" % c,
        "declarations by group: observed-identifier %(OBSERVED)d, failure-only %(FAILURE)d (on %(failure_kinds)d kinds), "
        "unread-kind identifier %(UNREAD)d, vendor-404 identifier %(VENDOR)d, parent-scoped identifier %(PARENT)d, UNREACHABLE BY DECLARATION %(UNREACHABLE)d" % c,
        "controls: positive (Vpc metadata.id resolves) and negative (an invented field is reported unreachable) both held",
    ]
    if ctl is not None:
        tally = {}
        for r in ctl.values():
            tally[r["verdict"]] = tally.get(r["verdict"], 0) + 1
        lines.append("controller half (stub, %d of the 76 unobserved declarations): %s -- proves the controller lifts a field from a response "
                     "that contains it; does NOT prove Aruba sends it"
                     % (len(ctl), ", ".join("%s %d" % kv for kv in sorted(tally.items()))))
    ids = sorted({r[0] for r in rows if r[2] in ("UNREAD", "PARENT", "VENDOR")})
    lines.append("read from Aruba since the census: %d of the %d identifiers it had not read; failure fields: %d of %d seen with a value"
                 % (sum(1 for k in ids if k in LIVE_ID), len(ids), sum(1 for v in LIVE_FAILED.values() if v.startswith("sent")), c["FAILURE"]))
    return c, "\n".join(lines)


def run(check_doc=None, md=False, results=RESULTS):
    m = measure()
    check_consistency(m)
    controls(m)
    rows = classify(m)
    check_live(rows)
    ctl = load_ctl(rows, results)
    c, text = summary(m, rows, ctl)
    if md:
        sys.stdout.write(markdown(m, rows, ctl))
        return 0
    print(text)
    rc = 0
    for r in rows:
        if r[2] == "UNREACHABLE":
            print("FINDING: %s %s is %s" % (r[0], r[1], r[3]))
            rc = 1
    if check_doc:
        body = open(check_doc, encoding="utf-8").read()
        if BEGIN not in body or END not in body:
            raise Void("%s has no generated table markers" % check_doc)
        have = body[body.index(BEGIN):body.index(END) + len(END)] + "\n"
        if have != markdown(m, rows, ctl):
            print("FINDING: the table in %s differs from the computed one; regenerate with --markdown" % check_doc)
            rc = 1
        else:
            print("doc table matches the computed one (%d rows)" % (c["decls"] - c["OBSERVED"]))
    return rc


def self_test():
    # 1. baseline: no unreachable, controls hold, counts coherent.
    m = measure()
    check_consistency(m)
    controls(m)
    rows = classify(m)
    c = counts(m, rows)
    assert c["UNREACHABLE"] == 0, "baseline has an unreachable declaration"
    assert sum(c[g] for g in ("OBSERVED", "FAILURE", "UNREAD", "VENDOR", "PARENT")) == c["decls"]
    check_live(rows)
    for label, kw in (("a missing kind", dict(ids={k: v for k, v in LIVE_ID.items() if k != "Kaas"})),
                      ("a kind on both lists", dict(no_ids=dict(LIVE_NO_ID, Kaas="no"))),
                      ("an undeclared failure field", dict(failed={("Vpc", "planted"): "sent"}))):
        try:
            check_live(rows, **kw)
        except Void:
            continue
        raise AssertionError("the live record check accepted %s" % label)
    # 2. a planted undeclared field is caught by a real resolver pass.
    bad = classify(measure(extra_field=("Subnet", "plantedField")))
    assert any(r[2] == "UNREACHABLE" and r[1] == "plantedField" for r in bad), "planted field not caught"
    # 3. an empty tree is VOID, not clean.
    tmp = tempfile.mkdtemp()
    try:
        os.makedirs(os.path.join(tmp, "restdefinitions", "x"))
        try:
            measure(tmp)
        except Void:
            pass
        else:
            raise AssertionError("an empty tree did not VOID")
        # 4. the controller-half loader: exact key set, else VOID (a stale or partial result file is not a pass).
        inscope = [(k, f) for k, f, g, _ in rows if g in CTL_GROUPS]
        mk = lambda keys: {"rows": [{"kind": k, "field": f, "verdict": "POPULATED", "positive_arm": "p", "negative_arm": "n"} for k, f in keys]}
        res = os.path.join(tmp, "results.json")
        for label, keys, want in (("complete", inscope, True), ("one row short", inscope[1:], False), ("one row extra", inscope + [("Vpc", "planted")], False)):
            json.dump(mk(keys), open(res, "w"))
            try:
                load_ctl(rows, res)
                got = True
            except Void:
                got = False
            assert got == want, "controller-half loader: %s results gave %s" % (label, got)
        os.remove(res)
        try:
            load_ctl(rows, res)
        except Void:
            pass
        else:
            raise AssertionError("a missing results file did not VOID")
        assert len(inscope) == 64, "in-scope declarations are %d, not 64" % len(inscope)
        # 5. the doc check passes on the generated table and fails on an edited one.
        import io, contextlib
        json.dump(mk(inscope), open(res, "w"))
        ctl = load_ctl(rows, res)
        doc = os.path.join(tmp, "doc.md")
        md = markdown(m, rows, ctl)
        assert md.count("not exercised (") == 12 and md.count("POPULATED (") == 64, "controller-half column miscounted"
        open(doc, "w").write("# t\n\n" + md)
        with contextlib.redirect_stdout(io.StringIO()):
            assert run(doc, results=res) == 0, "doc check failed on the generated table"
            open(doc, "w").write("# t\n\n" + md.replace("failure-only", "failure-onlyX", 1))
            assert run(doc, results=res) == 1, "doc check did not catch an edited table"
            open(doc, "w").write("# t\n\n" + md.replace("POPULATED (", "EMPTY (", 1))
            assert run(doc, results=res) == 1, "doc check did not catch an edited controller-half cell"
    finally:
        shutil.rmtree(tmp)
    print("self-test OK: baseline %d declarations / %d unreachable, planted field caught, empty tree VOID, "
          "controller-half results must cover exactly the 64 in-scope declarations (short/extra/missing VOID), edited cell caught" % (c["decls"], c["UNREACHABLE"]))
    return 0


def _refuse_under_optimize():
    """The self-test uses assert; -O would strip it and report success having checked nothing."""
    if sys.flags.optimize or not __debug__:
        sys.exit("status_field_reachability.py: refusing to run under python -O / PYTHONOPTIMIZE")


def main(argv):
    _refuse_under_optimize()
    ap = argparse.ArgumentParser()
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--check-doc")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.self_test:
            return self_test()
        return run(a.check_doc, a.markdown)
    except Void as e:
        print("VOID: %s" % e, file=sys.stderr)
        return 2
    except AssertionError as e:
        print("SELF-TEST FAILED: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
