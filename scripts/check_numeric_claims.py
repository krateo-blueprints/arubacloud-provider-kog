#!/usr/bin/env python3
"""Find numeric claims about this repo stated in prose and verify each against a computed value.

    python3 -I scripts/check_numeric_claims.py              # check; one line per non-trivial claim
    python3 -I scripts/check_numeric_claims.py --inventory  # print EVERY claim found, with its verdict
    python3 -I scripts/check_numeric_claims.py --self-test

      exit 0  every claim we could compute matches; unverifiable ones are listed, not counted
      exit 1  MISMATCH -- a prose count disagrees with the value computed from the repo
      exit 2  VOID -- the instrument could not see what it compares (no docs, no claims, no
              matched claim for a core quantity, a computed quantity of zero). NOT a pass.

WHY. A count written by hand in a doc or a comment is right when written and drifts silently:
the reader cannot tell a current number from a stale one, and a stale number is worse than no
number because it carries false authority. docs/coverage.md is GENERATED -- its prose lives in
scripts/gen_samples_and_coverage.py -- so a hand edit to the .md is reverted on the next
render. A mismatch reported in coverage.md is therefore fixed in the generator.

WHAT IS COMPUTED (every value is derived from the files, none is typed here):
  kinds           restdefinitions/*/*.yaml                         spec.resource.kind
  providers       restdefinitions/*/                               one directory each
  documents       openapi/*.json                                   vendored OAS documents
  consumed        scripts/providers.py CONFIGMAP_PROVIDERS         documents a ConfigMap is built from
  GA/beta/...     gen_samples_and_coverage.TIERS + TIER_DEFAULT    per-kind tier, default for the rest
  chains          tests/ga/chains/*.yaml
  billable kinds  distinct `kind:` of resources flagged `billable: true` in those chains
  per-chain       `billable: true` resources in each chain (the cost column of docs/coverage.md)
  chain resources every resource entry across the chains; uncovered = kinds in no chain
  status fields   additionalStatusFields entries, and kinds declaring any

THREE VERDICTS, NEVER CONFLATED
  MATCH           the claim names a quantity we compute, and the number is equal
  MISMATCH        the claim names a quantity we compute, is stated as a present-tense total, and
                  the number differs. Fails the run.
  UNVERIFIABLE    listed with the reason, and counted separately. Reasons:
        dated        the line or its neighbours carry a date, a version, a sha or `as of` /
                     `of writing`: the author said it is a snapshot, so it is not a claim about
                     the present. It is NOT verified; it is merely not held to the present.
        historical   the whole file is a dated log (HISTORICAL_FILES, with the reason there).
        subset       the numerator of `N of M kinds`: the denominator IS verified, the numerator
                     is a count of some property for which no computation is registered here.
        ambiguous    a bare `N resources` that is not the fleet total and is not stated as one;
                     it may be a subset ("4 resources created") or a stale total, and the
                     extractor cannot tell which. Never promoted to MATCH.
An unverifiable claim is never counted as verified. The summary prints the three totals apart.

WHICH WAY THE IMPRECISION CUTS. The extractor recognises number-then-noun phrases for the
quantities above (digits and number words up to ninety-nine). A claim phrased any other way --
"thirty-six manageable things", a count inside a table cell without a noun, a derived figure like
"+11 resources" -- is not seen. That is a FALSE CLEAR path, so the inventory (--inventory) is the
record of what was seen, and VOID guards the case where a regex rots into seeing nothing.
Untouched by design: counts that are about the vendor (Aruba's 40 flavors), about measurements
taken once (219 findby params), or about other repos.
"""
import bisect
import glob
import importlib.util
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Files whose whole content is a dated log: counts in them describe the day they were written.
# Listed with the reason so an addition is a reviewed decision, not a silent escape.
HISTORICAL_FILES = {
    "docs/log.md": "append-only dated log",
    "docs/live-cluster-test.md": "chronological live-test narrative; every count is the fleet size on the day of that run",
    "docs/oasgen-provider-evolution.md": "chronological pin-by-pin narrative; counts are as measured at the pin in the section",
}

