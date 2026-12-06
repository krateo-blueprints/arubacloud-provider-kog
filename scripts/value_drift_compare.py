#!/usr/bin/env python3
"""Find permanent-drift keys by VALUE: same key, same type, different value. Offline.

    python3 -I scripts/value_drift_compare.py --sent CR.yaml --returned GET_BODY.json
            [--resource NAME] [--set VAR=VALUE ...]
    python3 -I scripts/value_drift_compare.py --self-test

EXIT CODES (chosen so that none collides with Python's own: 1 = uncaught traceback,
2 = "can't open file" and argparse usage errors; a missing input or bad usage can therefore
never be read as a verdict):
      0   compared at least one path; every common path holds an equal value
     10   FINDINGS: at least one common path differs in value (listed, classified)
     20   VOID: nothing was compared (zero common paths, unreadable/unparseable input, or an
          unresolvable --resource). The result means nothing; never read it as clean.
     30   SELF-TEST FAILED: a control did not hold
     64   usage error
     70   internal error (unexpected exception)

THE DEFECT CLASS (docs/coverage.md, schedule/ScheduledJob row). RDC compares the CR's keys
against the observe response. A key on BOTH sides whose VALUE differs can never compare
equal, so the controller re-PUTs on every resync (180s) forever. scripts/type_drift_sweep.py
compares declared TYPES (both sides here say `string`) and scripts/vendor_shape_probe.py
compares SETS OF PATHS; neither can see this.

WHAT IS COMPARED. SENT = the CR's spec (or a chain's resources[].spec); RETURNED = a raw GET
body. Both are walked together: dicts by shared key, lists by shared index, leaves by value.
Keys present on one side only are ignored here (that is vendor_shape_probe's territory).
A sent value still containing an unresolved ${VAR} is SKIPPED and counted, never compared,
so a placeholder cannot masquerade as drift; supply --set VAR=VALUE to resolve it.

CLASSES, in this precedence: whitespace, case, prefix (one value is the other with leading
text added, e.g. poweroff vs /poweroff), timezone-format (two ISO-8601 instants that are
equal, e.g. ...Z vs ...+00:00), type-mismatch (different JSON types), other. The first four
mean the SAME information is spelled differently: that is the finding that calls for a
responseTransform on the get verb (Kaas and ScheduledJob carry one). `other` may be a real
difference.

LIMITS, stated so they are not rediscovered. (1) The body RDC compares is the response AFTER
the get verb's responseTransform; this script reads whatever body you give it. Run it on a
RAW body to see what needs a transform, and a transformed one to confirm it was fixed.
(2) The fixture in tests/value-drift is synthesised from the recorded observation, not
captured. (3) The CR spec is what the controller is ASKED to send; nothing here proves the
bytes on the wire (defaults, requestFieldMapping, excludedSpecFields happen in between).
"""
import argparse
import copy
import datetime
import json
import os
import re
import sys

try:
    import yaml
except ImportError:
    sys.stderr.write("value_drift_compare: PyYAML is required\n")
    sys.exit(20)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "value-drift")
CHAIN = os.path.join(ROOT, "tests", "ga", "chains", "job.yaml")
PLACEHOLDER = re.compile(r"\$\{[^}]*\}")

EXIT_OK, EXIT_FINDINGS, EXIT_VOID, EXIT_SELFTEST, EXIT_USAGE, EXIT_INTERNAL = 0, 10, 20, 30, 64, 70


class Void(Exception):
    """The comparison could not be made; maps to exit 20."""


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as e:
        raise Void("cannot read %s: %s" % (path, e))
    try:
        return json.loads(text) if path.endswith(".json") else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as e:
        raise Void("cannot parse %s: %s" % (path, e))


def sent_from(doc, resource=None):
    """The spec a controller is asked to send, from a CR or a ga_chain chain file."""
    if isinstance(doc, dict) and isinstance(doc.get("resources"), list):
        rs = [r for r in doc["resources"] if isinstance(r, dict)]
        if resource is not None:
            rs = [r for r in rs if r.get("name") == resource]
        if len(rs) != 1:
            raise Void("chain file: --resource must select exactly one resource, %d matched" % len(rs))
        doc = rs[0]
    if not isinstance(doc, dict):
        raise Void("sent document is not a mapping")
    if isinstance(doc.get("spec"), dict):
        return doc["spec"]
    return doc


