#!/usr/bin/env python3
"""Enforce that no responseTransform can touch a field the status-field census counted.

    python3 -I scripts/check_transform_census_disjoint.py
    python3 -I scripts/check_transform_census_disjoint.py --self-test

      exit 0  every kind: transform reach and census fields are disjoint
      exit 1  INTERSECTION -- a transform could rewrite a field the census claims is populated
      exit 2  VOID -- the instrument could not see what it compares (no definitions, a parse
              failure, zero transform-bearing kinds, zero census fields). NOT a pass.

WHY. scripts/status_field_census.py reads the DECLARED `additionalStatusFields` (it walks
every definition for that key and nothing else) and probes a live item for them. But a
`responseTransform` rewrites the response body BEFORE anything maps it into status, so a
transform could rename or relocate a field the census counted and the census would never
know -- the same class as a findby fieldMapping relocating the identifier before the match.
Measured at 297b01e the two transforms (Kaas, ScheduledJob) write only under `properties.`
and all 88 census fields are `metadata.*`, `status.*` or bare `id`/`keyId`, so they are
disjoint. That was INCIDENTAL. This makes it an invariant.

WHICH WAY THE IMPRECISION CUTS -- READ THIS BEFORE TRUSTING A CLEAN RESULT. There is no jq
parser here, on purpose. For each transform program we take EVERY `.identifier` token, every
`."quoted"`/`["quoted"]` key and every quoted string literal (setpath(["status",..]) form),
at ANY depth, and treat all of them as "potentially written". A census field collides if ANY
dotted segment of it is in that set (so a bare `id` collides with a `.id` read three levels
down). A program using a construct whose reach cannot be bounded by tokens (`..`, walk,
to_entries/with_entries/from_entries, map_values, setpath/delpaths/paths, `.[]`, $ENV) or
a non-inline transform whose program we cannot read is treated as touching EVERYTHING.
That OVER-approximates, which is the SAFE direction: this can raise a FALSE ALARM (a transform
that merely READS `.id` trips it) but cannot issue a FALSE CLEAR. A false alarm is resolved by
a human reading the program; a false clear is the defect this exists to prevent.

WHAT THE CENSUS CONSUMES (read from its code, not assumed): `additionalStatusFields` found
anywhere in the definition, plus the findby path (a URL, not a field). It does NOT read
`identifiers` or `configurationFields`. Those are not compared here; identifier resolution
is the job of verify_identifiers_resolve_on_both_sides in scripts/validate.py.
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Constructs whose write set cannot be bounded by listing tokens.
_UNBOUNDED = [
    (re.compile(r"\.\."), "recursive descent `..`"),
    (re.compile(r"\b(walk|to_entries|with_entries|from_entries|map_values|setpath|delpaths|"
                r"paths|leaf_paths|getpath|splits|env)\b"), "whole-document construct"),
    (re.compile(r"\$ENV|\$__prog"), "environment access"),
    (re.compile(r"(?:^|[\s|(,;:=])\.\[\s*\]"), "unkeyed iteration `.[]` (a slice or index like `.[:-6]` writes no key)"),
]
_DOT_IDENT = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)")
_QUOTED = re.compile(r"\"((?:[^\"\\]|\\.)*)\"")
EVERYTHING = "<unbounded>"


def _refuse_under_optimize():
    """Controls here are explicit raises, but a stripped `assert` elsewhere in a future edit
    would still be silent; refuse -O outright so the run cannot report success having
    skipped checks (#205). Exits 1 (2 means VOID in this script)."""
    if sys.flags.optimize or not __debug__:
        sys.exit("check_transform_census_disjoint.py: refusing to run under python -O / "
                 "PYTHONOPTIMIZE")


class Void(Exception):
    """The instrument could not see what it is comparing."""


def reach(program):
    """Over-approximate the keys a jq program may write. Returns a set of tokens, or
    {EVERYTHING}. Strings are never parsed: a token anywhere counts."""
    if not isinstance(program, str) or not program.strip():
        return {EVERYTHING}
    for rx, _why in _UNBOUNDED:
        if rx.search(program):
            return {EVERYTHING}
    toks = set(_DOT_IDENT.findall(program))
    toks.update(m for m in _QUOTED.findall(program) if m)
    return toks


def transforms(doc):
    """Every responseTransform anywhere in the document -> list of (where, program-or-None)."""
    found = []

    def walk(n, where):
        if isinstance(n, dict):
            for k, v in n.items():
                if k == "responseTransform":
                    prog = v.get("inline") if isinstance(v, dict) else None
                    found.append((where, prog if isinstance(prog, str) else None))
                else:
                    walk(v, where + [str(k)])
        elif isinstance(n, list):
            for i, v in enumerate(n):
                label = str(v.get("action")) if isinstance(v, dict) and "action" in v else str(i)
                walk(v, where + [label])

    walk(doc, [])
    return found


def census_fields(doc):
    """What status_field_census.py reads: additionalStatusFields at any depth."""
    out = set()

    def walk(n):
        if isinstance(n, dict):
            if isinstance(n.get("additionalStatusFields"), list):
                out.update(str(x) for x in n["additionalStatusFields"])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(doc)
    return out


def collide(fields, touched):
    """Census fields a transform's reach may touch (any dotted segment in the reach set)."""
    if EVERYTHING in touched:
        return sorted(fields)
    return sorted(f for f in fields if any(seg in touched for seg in f.split(".")))


def load(files=None):
    import yaml
    files = sorted(glob.glob(os.path.join(ROOT, "restdefinitions", "*", "*.yaml"))) \
        if files is None else files
    if not files:
        raise Void("no RestDefinition files found")
    defs = []
    for f in files:
        text = open(f).read()
        try:
            d = yaml.safe_load(text)
        except Exception as e:
            raise Void("%s does not parse (%s)" % (f, e))
        kind = ((d or {}).get("spec") or {}).get("resource", {}).get("kind") if isinstance(d, dict) else None
        if not kind:
            raise Void("%s has no spec.resource.kind" % f)
        # Cross-check the parse against the raw text: a `responseTransform:` KEY line that the
        # walk did not find means the extractor is blind, and a blind extractor reports clean.
        raw = len(re.findall(r"^\s*responseTransform:", text, re.M))
        got = len(transforms(d))
        if raw != got:
            raise Void("%s: %d responseTransform key line(s) in the text but %d extracted"
                       % (f, raw, got))
        defs.append((kind, d))
    return defs


def analyse(defs):
    """Pure comparison. Returns (rows, conflicts). Raises Void on a vacuous input."""
    rows, conflicts = [], []
    n_tr = n_fields = 0
    for kind, doc in defs:
        fields = census_fields(doc)
        trs = transforms(doc)
        touched = set()
        for _where, prog in trs:
            touched |= reach(prog)
        hit = collide(fields, touched) if trs else []
        n_tr += bool(trs)
        n_fields += len(fields)
        rows.append((kind, sorted(fields), [w for w, _ in trs], touched, hit))
        for f in hit:
            conflicts.append((kind, f))
    if n_tr == 0:
        raise Void("zero transform-bearing kinds found (expected the Kaas and ScheduledJob "
                   "transforms). A comparison against an empty set passes by construction; if "
                   "the transforms were removed on purpose, retire this guard in the same change")
    if n_fields == 0:
        raise Void("zero census fields found across %d definitions" % len(defs))
    return rows, conflicts


def report(rows, conflicts):
    print("  %-22s %-5s %-34s %s" % ("kind", "tr?", "census fields", "transform reach"))
    for kind, fields, wh, touched, hit in rows:
        reach_s = ("EVERYTHING" if EVERYTHING in touched else ", ".join(sorted(touched))) if wh else "-"
        print("  %-22s %-5s %-34s %s%s" % (kind, "yes" if wh else "no", ",".join(fields) or "-",
                                         reach_s, ("   <-- COLLIDES: " + ", ".join(hit)) if hit else ""))
    bare = sorted({f for _, fs, *_ in rows for f in fs if "." not in f})
    n_tr = sum(1 for r in rows if r[2])
    nf = sum(len(r[1]) for r in rows)
    print("\n  kinds: %d   transform-bearing: %d   census fields compared: %d   bare top-level "
          "names among them: %s" % (len(rows), n_tr, nf, ", ".join(bare) or "none"))
    print("  approximation: transform reach is OVER-approximated (every token, any depth); a "
          "false alarm is possible, a false clear is not")


# ---------------------------------------------------------------- self-test

def _fail(msg):
    raise RuntimeError("SELF-TEST FAILED: " + msg)


def _plant(defs, kind, program):
    """Copy of defs where `kind` gains a get-verb responseTransform carrying `program`."""
    import copy
    out = []
    for k, d in defs:
        if k == kind:
            d = copy.deepcopy(d)
            verbs = d["spec"]["resource"]["verbsDescription"]
            get = next(v for v in verbs if str(v.get("action")).lower() == "get")
            get["responseTransform"] = {"inline": program}
        out.append((k, d))
    return out


def _kind_with(defs, field):
    """A kind that GENUINELY declares `field`, chosen from the data and with no transform of
    its own, so a planted transform is the only thing that can make it collide."""
    for k, d in defs:
        if field in census_fields(d) and not transforms(d):
            return k
    _fail("no transform-free kind declares census field %r -- cannot pick a real subject" % field)


def self_test():
    defs = load()
    rows, conflicts = analyse(defs)
    if conflicts:
        _fail("baseline is not clean: %r" % conflicts)
    n_tr = sum(1 for r in rows if r[2])
    if n_tr != 2:
        _fail("expected exactly the 2 known transform-bearing kinds, found %d" % n_tr)

    # Extractor on the REAL programs: it must see the keys we know they write.
    real = {k: reach(p) for k, d in defs for _w, p in transforms(d)}
    kaas = real.get("Kaas")
    if not kaas or not {"properties", "nodePools", "instance", "dataCenter"} <= kaas:
        _fail("extractor missed known Kaas keys: %r" % kaas)
    if EVERYTHING in kaas:
        _fail("Kaas transform wrongly classed unbounded")

    # POSITIVE controls, each subject chosen from the data to genuinely carry the field.
    for field, prog in (("status.failureReason", '.status.failureReason = "x"'),
                        ("metadata.id", '.metadata |= del(.id)'),
                        ("id", '.id = .uuid'),
                        ("keyId", '. + {"keyId": null}')):
        kind = _kind_with(defs, field)
        _r, c = analyse(_plant(defs, kind, prog))
        if (kind, field) not in c:
            _fail("planted %r on %s (which declares %s) did not trip the guard: %r"
                  % (prog, kind, field, c))
        # and it trips ONLY the planted kind (the guard is not tripping on the baseline)
        if any(k != kind for k, _f in c):
            _fail("planted %s but other kinds collided: %r" % (kind, c))

    # Bare-name arm: a prefix-only comparison would skip `id`; prove ours does not, with a
    # transform that mentions NO dotted prefix at all.
    kind = _kind_with(defs, "id")
    _r, c = analyse(_plant(defs, kind, '.id'))
    if (kind, "id") not in c:
        _fail("bare `id` census field not caught by a bare `.id` transform on %s" % kind)

    # Unbounded constructs trip every field of the planted kind.
    kind = _kind_with(defs, "metadata.id")
    _r, c = analyse(_plant(defs, kind, "walk(.)"))
    if (kind, "metadata.id") not in c:
        _fail("walk(.) did not trip the guard")
    _r, c = analyse(_plant(defs, kind, None))   # unreadable program
    if (kind, "metadata.id") not in c:
        _fail("an unreadable transform program was not treated as touching everything")

    # INVERSE: a transform confined to properties. must NOT trip it, on the same subjects.
    for field in ("status.failureReason", "metadata.id", "id", "keyId"):
        kind = _kind_with(defs, field)
        _r, c = analyse(_plant(defs, kind, '.properties.foo |= (.bar // 1)'))
        if c:
            _fail("a properties-only transform on %s tripped the guard: %r" % (kind, c))

    # VOID arms: each must raise Void, never pass.
    for label, thunk in (
            ("no files", lambda: load(files=[])),
            ("zero transforms", lambda: analyse([(k, _strip(d)) for k, d in defs])),
            ("zero census fields", lambda: analyse(
                [(k, _strip_fields(d)) for k, d in defs]))):
        try:
            thunk()
        except Void:
            continue
        _fail("VOID arm %r returned instead of raising Void" % label)
    # parse-blindness arm: a `responseTransform:` key line the walker cannot find
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "x.yaml")
        with open(p, "w") as fh:
            fh.write("spec:\n  resource:\n    kind: X\n    note: |\n"
                     "      responseTransform:\n        inline: '.a'\n")
        try:
            load(files=[p])
        except Void:
            pass
        else:
            _fail("text/parse mismatch did not raise Void")
    print("self-test OK: baseline clean, 4 positive + bare-name + unbounded + unreadable arms "
          "trip, properties-only inverse x4 does not, 5 VOID arms void")


def _strip(d):
    import copy
    d = copy.deepcopy(d)
    for v in d["spec"]["resource"]["verbsDescription"]:
        v.pop("responseTransform", None)
    return d


def _strip_fields(d):
    import copy
    d = copy.deepcopy(d)
    d["spec"]["resource"].pop("additionalStatusFields", None)
    return d


def main(argv):
    _refuse_under_optimize()
    try:
        if "--self-test" in argv:
            self_test()
            return 0
        rows, conflicts = analyse(load())
    except Void as e:
        print("VOID: %s\n  This is not a pass." % e, file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    report(rows, conflicts)
    if conflicts:
        print("\nFAIL: a responseTransform may rewrite a field the status-field census counts:",
              file=sys.stderr)
        for k, f in conflicts:
            print("  %s: %s" % (k, f), file=sys.stderr)
        print("  The census measured the declaration, not the transformed body. Read the "
              "transform; if it truly does not write the field, narrow the program or the "
              "declaration so the guard can clear.", file=sys.stderr)
        return 1
    print("\nOK: no transform can touch a census-read field.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