# Quoted stale values that are the SUBJECT of the sentence, not a claim about the present.
# (path, substring of the claim's own line, reason). A waiver is reported as UNVERIFIABLE.
WAIVERS = [
    ("scripts/validate.py", "README.md            GA 1", "docstring quotes the three disagreeing tables it was written to prevent"),
    ("scripts/validate.py", "docs/index.md        GA 15", "same quoted table"),
    ("scripts/validate.py", "docs/coverage.md     GA 28", "same quoted table"),
    ("scripts/validate.py", "understated the work by 27 GA", "same incident, quoted"),
    ("scripts/validate.py", "Both also claimed \"34", "same incident, quoted"),
    ("scripts/validate.py", "resources across 10 providers\" while", "same incident, quoted"),
]

DOC_GLOBS = ("README.md", "CLAUDE.md", "docs/*.md", "docs/providers/*.md",
             "scripts/*.py", "scripts/*.sh", "tests/ga/chains/*.yaml")
SELF = "scripts/check_numeric_claims.py"


def _refuse_under_optimize():
    """Controls here are explicit raises, but a stripped `assert` elsewhere in a future edit
    would still be silent; refuse -O outright so the run cannot report success having
    skipped checks (#205). Exits 1 (2 means VOID in this script)."""
    if sys.flags.optimize or not __debug__:
        sys.exit("check_numeric_claims.py: refusing to run under python -O / PYTHONOPTIMIZE")


class Void(Exception):
    """The instrument could not see what it is comparing."""


# ------------------------------------------------------------------ computed quantities

def computed(root):
    import yaml
    defs = sorted(glob.glob(os.path.join(root, "restdefinitions", "*", "*.yaml")))
    if not defs:
        raise Void("no RestDefinitions under %s/restdefinitions" % root)
    kinds, sfields, sfield_kinds, providers = {}, 0, 0, set()
    for f in defs:
        d = yaml.safe_load(open(f))
        kind = ((d or {}).get("spec") or {}).get("resource", {}).get("kind") if isinstance(d, dict) else None
        if not kind:
            raise Void("%s has no spec.resource.kind" % f)
        prov = os.path.basename(os.path.dirname(f))
        providers.add(prov)
        kinds[(prov, kind)] = d
        n = _count_status_fields(d)
        sfields += n
        sfield_kinds += bool(n)
    docs = sorted(glob.glob(os.path.join(root, "openapi", "*.json")))
    if not docs:
        raise Void("no OpenAPI documents under %s/openapi" % root)

    # TIERS comes from the generator's own table: importing it would run nothing (guarded by
    # __main__), and reading it is how coverage.md itself decides.
    gen = _load_module(os.path.join(root, "scripts", "gen_samples_and_coverage.py"), "_gen_nc")
    tiers = {}
    for key in kinds:
        t = gen.tier_for(*key)[0]
        tiers[t] = tiers.get(t, 0) + 1

    prov_mod = _load_module(os.path.join(root, "scripts", "providers.py"), "_prov_nc")
    consumed = len(set(prov_mod.CONFIGMAP_PROVIDERS.values()))

    chains = sorted(glob.glob(os.path.join(root, "tests", "ga", "chains", "*.yaml")))
    billable, per_chain, chain_kinds, chain_resources = set(), {}, set(), 0
    for f in chains:
        d = yaml.safe_load(open(f)) or {}
        n = 0
        for r in d.get("resources", []) or []:
            if isinstance(r, dict):
                chain_resources += 1
                chain_kinds.add(r.get("kind"))
            if isinstance(r, dict) and r.get("billable") is True:
                billable.add(r.get("kind"))
                n += 1
        per_chain[os.path.basename(f)[:-len(".yaml")]] = n
    q = {
        "kinds": len(kinds), "providers": len(providers), "documents": len(docs),
        "consumed": consumed, "chains": len(chains), "billable": len(billable),
        "status_fields": sfields, "status_field_kinds": sfield_kinds,
        "chain_billable": per_chain, "chain_resources": chain_resources,
        "uncovered": len({k for _p, k in kinds} - chain_kinds),
        "ga": tiers.get("ga", 0), "beta": tiers.get("beta", 0),
        "experimental": tiers.get("experimental", 0), "blocked": tiers.get("blocked", 0),
    }
    for name in ("kinds", "providers", "documents", "chains", "billable", "status_fields"):
        if q[name] <= 0:
            raise Void("computed %s = %d: the instrument read nothing" % (name, q[name]))
    if sum(tiers.values()) != q["kinds"]:
        raise Void("tier counts %r do not sum to %d kinds" % (tiers, q["kinds"]))
    return q