def substitute(node, env):
    if isinstance(node, dict):
        return {k: substitute(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [substitute(v, env) for v in node]
    if isinstance(node, str):
        return PLACEHOLDER.sub(lambda m: env.get(m.group(0)[2:-1], m.group(0)), node)
    return node


def parse_instant(s):
    if not isinstance(s, str) or not re.match(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d", s):
        return None
    t = s.strip()
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    try:
        d = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo is not None else None


def _is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def classify(sent, ret):
    """Class of the difference between two unequal values."""
    if type(sent) is not type(ret):
        return "other" if _is_num(sent) and _is_num(ret) else "type-mismatch"
    if not isinstance(sent, str):
        return "other"
    if sent.strip() == ret.strip():
        return "whitespace"
    if sent.lower() == ret.lower():
        return "case"
    for a, b in ((sent, ret), (ret, sent)):
        if a and b.endswith(a) and len(b) > len(a):
            return "prefix"
    da, db = parse_instant(sent), parse_instant(ret)
    if da is not None and db is not None and da == db:
        return "timezone-format"
    return "other"


def _same(a, b):
    if _is_num(a) and _is_num(b):
        return a == b
    return type(a) is type(b) and a == b


def compare(sent, ret, path="", out=None, stats=None):
    """Walk both documents together. Returns (findings, stats)."""
    if out is None:
        out, stats = [], {"compared": 0, "skipped_placeholder": 0}
    if isinstance(sent, dict) and isinstance(ret, dict):
        for k in sent:
            if k in ret:
                compare(sent[k], ret[k], "%s.%s" % (path, k) if path else str(k), out, stats)
    elif isinstance(sent, list) and isinstance(ret, list):
        for i in range(min(len(sent), len(ret))):
            compare(sent[i], ret[i], "%s[%d]" % (path, i), out, stats)
    elif isinstance(sent, (dict, list)) or isinstance(ret, (dict, list)):
        stats["compared"] += 1
        out.append({"path": path, "class": "type-mismatch", "sent": sent, "returned": ret})
    else:
        if isinstance(sent, str) and PLACEHOLDER.search(sent):
            stats["skipped_placeholder"] += 1
            return out, stats
        stats["compared"] += 1
        if not _same(sent, ret):
            out.append({"path": path, "class": classify(sent, ret), "sent": sent, "returned": ret})
    return out, stats


def run(sent_doc, ret_doc):
    """Compare; raise Void when nothing was compared."""
    findings, stats = compare(sent_doc, ret_doc)
    if stats["compared"] == 0:
        raise Void("zero common paths compared (skipped %d unresolved placeholders)"
                   % stats["skipped_placeholder"])
    return findings, stats


# ---- self-test ------------------------------------------------------------------------
EXPECTED = {
    "properties.executeUntil": "timezone-format",
    "properties.steps[0].actionUri": "prefix",
}
CHAIN_SENT = {"properties.executeUntil": "2027-01-01T00:00:00Z",
              "properties.steps[0].actionUri": "poweroff"}
ENV = {"PROJECT": "fixture-project", "LOCATION": "ITBG-Bergamo", "CS_ID": "fixture-cs"}


def _get(doc, path):
    for tok in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        doc = doc[int(tok[1:-1])] if tok.startswith("[") else doc[tok]
    return doc


def _check(ok, msg, fails):
    # explicit, not `assert`: asserts are stripped under python -O
    if not ok:
        fails.append(msg)


def self_test():
    fails = []
    try:
        chain = load(CHAIN)
        sent = substitute(sent_from(chain, "ga-job"), ENV)
        ret = load(os.path.join(FIXTURES, "job_get_response.json"))
    except Void as e:
        print("SELF-TEST FAILED: %s" % e)
        return EXIT_SELFTEST

    # the sent literals really are what the chain carries (a changed chain would otherwise
    # leave a green control that describes a chain nobody uses)
    for p, want in CHAIN_SENT.items():
        try:
            got = _get(sent, p)
        except (KeyError, IndexError, TypeError):
            got = "<absent>"
        _check(got == want, "chain %s is %r, expected %r" % (p, got, want), fails)

    # 1. positive control: exactly the two documented instances, correctly classified
    findings, stats = compare(sent, ret)
    _check(stats["compared"] > 2, "positive control compared only %d paths" % stats["compared"], fails)
    _check(stats["skipped_placeholder"] == 0, "unresolved placeholders in the control", fails)
    got = {f["path"]: f["class"] for f in findings}
    for p, cls in EXPECTED.items():
        _check(p in got, "NOT DETECTED: %s" % p, fails)
        _check(got.get(p) == cls, "%s classified %r, expected %r" % (p, got.get(p), cls), fails)
    _check(set(got) == set(EXPECTED), "unexpected findings: %s" % sorted(set(got) - set(EXPECTED)), fails)

    # 2. negative control: identical values on both sides -> no finding, and paths were read
    nfind, nstats = compare(sent, copy.deepcopy(sent))
    _check(nstats["compared"] > 2, "negative control compared only %d paths" % nstats["compared"], fails)
    _check(nfind == [], "negative control produced findings: %s" % [f["path"] for f in nfind], fails)

    # 3. classifier table, so each class is exercised and none is a catch-all
    table = [(" a", "a", "whitespace"), ("Abc", "abc", "case"), ("poweroff", "/poweroff", "prefix"),
             ("2027-01-01T00:00:00Z", "2027-01-01T00:00:00+00:00", "timezone-format"),
             ("2027-01-01T00:00:00Z", "2027-01-02T00:00:00+00:00", "other"),
             ("x", "y", "other"), ("1", 1, "type-mismatch")]
    for a, b, want in table:
        c = classify(a, b)
        _check(c == want, "classify(%r, %r) = %r, expected %r" % (a, b, c, want), fails)

    # 4. an empty comparison must be VOID, never clean
    try:
        run({"only": "sent"}, {"other": "returned"})
        fails.append("zero-path comparison did not raise VOID")
    except Void:
        pass

    if fails:
        print("SELF-TEST FAILED:")
        for f in fails:
            print("  ! %s" % f)
        return EXIT_SELFTEST
    print("self-test OK: %d paths compared, ScheduledJob executeUntil=timezone-format and "
          "actionUri=prefix detected, identical values -> 0 findings, empty comparison -> VOID"
          % stats["compared"])
    return EXIT_OK


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("usage error: %s\n" % message)
        sys.exit(EXIT_USAGE)


def main(argv):
    ap = _Parser(description=__doc__.split("\n")[0])
    ap.add_argument("--sent")
    ap.add_argument("--returned")
    ap.add_argument("--resource")
    ap.add_argument("--set", action="append", default=[], metavar="VAR=VALUE")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    if not a.sent or not a.returned:
        ap.error("--sent and --returned are required")
    env = {}
    for kv in a.set:
        if "=" not in kv:
            ap.error("--set wants VAR=VALUE")
        k, v = kv.split("=", 1)
        env[k] = v
    try:
        sent = substitute(sent_from(load(a.sent), a.resource), env)
        findings, stats = run(sent, load(a.returned))
    except Void as e:
        print("VOID: %s" % e)
        return EXIT_VOID
    print("compared %d paths (%d skipped: unresolved placeholder)"
          % (stats["compared"], stats["skipped_placeholder"]))
    for f in findings:
        print("  %-16s %s  sent=%r returned=%r" % (f["class"], f["path"], f["sent"], f["returned"]))
    if findings:
        print("%d finding(s). Classes other than `other`/`type-mismatch` are spelling differences "
              "of one value: a responseTransform on the get verb is the fix." % len(findings))
        return EXIT_FINDINGS
    print("no value differences on the common paths")
    return EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001 -- must never leak Python's own exit 1
        print("INTERNAL ERROR: %r" % (e,))
        sys.exit(EXIT_INTERNAL)
