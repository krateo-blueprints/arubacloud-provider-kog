#!/usr/bin/env python3
"""Assert each generated <Kind>Configuration CRD exposes EXACTLY the auth method its
OAS document declares, with exactly that method's field set.

From the openstack-nova-operator-kog session, and the load-bearing idea is theirs:
the comparison must be EQUALITY, not membership.

    got == ["apiKey"]        <- a completeness assertion
    "apiKey" in got          <- passes on a CRD that ALSO carries bearer

Membership cannot see the interesting failure, which is a document generating both --
and nor can a rejection test. This repo already has rejection evidence: a published
0.2.0 chart sent `authentication.bearer` to three resources whose document declares
apiKey and the API server refused it. That proves the wrong thing is refused; this
proves there is nothing wrong to reach for. They are complementary and neither
subsumes the other.

A kind is judged against EVERY document its RestDefinition resolves against: the
top-level `oasPath` and any per-verb `oasPath` (CloudServer's create resolves onto
compute-provider_v1.1.json). If those documents declare different methods the kind
FAILS rather than one side being picked: one Configuration CRD cannot match both.
`--self-test` runs only the offline controls; `--documents-only` derives every
expectation from the documents and stops before any kubectl call.
`openapi/auditing.json` is vendored but consumed by no RestDefinition, so this check
never opens it, by design (out of scope, not counted as covered).

The expectation is DERIVED from the same OAS the generator reads, never hardcoded, so
it cannot drift from the documents: 8 of the 13 declare `apiKey` with `in: header`
and 5 declare `http/bearer`, and if that split changes this check changes with it.

Reads only. Needs no vendor API and no credentials.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from providers import CONFIGMAP_PROVIDERS  # noqa: E402

GROUP = "arubacloud.ogen.krateo.io"
# What each scheme type generates in the Configuration CRD. Measured off the samples
# that are server-dry-run against these CRDs on every PR, so it is not a guess.
FIELDS = {
    "apiKey": ["header", "tokenRef", "valuePrefix"],
    "bearer": ["tokenRef"],
}

# Negative-test hook, so verifying the FAILURE path never means editing this file.
# Three times tonight a planted edit plus its cleanup went into one shell invocation,
# the slow part timed out, and the planted state was left behind -- once in a script a
# live run was reading. An env override makes the wrong-expectation test a flag rather
# than a mutation:
#     ASSERT_AUTH_EXPECT_OVERRIDE='{"bearer":["tokenRef","bogus"]}'
# It is read only when set, so it cannot affect CI, and a bad value fails loudly
# rather than silently disabling the check.
_ov = os.environ.get("ASSERT_AUTH_EXPECT_OVERRIDE")
if _ov:
    try:
        FIELDS = {**FIELDS, **json.loads(_ov)}
    except Exception as e:
        raise SystemExit(f"ASSERT_AUTH_EXPECT_OVERRIDE is not valid JSON: {e}")
    print(f"  NOTE: expectation overridden for testing -> {FIELDS}")


def declared_method(doc):
    """The single auth method this document declares, per its securitySchemes.

    Returns (method, None) or (None, reason). A None method means NO EXPECTATION COULD
    BE DERIVED, which the caller must treat as a failure rather than a skip -- see the
    comment at the call site for why that distinction cost a silent pass.
    """
    schemes = (doc.get("components") or {}).get("securitySchemes") or {}
    methods = set()
    for sc in schemes.values():
        if sc.get("type") == "apiKey" and sc.get("in") == "header":
            methods.add("apiKey")
        elif sc.get("type") == "http" and sc.get("scheme") == "bearer":
            methods.add("bearer")
    if len(methods) != 1:
        return None, f"document declares {sorted(methods) or 'no'} usable scheme(s)"
    return methods.pop(), None


def kubectl(*args):
    return subprocess.run(["kubectl", *args], capture_output=True, text=True)


def oas_key(oas_path):
    """The CONFIGMAP_PROVIDERS key an oasPath names: `configmap://ns/cm/<key>.json`.

    The same derivation validate.py uses for a per-verb oasPath (the last path segment
    minus `.json`), so this check and the validator agree on what a path means.
    """
    return (oas_path or "").rsplit("/", 1)[-1].removesuffix(".json")


def definition_documents(defn):
    """Every document a RestDefinition resolves against, derived from ITS OWN oasPath
    values: spec.oasPath plus every spec.resource.verbsDescription[].oasPath.

    Returns {oasPath: [where, ...]}, `where` being "resource" or "<action> verb". No
    kind is special-cased: any kind that grows a per-verb oasPath is covered the moment
    it does. Before this, only the directory name chose the document, so
    compute-provider_v1.1.json -- reached by CloudServer's create -- was never opened.
    """
    spec = defn.get("spec") or {}
    out = {}
    if spec.get("oasPath"):
        out.setdefault(spec["oasPath"], []).append("resource")
    for v in ((spec.get("resource") or {}).get("verbsDescription") or []):
        if v.get("oasPath"):
            out.setdefault(v["oasPath"], []).append(f"{v.get('action')} verb")
    return out


def kind_expectation(defn, load_doc):
    """(method, None) or (None, reason) for one RestDefinition.

    `load_doc(filename)` returns the parsed document. A kind whose documents all declare
    the SAME method yields that method. If any document is unresolvable, declares no
    single usable method, or the documents DISAGREE, the result is a failure: a
    Configuration CRD is one object, so it cannot match two different schemes, and
    picking one (first, resource-level, majority) would hide the vendor change this
    check exists to surface. The reason names each document, its method and where it is
    used, so the finding says which document moved.
    """
    docs = definition_documents(defn)
    if not docs:
        return None, "declares no oasPath"
    per_doc = {}   # filename -> (method, where)
    for path, where in sorted(docs.items()):
        fn = CONFIGMAP_PROVIDERS.get(oas_key(path))
        if not fn:
            return None, (f"oasPath {path} names '{oas_key(path)}', which is not in "
                          f"CONFIGMAP_PROVIDERS ({', '.join(where)})")
        m, why = declared_method(load_doc(fn))
        if not m:
            return None, f"{fn} ({', '.join(where)}): {why}"
        per_doc[fn] = (m, where)
    methods = {m for m, _ in per_doc.values()}
    if len(methods) != 1:
        desc = "; ".join(f"{fn} declares {m} ({', '.join(w)})"
                         for fn, (m, w) in sorted(per_doc.items()))
        return None, (f"its documents DISAGREE on auth, and one Configuration CRD cannot "
                      f"match both: {desc}")
    return methods.pop(), None


def _need(cond, msg):
    """Explicit raise, not `assert`: `python -O` strips asserts and a control that is
    stripped reports success having checked nothing."""
    if not cond:
        raise AssertionError(msg)


def _self_test():
    """Exercise the derivation at its limit, including inputs no vendor publishes.

    The completeness assertion exists to catch inputs nobody thought to try, and its
    motivating input -- a document declaring BOTH apiKey and bearer -- has never
    occurred in this repo or in openstack-nova-operator-kog. It cannot be tested
    against a real document, so it is tested against a synthetic one here. That is the
    difference between "no document in the tree violated the rule" and "the rule has
    been exercised".
    """
    def doc(schemes):
        return {"components": {"securitySchemes": schemes}}

    m, why = declared_method(doc({"k": {"type": "apiKey", "in": "header"}}))
    _need((m, why) == ("apiKey", None), (m, why))
    m, why = declared_method(doc({"b": {"type": "http", "scheme": "bearer"}}))
    _need((m, why) == ("bearer", None), (m, why))

    # THE CASE THAT MOTIVATES THE WHOLE ASSERTION. No vendor ships it; synthesised so
    # it is not merely unobserved.
    m, why = declared_method(doc({"k": {"type": "apiKey", "in": "header"},
                                  "b": {"type": "http", "scheme": "bearer"}}))
    _need(m is None and "apiKey" in why and "bearer" in why, (m, why))

    _need(declared_method(doc({}))[0] is None, "none at all")
    _need(declared_method({})[0] is None, "no components")
    _need(declared_method(doc({"o": {"type": "oauth2"}}))[0] is None, "unrecognised")
    # apiKey in a cookie is not the header scheme this repo converts to
    _need(declared_method(doc({"c": {"type": "apiKey", "in": "cookie"}}))[0] is None,
          "cookie apiKey")

    # --- per-verb oasPath: the documents a kind resolves against ---
    bearer = doc({"b": {"type": "http", "scheme": "bearer"}})
    apikey = doc({"k": {"type": "apiKey", "in": "header"}})
    docs = {"compute-provider.json": bearer, "compute-provider_v1.1.json": bearer}

    def defn(top, verbs=()):
        return {"spec": {"oasPath": f"configmap://ns/cm/{top}.json",
                         "resource": {"verbsDescription": [
                             {"action": a, "oasPath": f"configmap://ns/cm/{p}.json"}
                             if p else {"action": a} for a, p in verbs]}}}

    d = definition_documents(defn("compute", [("create", "compute11"), ("get", None)]))
    _need(d == {"configmap://ns/cm/compute.json": ["resource"],
                "configmap://ns/cm/compute11.json": ["create verb"]}, d)

    # AGREE: two documents, same scheme -> that scheme
    m, why = kind_expectation(defn("compute", [("create", "compute11")]), docs.__getitem__)
    _need((m, why) == ("bearer", None), (m, why))

    # DISAGREE: the per-verb document moved to apiKey. Must be a failure that names the
    # moved document and the verb, never a pick of one side.
    moved = dict(docs, **{"compute-provider_v1.1.json": apikey})
    m, why = kind_expectation(defn("compute", [("create", "compute11")]), moved.__getitem__)
    _need(m is None and "DISAGREE" in why
          and "compute-provider_v1.1.json declares apiKey (create verb)" in why
          and "compute-provider.json declares bearer" in why, (m, why))
    # ... and the same plant seen by a kind WITHOUT a per-verb oasPath is invisible to it:
    # a kind is judged on its own documents, which is why the old directory-only
    # derivation could not see v1.1 at all.
    m, why = kind_expectation(defn("compute"), moved.__getitem__)
    _need((m, why) == ("bearer", None), (m, why))
    # the per-verb document alone being unusable is a failure too
    broken = dict(docs, **{"compute-provider_v1.1.json": {}})
    m, why = kind_expectation(defn("compute", [("create", "compute11")]), broken.__getitem__)
    _need(m is None and "compute-provider_v1.1.json" in why, (m, why))
    # an oasPath naming no known document is a failure, not a skip
    m, why = kind_expectation(defn("compute", [("create", "nosuchdoc")]), docs.__getitem__)
    _need(m is None and "nosuchdoc" in why, (m, why))
    m, why = kind_expectation({"spec": {}}, docs.__getitem__)
    _need(m is None and "no oasPath" in why, (m, why))


def _refuse_under_optimize():
    """Controls are explicit raises, and `python -O` / PYTHONOPTIMIZE is refused outright
    so a future bare assert cannot be stripped into a run that exits 0 having checked
    nothing (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("assert_auth_crds.py: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def main():
    _refuse_under_optimize()
    _self_test()
    if "--self-test" in sys.argv[1:]:
        print("self-test OK")
        return 0
    documents_only = "--documents-only" in sys.argv[1:]
    ctx = os.environ.get("KUBE_CONTEXT")
    pre = ["--context", ctx] if ctx else []
    fail = checked = 0

    import glob
    import yaml
    # Every RestDefinition, with the documents IT resolves against. The kind is what the
    # CRD is named after; the documents come from the definition's own oasPath values
    # (resource-level and per-verb), not from the directory it happens to sit in.
    defs = []
    for f in sorted(glob.glob(os.path.join(ROOT, "restdefinitions", "**", "*.yaml"),
                              recursive=True)):
        d = yaml.safe_load(open(f)) or {}
        kind = ((d.get("spec") or {}).get("resource") or {}).get("kind")
        if kind:
            defs.append((kind, os.path.relpath(f, ROOT), d))

    # The glob above DISCOVERS what to assert, so an empty result is a green run that
    # asserted nothing. Measured: 36 kinds. If that glob ever returns nothing -- the
    # tree renamed, this script run from the wrong directory -- every loop below
    # iterates zero times, `fail` stays 0 and this returns 0.
    if not defs:
        print("NOTHING TO ASSERT: no RestDefinition under restdefinitions/ declared a "
              "spec.resource.kind.\nA clean result here would mean only that nothing "
              "was looked at.")
        return 1

    # PHASE 1, offline: derive each kind's expected method from every document it
    # resolves against. A kind with no derivable expectation is a FAILURE, never a skip
    # (see the history note below). Runs before any kubectl call so a document-side
    # finding does not depend on a cluster, and so --documents-only can stop here.
    cache, opened = {}, set()

    def load_doc(fn):
        if fn not in cache:
            cache[fn] = json.load(open(os.path.join(ROOT, "openapi", fn)))
        opened.add(fn)
        return cache[fn]

    expect = {}
    for kind, f, d in defs:
        try:
            want, why = kind_expectation(d, load_doc)
        except (OSError, ValueError) as e:
            want, why = None, f"cannot read a document: {e}"
        if not want:
            # THIS WAS A `continue` AND IT WAS A SILENT PASS. A document whose auth
            # method cannot be derived -- two schemes, or none recognisable -- had its
            # provider's CRDs skipped, `fail` left alone, and the script exited 0 with
            # a green CI. Identical in shape to snowplow#1001: a stage that fails is
            # skipped with no outcome. If an expectation cannot be derived, nothing can
            # be asserted, and NOT ASSERTING MUST BE LOUD. A vendor adding a second
            # scheme is a material change that deserves a red build, not a log line.
            print(f"  FAIL {kind} ({f}): {why} -- cannot derive an expectation, so its "
                  f"Configuration CRD goes unasserted")
            fail += 1
            continue
        expect[kind] = want
    print(f"  documents opened: {len(opened)} -> {', '.join(sorted(opened))}")

    if documents_only:
        print(f"\n{len(expect)} kind(s) with a derived expectation, {fail} failure(s) "
              f"(--documents-only: no CRD was read)")
        return 1 if fail or not expect else 0

    # ONE wait for the whole set, not one per CRD.
    #
    # Gate on Established rather than on the RestDefinition's Ready: nova measured
    # Ready going true BEFORE the CRDs exist, twice -- Ready at t+148s with CRDs
    # arriving t+148-149s, and Ready at t+177s with CRDs at t+177-179s
    # (oasgen-provider#314). So some wait is needed. But they arrive within ~1-2s of
    # each other, so waiting per CRD waits for the same event 36 times: at 120s
    # each that is up to 72 minutes when something is genuinely absent, which is
    # how a useful check becomes one nobody leaves enabled.
    #
    # MEASURED 2026-10-31, because the 72 minutes above is a COMPUTED WORST CASE
    # and was being read as an observation. In CI this batch wait plus all 36
    # assertions takes 8 SECONDS. But 8s is not a measurement of establishment
    # latency: the preceding "every RestDefinition reaches Ready" step takes 2m46s
    # and establishment happens during it, so this wait finds nothing left to wait
    # for. The defensible claim is that the batch form costs ~0 when establishment
    # has already happened and bounds the worst case when it has not.
    w = kubectl(*pre, "wait", "--for=condition=Established",
                *[f"crd/{k.lower()}configurations.{GROUP}" for k in sorted(expect)],
                "--timeout=180s")
    if w.returncode != 0:
        # Not fatal on its own: a CRD that is absent is reported per-resource below,
        # which says WHICH one rather than that the batch failed.
        print(f"  note: not all CRDs Established within 180s "
              f"({(w.stderr or '').strip()[:100]})")

    for kind in sorted(expect):
        want = expect[kind]
        crd = f"{kind.lower()}configurations.{GROUP}"
        r = kubectl(*pre, "get", "crd", crd, "-o", "json")
        if r.returncode != 0:
            # Absent is NOT the same as wrong, and saying so matters: a CRD that
            # has not been Established yet reads identically to one that is broken.
            print(f"  MISS {crd}: not present ({(r.stderr or '').strip()[:70]})")
            fail += 1
            continue
        try:
            v = json.loads(r.stdout)["spec"]["versions"][0]
            auth = (v["schema"]["openAPIV3Schema"]["properties"]["spec"]
                    ["properties"]["authentication"]["properties"])
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            print(f"  FAIL {crd}: no authentication schema to read ({e})")
            fail += 1
            continue
        checked += 1
        got = sorted(auth)
        if got != [want]:
            print(f"  FAIL {crd}: expected EXACTLY ['{want}'] (its documents "
                  f"declare {want}), got {got}")
            fail += 1
            continue
        gotf = sorted((auth[want] or {}).get("properties") or {})
        if gotf != FIELDS[want]:
            print(f"  FAIL {crd}: {want} fields {gotf}, expected {FIELDS[want]}")
            fail += 1
            continue
        print(f"  OK   {crd:52s} methods={got} fields={gotf}")

    print(f"\n{checked} Configuration CRD(s) asserted, {fail} failure(s)")
    if checked == 0:
        # The backstop: every way the count can reach zero while `fail` stays zero is
        # a green run with no assertion behind it.
        print("NOTHING WAS ASSERTED. A clean result here would mean nothing.")
        return 1
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