def _count_status_fields(doc):
    n = 0
    def walk(x):
        nonlocal n
        if isinstance(x, dict):
            if isinstance(x.get("additionalStatusFields"), list):
                n += len(x["additionalStatusFields"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(doc)
    return n


def _load_module(path, name):
    if not os.path.exists(path):
        raise Void("%s missing" % path)
    sys.path.insert(0, os.path.dirname(path))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.pop(0)


# ------------------------------------------------------------------ extraction

_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
# "one" is deliberately absent: "one of", "every one", "no one" are not counts.
_NUMW = "|".join(sorted([w for w in _WORDS if w not in ("zero", "one")] +
                        [t + "(?:-(?:one|two|three|four|five|six|seven|eight|nine))?" for t in _TENS],
                        key=len, reverse=True))
NUM = r"(?:\d+|(?:%s))" % _NUMW


def to_int(tok):
    tok = tok.lower()
    if tok.isdigit():
        return int(tok)
    if "-" in tok:
        a, b = tok.split("-")
        return _TENS[a] + _WORDS[b]
    return _TENS.get(tok, _WORDS.get(tok))


KIND_NOUN = r"(?:kinds?|RestDefinitions?|definitions?|resources?)"
W = r"(?:[\w`/-]+\s+)"   # one intervening word

# (quantity, strong?, regex with group 1 = the number). Strong rules state a present-tense
# fleet total; weak ones are checked only for equality and are otherwise ambiguous.
# Strong kinds rules additionally require the number to be >= MIN_TOTAL: "the two RestDefinitions"
# or "0 kinds" is a small count of something, never a fleet total. This is a stated blind spot:
# a stale total below 10 would not be flagged (it cannot be, at 36).
MIN_TOTAL = 10
RULES = [
    ("kinds", True, re.compile(r"(?i)\b(?:all|our|every|these|those|the)\s+(%s)\s+(?:RestDefinitions|kinds|definitions|manageable\s+resources)\b" % NUM)),
    ("kinds", True, re.compile(r"(?i)\b(%s)\s+manageable\s+resources\b" % NUM)),
    ("kinds", True, re.compile(r"(?i)\ball\s+(%s)\s+resources\b(?!\s+across\s+the)" % NUM)),
    ("kinds", True, re.compile(r"(?i)\b(%s)\s+resources?\s+across\s+\d+\s+providers\b" % NUM)),
    ("kinds", False, re.compile(r"(?i)\b(%s)\s+(?:%s)?%s\b" % (NUM, W, KIND_NOUN))),
    ("providers", True, re.compile(r"(?i)\bacross\s+(%s)\s+providers\b" % NUM)),
    ("providers", True, re.compile(r"(?i)\b(%s)\s+providers,\s+\d+\s+resources\b" % NUM)),
    ("providers", False, re.compile(r"(?i)\b(%s)\s+providers\b" % NUM)),
    ("documents", True, re.compile(r"(?i)\ball\s+(%s)\s+(?:vendored\s+|OpenAPI\s+|OAS\s+)?(?:documents|specs)\b" % NUM)),
    ("documents", True, re.compile(r"(?i)\b(%s)\s+(?:vendored|OpenAPI)\s+(?:documents|specs)\b" % NUM)),
    ("documents", False, re.compile(r"(?i)\b(%s)\s+(?:vendored\s+|OpenAPI\s+|OAS\s+)?(?:documents|specs)\b" % NUM)),
    ("chains", True, re.compile(r"(?i)\b(%s)\s+chain\s+files\b" % NUM)),
    ("chain_resources", True, re.compile(r"(?i)\b(%s)\s+resources\s+across\s+the\s+\d+\s+chain\s+files\b" % NUM)),
    ("uncovered", True, re.compile(r"(?i)\b(%s)\s+kinds\s+no\s+chain\s+covers\b" % NUM)),
    ("chains", False, re.compile(r"(?i)\b(%s)\s+chains\b" % NUM)),
    ("billable", True, re.compile(r"(?i)\b(%s)\s+billable\s+kinds\b" % NUM)),
    ("billable", False, re.compile(r"(?i)\b(%s)\s+billable\b" % NUM)),
    ("ga", True, re.compile(r"\b(%s)\s+GA\b(?![-\w])" % NUM)),
    ("beta", True, re.compile(r"\b(%s)\s+beta\b(?![-\w])" % NUM)),
    ("experimental", True, re.compile(r"\b(%s)\s+experimental\b(?![-\w])" % NUM)),
    ("blocked", True, re.compile(r"\b(%s)\s+blocked\b(?![-\w])" % NUM)),
]
# `N of M <noun>` and `N/M <noun>`: M is a fleet total, N a subset count.
RATIO = re.compile(r"(?i)\b(%s)\s*(?:of|/)\s*(%s)\s+(?:the\s+|our\s+|all\s+)?(?:%s){0,2}%s\b" % (NUM, NUM, W, KIND_NOUN))
# `88 declarations across 33 kinds`: both numbers are fleet quantities.
# `| chain-name | `Kinds` | N billable |` -- the per-chain cost column in docs/coverage.md.
CHAIN_ROW = re.compile(r"\|\s*([a-z][a-z0-9-]*)\s*\|[^|]*\|\s*(%s)\s+billable\s*\|" % NUM)
SFIELD_KINDS = re.compile(r"(?i)\bdeclarations?\s+across\s+(%s)\s+kinds" % NUM)
SFIELDS = re.compile(r"(?i)\b(%s)\s+(?:declarations|additionalStatusFields|status\s+fields)\s+across\s+(%s)\s+kinds" % (NUM, NUM))

DATED = re.compile(r"\b20\d\d-\d\d-\d\d\b|\bas of\b|\bof writing\b|\bat the time\b|"
                   r"\b\d+\.\d+\.\d+\b|\bat [0-9a-f]{7,40}\b|\b(?:at|on) (?:commit|sha)\b", re.I)


class Claim:
    __slots__ = ("path", "line", "qty", "value", "text", "verdict", "why", "computed", "strong", "dated", "linetext", "key")

    def __init__(self, path, line, qty, value, text, strong):
        self.path, self.line, self.qty, self.value, self.text, self.strong = path, line, qty, value, text, strong
        self.verdict = self.why = self.computed = None
        self.dated, self.linetext, self.key = False, "", None


def _snippet(flat, a, b):
    s = max(0, a - 28)
    e = min(len(flat), b + 36)
    return re.sub(r"\s+", " ", flat[s:e]).strip()


_EXTRACT_CACHE = {}


def extract(path, text):
    """All numeric claims in one file as unjudged Claim objects. Memoised on (path, text): the
    self-test analyses ~a dozen near-identical copies of the tree, and the regex pass is the
    slow part. Fresh copies are returned, so a judged verdict never leaks between analyses."""
    import copy
    key = (path, text)
    if key not in _EXTRACT_CACHE:
        _EXTRACT_CACHE[key] = _extract(path, text)
    return [copy.copy(c) for c in _EXTRACT_CACHE[key]]


def _extract(path, text):
    flat = text.replace("\n", " ")
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    lines = text.split("\n")
    def lineno(off):
        return bisect.bisect_right(starts, off)
    out, taken = [], set()

    def add(qty, strong, m, grp, span=None):
        pos = m.start(grp)
        if (pos, qty) in taken:
            return
        v = to_int(m.group(grp))
        if v is None:
            return
        if strong and qty == "kinds" and v < MIN_TOTAL:
            strong = False
        taken.add((pos, qty))
        a, b = span or (m.start(), m.end())
        c = Claim(path, lineno(pos), qty, v, _snippet(flat, a, b), strong)
        c.dated = _dated(flat, pos)
        c.linetext = lines[c.line - 1]
        out.append(c)

    for m in SFIELDS.finditer(flat):
        add("status_fields", True, m, 1)
        add("status_field_kinds", True, m, 2)
        taken.add((m.start(2), "kinds"))
    for m in CHAIN_ROW.finditer(flat):
        pos = m.start(2)
        taken.add((pos, "billable"))
        c = Claim(path, lineno(pos), "chain_billable", to_int(m.group(2)), _snippet(flat, m.start(), m.end()), True)
        c.key = m.group(1)
        c.dated = _dated(flat, pos)
        c.linetext = lines[c.line - 1]
        out.append(c)
    for m in SFIELD_KINDS.finditer(flat):
        add("status_field_kinds", True, m, 1)
        taken.add((m.start(1), "kinds"))
    for m in RATIO.finditer(flat):
        add("kinds", True, m, 2)                     # denominator: fleet total (>= MIN_TOTAL)
        c = Claim(path, lineno(m.start(1)), "subset", to_int(m.group(1)), _snippet(flat, m.start(), m.end()), False)
        c.dated = _dated(flat, m.start(1))
        c.linetext = lines[c.line - 1]
        out.append(c)
        taken.add((m.start(1), "kinds"))
    for qty, strong, rx in RULES:
        for m in rx.finditer(flat):
            add(qty, strong, m, 1)
    return out


DATED_WINDOW = 120


def _dated(flat, pos):
    """A date/version/`as of` within DATED_WINDOW characters either side of the number. A
    window, not the physical line: the generator holds whole paragraphs on one source line,
    and one date anywhere on such a line would otherwise shield every count on it."""
    return bool(DATED.search(flat[max(0, pos - DATED_WINDOW):pos + DATED_WINDOW]))


def files(root):
    out = []
    for g in DOC_GLOBS:
        out += glob.glob(os.path.join(root, g))
    rel = sorted({os.path.relpath(p, root) for p in out} - {SELF})
    return rel


# ------------------------------------------------------------------ judging

def judge(claims, q):
    for c in claims:
        rel = c.path
        if c.qty == "subset":
            c.verdict, c.why = "UNVERIFIABLE", "subset: numerator of `N of M`, no computation registered (denominator is checked separately)"
            continue
        if c.qty == "chain_billable":
            if c.key not in q["chain_billable"]:
                c.verdict, c.why = "UNVERIFIABLE", "no chain file named %r" % c.key
                continue
            c.computed = q["chain_billable"][c.key]
        else:
            c.computed = q[c.qty]
        # CRDs are 2 per kind in some contexts; we do not extract CRD nouns, so no special case.
        if c.value == c.computed:
            c.verdict = "MATCH"
        elif _waived(c):
            c.verdict, c.why = "UNVERIFIABLE", "waived: " + _waived(c)
        elif rel in HISTORICAL_FILES:
            c.verdict, c.why = "UNVERIFIABLE", "historical: %s" % HISTORICAL_FILES[rel]
        elif c.dated:
            c.verdict, c.why = "UNVERIFIABLE", "dated: a date/version/`as of` within a line of the claim marks it a snapshot"
        elif c.strong:
            c.verdict = "MISMATCH"
        else:
            c.verdict, c.why = "UNVERIFIABLE", "ambiguous: `%d <noun>` is neither the fleet total (%d) nor stated as one" % (c.value, c.computed)
    return claims


def _waived(c):
    for path, sub, why in WAIVERS:
        if c.path == path and " ".join(sub.split()) in " ".join(c.linetext.split()):
            return why
    return None


def analyse(root, _q=None):
    """_q: precomputed quantities, for the self-test arms that mutilate files AFTER computing."""
    q = _q if _q is not None else computed(root)
    paths = files(root)
    if not [p for p in paths if p.startswith("docs/")]:
        raise Void("no docs/*.md found under %s" % root)
    claims = []
    for p in paths:
        try:
            text = open(os.path.join(root, p), encoding="utf-8").read()
        except (OSError, UnicodeDecodeError) as e:
            raise Void("%s unreadable (%s)" % (p, e))
        claims += extract(p, text)
    if not claims:
        raise Void("zero numeric claims extracted from %d files: a regex that stopped matching "
                   "reports clean by construction" % len(paths))
    judge(claims, q)
    for core in ("kinds", "providers"):
        if not any(c.qty == core and c.verdict == "MATCH" for c in claims):
            raise Void("no claim about %r matched its computed value: the extractor lost a "
                       "quantity this repo is known to state (README/index/coverage)" % core)
    return q, claims, paths


def report(q, claims, paths, inventory):
    print("computed: " + "  ".join("%s=%d" % (k, v) for k, v in q.items() if k != "chain_billable"))
    print("per-chain billable resources: " + "  ".join("%s=%d" % kv for kv in sorted(q["chain_billable"].items())))
    print("scanned %d files, %d claims\n" % (len(paths), len(claims)))
    for c in sorted(claims, key=lambda c: (c.path, c.line)):
        if c.verdict == "MATCH" and not inventory:
            continue
        if c.verdict == "UNVERIFIABLE" and not inventory:
            continue
        tail = ("  [%s]" % c.why) if c.why else ""
        comp = "" if c.computed is None else " -> computed %d" % c.computed
        print("%-13s %s:%d  %s=%d%s  | %s%s" % (c.verdict, c.path, c.line, c.qty, c.value, comp, c.text, tail))
    n = {v: sum(1 for c in claims if c.verdict == v) for v in ("MATCH", "MISMATCH", "UNVERIFIABLE")}
    print("\nMATCH %d   MISMATCH %d   UNVERIFIABLE %d (NOT verified; --inventory lists them)"
          % (n["MATCH"], n["MISMATCH"], n["UNVERIFIABLE"]))
    return n["MISMATCH"]


# ------------------------------------------------------------------ self-test

def _fail(msg):
    raise RuntimeError("SELF-TEST FAILED: " + msg)


def _copy_root(dst):
    for d in ("docs", "scripts", "restdefinitions", "openapi", "tests"):
        shutil.copytree(os.path.join(ROOT, d), os.path.join(dst, d),
                        ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(os.path.join(ROOT, "README.md"), dst)


def _edit(root, path, line, old, new):
    p = os.path.join(root, path)
    lines = open(p, encoding="utf-8").read().split("\n")
    if old not in lines[line - 1]:
        _fail("plant site %s:%d does not contain %r" % (path, line, old))
    lines[line - 1] = lines[line - 1].replace(old, new, 1)
    open(p, "w", encoding="utf-8").write("\n".join(lines))


def self_test():
    q, claims, _p = analyse(ROOT)
    bad = [c for c in claims if c.verdict == "MISMATCH"]
    if bad:
        _fail("baseline has %d mismatch(es): %s:%d" % (len(bad), bad[0].path, bad[0].line))

    # Plant sites are CHOSEN FROM THE INVENTORY: real MATCH claims the extractor reached, strong
    # and undated (so a wrong number is a MISMATCH, not a shielded one), in hand-written entry
    # docs and in generated output.
    def pick(path, qty):
        for c in claims:
            if c.verdict == "MATCH" and c.strong and not c.dated and c.path == path and c.qty == qty \
                    and re.search(r"\b%d\b" % c.value, c.linetext):
                return c
        _fail("inventory has no strong undated MATCH %s claim in %s to plant on" % (qty, path))
    sites = [pick("README.md", "kinds"), pick("docs/index.md", "providers"),
             pick("docs/coverage.md", "chain_billable")]

    for s in sites:
        with tempfile.TemporaryDirectory() as td:
            _copy_root(td)
            wrong = s.value + 1
            _edit(td, s.path, s.line, str(s.value), str(wrong))
            _q, cl, _ = analyse(td)
            hit = [c for c in cl if c.verdict == "MISMATCH" and c.path == s.path and c.line == s.line
                   and c.value == wrong]
            if not hit:
                _fail("planted %d for %d at %s:%d (%s) -- no MISMATCH naming that file and line"
                      % (wrong, s.value, s.path, s.line, s.qty))
            if any((c.path, c.line) != (s.path, s.line) for c in cl if c.verdict == "MISMATCH"):
                _fail("plant at %s:%d also tripped other claims" % (s.path, s.line))
            print("plant: %s:%d  %s %d -> %d  => MISMATCH  %r" % (s.path, s.line, s.qty, s.value, wrong, hit[0].text))

    # The generator is where a coverage.md count is FIXED. Its cost column is derived through
    # `@@billable:<chain>@@`; hand-typing a number back in (the regression this guards) must
    # trip the check in the generator file itself. The subject is reached by the same walker:
    # the generator already yields claims in the baseline.
    gen = "scripts/gen_samples_and_coverage.py"
    if not any(c.path == gen for c in claims):
        _fail("the extractor read no claim at all from %s" % gen)
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        text = open(os.path.join(td, gen), encoding="utf-8").read()
        ph = "@@billable:vpn@@"
        if text.count(ph) != 1:
            _fail("generator no longer carries the %s placeholder once" % ph)
        open(os.path.join(td, gen), "w", encoding="utf-8").write(text.replace(ph, str(q["chain_billable"]["vpn"] + 4)))
        _q, cl, _ = analyse(td)
        hit = [c for c in cl if c.verdict == "MISMATCH" and c.path == gen and c.qty == "chain_billable"]
        if not hit:
            _fail("a hand-typed wrong cost in the generator was not flagged")
        print("plant: %s  %s -> %d  => MISMATCH  %r" % (gen, ph, hit[0].value, hit[0].text))
        sites.append(hit[0])

    # INVERSE: a correct count, freshly written, must not trip; a wrong count carrying a date
    # is UNVERIFIABLE (dated), never a match and never a failure.
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        extra = os.path.join(td, "docs", "zz-control.md")
        open(extra, "w").write("The fleet is all %d RestDefinitions across %d providers.\n\n"
                               "On 2026-01-01 it was all 35 RestDefinitions across 10 providers.\n"
                               % (q["kinds"], q["providers"]))
        _q, cl, _ = analyse(td)
        mine = [c for c in cl if c.path == "docs/zz-control.md"]
        if any(c.verdict == "MISMATCH" for c in cl):
            _fail("a correct (or dated) count tripped the check")
        if sum(c.verdict == "MATCH" for c in mine) < 2:
            _fail("the correct counts were not read as MATCH: %r" % [(c.qty, c.verdict) for c in mine])
        if not any(c.verdict == "UNVERIFIABLE" and c.value == 35 for c in mine):
            _fail("the dated wrong count was not classed UNVERIFIABLE")
        # and the same wrong count WITHOUT a date is a mismatch
        open(extra, "w").write("The fleet is all 35 RestDefinitions across 10 providers.\n")
        _q, cl, _ = analyse(td)
        if sum(c.verdict == "MISMATCH" for c in cl) < 2:
            _fail("an undated wrong count was not flagged")

    # number words: a wrong written-out count must be read, not skipped
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        open(os.path.join(td, "docs", "zz-control.md"), "w").write("We cover all thirty-seven RestDefinitions.\n")
        _q, cl, _ = analyse(td)
        if not any(c.path == "docs/zz-control.md" and c.value == 37 and c.verdict == "MISMATCH" for c in cl):
            _fail("a number-word claim was not extracted")

    # VOID arms
    def must_void(label, thunk, why):
        """Void for the INTENDED reason: a different Void would leave this arm untested."""
        try:
            thunk()
        except Void as e:
            if why not in str(e):
                _fail("VOID arm %r raised Void for another reason: %s" % (label, e))
            return
        _fail("VOID arm %r returned instead of raising Void" % label)

    with tempfile.TemporaryDirectory() as td:
        must_void("empty root", lambda: analyse(td), "no RestDefinitions")
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        for p in glob.glob(os.path.join(td, "docs", "**", "*.md"), recursive=True):
            os.remove(p)
        must_void("no docs", lambda: analyse(td), "no docs/*.md")
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        q0 = computed(td)       # computed BEFORE the files are mutilated: the generator must import
        # every digit and every number word gone from every scanned file: zero claims
        for p in files(td):
            fp = os.path.join(td, p)
            t = open(fp, encoding="utf-8").read()
            t = re.sub(r"\b\d+\b", "x", t)
            t = re.sub(r"(?i)\b(%s)\b" % _NUMW, "many", t)
            open(fp, "w", encoding="utf-8").write(t)
        must_void("zero claims", lambda: analyse(td, _q=q0), "zero numeric claims")
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        # matched-nothing for a core quantity: claims exist, but none says `providers`
        q1 = computed(td)
        for p in files(td):
            fp = os.path.join(td, p)
            t = open(fp, encoding="utf-8").read()
            open(fp, "w", encoding="utf-8").write(re.sub(r"(?i)\bproviders\b", "vendors", t))
        must_void("core quantity unmatched", lambda: analyse(td, _q=q1), "no claim about 'providers'")
    with tempfile.TemporaryDirectory() as td:
        _copy_root(td)
        shutil.rmtree(os.path.join(td, "restdefinitions"))
        must_void("no definitions", lambda: analyse(td), "no RestDefinitions")
    print("self-test OK: baseline clean (%d claims), %d plant sites each tripped naming file+line, "
          "correct and dated counts do not trip, number words read, 5 VOID arms void"
          % (len(claims), len(sites)))


def main(argv):
    _refuse_under_optimize()
    try:
        if "--self-test" in argv:
            self_test()
            return 0
        q, claims, paths = analyse(ROOT)
    except Void as e:
        print("VOID: %s\nThis is NOT a pass: the instrument could not see what it compares." % e)
        return 2
    except RuntimeError as e:
        print(e)
        return 1
    return 1 if report(q, claims, paths, "--inventory" in argv) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
