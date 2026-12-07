#!/usr/bin/env python3
"""Drive a declared chain of resources through create -> observe -> drift -> delete.

Chains are DATA (tests/ga/chains/*.yaml), not code. Every resource added by hand as
another bash block was another chance to repeat a shell bug, and two of those already
cost real money: a subshell that silently discarded the teardown registry and left
four live resources running, and progress text captured into an id because it went to
stdout. Neither failure mode exists here.

Teardown runs in reverse dependency order from a finally block, so a failure anywhere
still removes what was created, and residue is then verified against the API rather
than inferred from the CRs disappearing.

Usage:
    scripts/ga_chain.py tests/ga/chains/schedule.yaml [--with-billable] [--keep]
                        [--existing]

--existing OBSERVES CRs AN EARLIER RUN LEFT BEHIND instead of creating them. It exists
for the in-place upgrade axis: install stack A, run the chain with --keep, upgrade the
stack to B, then re-run with --existing. The CRs are then the ones stored under A's
schema and reconciled by B's controllers, which is the only way to measure an upgrade
rather than a fresh install. Every resource must already be present -- a missing one is
a hard failure, because creating it here would measure a fresh CR and report it as a
survivor. Nothing is applied, so the spec under measurement is not rewritten; the
observe, drift and delete phases run unchanged.

Chain format:

    name: schedule
    vars: {PROJECT: ..., LOCATION: ITBG-Bergamo}
    residue:                       # endpoints checked for leftovers, ${VAR} expanded
      - /projects/${PROJECT}/providers/Aruba.Schedule/backupPolicies
    resources:
      - kind: BackupPolicy
        name: ga-backuppolicy
        billable: false            # true => skipped unless --with-billable
        spec: {...}                # ${VAR} and ${id:OtherKind} expanded
        drift: /projects/${PROJECT}/providers/Aruba.Schedule/backupPolicies/${id:self}

`${id:self}` is this resource's own upstream id. `${id:Kind}` is another resource's,
and `${id:<name>}` selects a specific one by CR name -- required whenever a chain
contains two resources of the same kind, since `${id:Kind}` resolves to whichever ran
last.
"""

import atexit
import base64
import glob
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

import yaml

# Unbuffered: stdout is block-buffered when redirected to a file, so a run killed
# externally leaves an EMPTY log and no way to tell what it had created. That is
# exactly how a killed run turned into resources with no record of them.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTEXT = os.environ.get("KUBE_CONTEXT", "kind-aruba-ga")
NS = os.environ.get("NS", "default")
GROUP = "arubacloud.ogen.krateo.io"
API = os.environ.get("ARUBA_API", "https://api.arubacloud.com")
TOKEN_SECRET = os.environ.get("ARUBA_TOKEN_SECRET", "arubacloud-token")
TOKEN_SECRET_NS = os.environ.get("ARUBA_TOKEN_SECRET_NS", "default")
TIMEOUT = int(os.environ.get("TIMEOUT", "420"))
DRIFT_TIMEOUT = int(os.environ.get("DRIFT_TIMEOUT", "300"))
# How long a single resource's delete may take to become verifiable. The default is
# the old fixed budget (12 polls, 15s apart). It is a knob because three minutes
# cannot distinguish a delete that STALLS from one that is merely slow, and that
# distinction is the entire open question on schedule/BackupPolicyAssignment: its
# delete has never once been observed with its referenced volume still alive and a
# window long enough to finish in.
DELETE_VERIFY_SECONDS = int(os.environ.get("DELETE_VERIFY_SECONDS", "180"))


def kubectl(*args, check=False, stdin=None):
    return subprocess.run(
        ["kubectl", "--context", CONTEXT, *args],
        capture_output=True, text=True, check=check, input=stdin,
    )


_TOKEN = None


class TokenUnavailable(Exception):
    """The credential could not be read. An ORDINARY exception, on purpose.

    token() used to raise SystemExit, which is not an Exception: the teardown's
    `except Exception   # never block the teardown` did not catch it, so a failed Secret
    read mid-teardown (api() re-reads it on every 401) abandoned the loop at the current
    resource and left every remaining billable CR undeleted, with no inventory. Same
    class as the BrokenPipeError _PipeSafeStream absorbs, through a different exception
    type. It is converted to a clean process exit in exactly one place, the `__main__`
    block, after any teardown has run.
    """


def token(force=False):
    """Read the ESO-managed Secret, which is the only copy anything keeps fresh.

    A file under /tmp is a manual-bootstrap artefact and goes stale the moment ESO
    rotates; preferring it produced 401s against an otherwise healthy cluster.

    Cached, because every API call asks for it; `force=True` goes back to the Secret
    for a token ESO has since refreshed. A chain can easily outlive one token -- a
    billable run died of exactly that, every delete and the whole residue check
    answering 401, which left a 20 GB volume's fate unknown until it was swept by
    hand. Nothing here may depend on a token minted twenty minutes ago.
    """
    global _TOKEN
    if _TOKEN is not None and not force:
        return _TOKEN
    r = kubectl("get", "secret", TOKEN_SECRET, "-n", TOKEN_SECRET_NS,
                "-o", "jsonpath={.data.token}")
    if r.returncode == 0 and r.stdout.strip():
        _TOKEN = base64.b64decode(r.stdout).decode()
        return _TOKEN
    # The kubectl stderr goes in the message. Without it this said "no token in
    # default/arubacloud-token" when the real cause was `--context kind-aruba-ga does not
    # exist` -- a message about the credential for a failure about the cluster, which cost
    # a measurement on the upgrade axis. KUBE_CONTEXT defaults to a kind context, so any
    # caller against a different cluster that forgets to set it lands here.
    raise TokenUnavailable(
        f"no token in {TOKEN_SECRET_NS}/{TOKEN_SECRET} via context '{CONTEXT}'"
        + (f": {r.stderr.strip()[:200]}" if r.stderr.strip() else
           " (the Secret read returned nothing; KUBE_CONTEXT is "
           f"'{CONTEXT}' -- is that the cluster you meant?)"))


# Attempt census, so a transport-failure count has a denominator.
#
# A run on 2026-11-07 logged 7 `TimeoutError` retries across four resources. That
# number alone says nothing: the state lines below are printed only when a state
# CHANGES, so every GET that saw no change is invisible, and 7-out-of-unknown is not
# a rate. Reporting a bare numerator to a vendor is how a weak claim discredits the
# measurements next to it.
_CALLS = {"attempts": 0, "transport_errors": 0, "http_errors": 0, "ok": 0,
          "undecodable": 0}


def call_census():
    """Return the attempt census as a one-line summary, with the rate if meaningful."""
    a = _CALLS["attempts"]
    if not a:
        return "no API calls were attempted"
    te = _CALLS["transport_errors"]
    und = (f", {_CALLS['undecodable']} undecodable 2xx body(ies)"
           if _CALLS["undecodable"] else "")
    return (f"{a} API call attempt(s): {_CALLS['ok']} ok, {te} transport failure(s) "
            f"({100.0 * te / a:.1f}%), {_CALLS['http_errors']} HTTP error(s){und}")


def api(method, path, body=None, _retried=False):
    _CALLS["attempts"] += 1
    req = urllib.request.Request(
        f"{API}{path}{'&' if '?' in path else '?'}api-version=1.0",
        method=method,
        headers={"Authorization": f"Bearer {token()}",
                 "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            status = resp.status
        if not raw:
            _CALLS["ok"] += 1
            return status, None
        # "Decoded" and "could not decode" must not read the same. A 2xx whose body is
        # not JSON -- a proxy's HTML page, a truncated response -- used to raise
        # JSONDecodeError out of this function: callers either crashed mid-teardown
        # (skipping the Secret cleanup) or, were the exception ever swallowed, would
        # have taken the missing body for an empty successful read. Report it as a
        # non-answer (status 0, like a transport failure), never as a 2xx with no body.
        try:
            parsed = json.loads(raw)
        except ValueError as e:
            _CALLS["undecodable"] += 1
            print(f"    undecodable HTTP {status} body on {method} "
                  f"{path.rsplit('/', 1)[-1]}: {type(e).__name__}, "
                  f"{len(raw)} byte(s) starting {raw[:60]!r} — NOT an answer, "
                  f"treated as unread", file=sys.stderr)
            return 0, None
        _CALLS["ok"] += 1
        return status, parsed
    except urllib.error.HTTPError as e:
        if e.code == 401 and not _retried:
            # The token expired under us. ESO keeps the Secret current, so read it
            # again and replay the call once; a second 401 is a real authz failure.
            print("    401 — re-reading the ESO Secret and retrying once",
                  file=sys.stderr)
            token(force=True)
            return api(method, path, body, _retried=True)
        _CALLS["http_errors"] += 1
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, None
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as e:
        # TRANSPORT failure, not an answer from Aruba. Returning 0 lets the polling
        # loops treat it as "ask again" instead of a verdict, and keeps it clearly
        # distinct from any real status code.
        #
        # This exists because a single `TimeoutError: The read operation timed out` on
        # one SSL read killed a 20-minute billable run mid-drift-poll: urlopen raises
        # that outside HTTPError, nothing caught it, and the VpcPeeringRoute verdict
        # was lost. The teardown still ran, so nothing leaked -- but the run had to be
        # paid for twice.
        _CALLS["transport_errors"] += 1
        print(f"    transport error on {method} {path.rsplit('/', 1)[-1]}: "
              f"{type(e).__name__} — will retry "
              f"({_CALLS['transport_errors']} of {_CALLS['attempts']} attempts so far)",
              file=sys.stderr)
        return 0, None


def expand(obj, variables, ids, self_kind=None):
    """Substitute ${VAR} and ${id:Kind}/${id:self} throughout a nested structure."""
    if isinstance(obj, dict):
        return {k: expand(v, variables, ids, self_kind) for k, v in obj.items()}
    if isinstance(obj, list):
        return [expand(v, variables, ids, self_kind) for v in obj]
    if not isinstance(obj, str):
        return obj

    def sub(m):
        key = m.group(1)
        if key.startswith("id:"):
            want = key[3:]
            want = self_kind if want == "self" else want
            if want not in ids:
                raise KeyError(f"${{{key}}} used before {want} was created")
            return ids[want]
        if key not in variables:
            raise KeyError(f"undefined variable ${{{key}}}")
        return str(variables[key])

    return re.sub(r"\$\{([^}]+)\}", sub, obj)


def wait_ready(kind, name):
    deadline = time.time() + TIMEOUT
    while True:
        r = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                    'jsonpath={.status.conditions[?(@.type=="Ready")].status}')
        if r.stdout.strip() == "True":
            return True
        if time.time() >= deadline:
            # Print everything the CR knows, not just the condition MESSAGE. A
            # Registry run reported `TIMEOUT: ... never became Ready — ` with nothing
            # after the dash, because the only condition was Creating and its message
            # is empty: the output discarded the reason, the elapsed time and the
            # whole status block, and so could not distinguish "this resource failed"
            # from "TIMEOUT is shorter than this resource takes". It was the latter --
            # Registry fails at ~1818s against a 420s default -- and that is exactly
            # the defect this harness has now hit three times: a diagnostic that drops
            # the one fact needed to read it.
            conds = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                            "jsonpath={range .status.conditions[*]}"
                            "{.type}={.status}({.reason}): {.message}; {end}").stdout
            st = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                         "json").stdout
            extra = ""
            try:
                status = (json.loads(st) or {}).get("status") or {}
                rest = {k: v for k, v in status.items() if k != "conditions"}
                if rest:
                    extra = f"\n      status (minus conditions): {json.dumps(rest)[:400]}"
            except Exception:
                pass
            print(f"    TIMEOUT: {kind}/{name} never became Ready after {TIMEOUT}s"
                  f"\n      conditions: {conds.strip()[:400] or '(none reported)'}"
                  f"{extra}"
                  f"\n      NOTE: this is a TIMEOUT, not a terminal failure. Raise "
                  f"TIMEOUT if the resource is still provisioning — Registry reaches "
                  f"Failed at ~1818s and KaasBackup at ~1637s, both beyond the 420s "
                  f"default.", file=sys.stderr)
            return False
        time.sleep(10)


def served_version(kind):
    """Ask the cluster which version the CRD actually serves.

    Not every resource is v1-0-0. The CRD version derives from the OAS info.version,
    and metering declares "1.0" rather than "1.0.0", so AlertRule is served at v1-0.
    Hardcoding a default meant a chain entry for it would be rejected outright.
    """
    r = kubectl("get", "crd", "-o",
                "jsonpath={range .items[?(@.spec.names.kind=='" + kind + "')]}"
                "{.spec.versions[0].name}{end}")
    return r.stdout.strip() or None


def upstream_id(kind, name, id_path=None):
    """Find the upstream id in status, whatever the API chose to call it.

    Not every resource reports `id`. Aruba returns `keyId` for security/Key and
    `kmipId` for Kmip, and a runner that only knew metadata.id and id declared those
    resources broken when they were in fact working perfectly -- the CR was Ready with
    status.keyId populated. Fall back to any *Id field before giving up.
    """
    candidates = [f"{{.status.{id_path}}}"] if id_path else []
    candidates += ["{.status.metadata.id}", "{.status.id}"]
    for path in candidates:
        r = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o", f"jsonpath={path}")
        if r.stdout.strip():
            return r.stdout.strip()

    r = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o", "jsonpath={.status}")
    try:
        st = json.loads(r.stdout or "{}")
    except Exception:
        return None
    for k, v in st.items():
        if k.lower().endswith("id") and isinstance(v, str) and v:
            return v
    return None


# A write is refused while the resource is still settling, with
#
#   400 {"field": "Status", "message": "invalid status"}
#
# which is indistinguishable from a rejected body if you only look at the status code.
# That is what made SecurityRule read as a resource whose drift cannot be tested for
# this entire campaign: the very same body that gets a 400 while the rule is Updating
# gets a 200 once it is Active. Confirmed by hand -- created a rule over the API,
# PUT the declared spec (200), PUT it again immediately (400 invalid status), waited
# for Active, PUT the identical body again (200).
#
# Aruba's own DELETE is refused the same way while a child is still going, so this is
# the API's general convention and not a quirk of one endpoint.
SETTLED = {"Active", "Created", "Available", "Running"}
BUSY = {"Creating", "InCreation", "Updating", "Deleting", "Pending", "Provisioning"}


def busy_refusal(resp):
    """True when a 400 means "try again later", not "send a different body".

    Both key spellings, deliberately. This API uses at least three error envelopes:
    network and storage send `errors: [{field, message}]`, the container provider
    sends `errors: [{fieldName, errorMessage}]`, and the 1.1 compute endpoint matches
    neither. Keying on `field` alone made this return False for every container
    resource, so the retry below never fired and Registry's drift was reported as
    "400 for every body shape tried" when the real answer was "ask again in a minute".
    The message casing differs too ("invalid status" vs "Invalid status"), so match
    the field name, not the prose.
    """
    if not isinstance(resp, dict):
        return False
    return any(isinstance(e, dict)
               and (e.get("field") == "Status" or e.get("fieldName") == "Status")
               for e in resp.get("errors") or [])


SETTLE_TIMEOUT = int(os.environ.get("SETTLE_TIMEOUT", "420"))


def dig(obj, dotted):
    """Read a dotted path out of a nested dict, returning None rather than raising.

    A missing intermediate and a present-but-null leaf both give None, and callers treat
    None as "could not read it" instead of comparing None to a value -- which would turn
    a failed read into a false finding.
    """
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


class InstrumentError(RuntimeError):
    """This harness could not take a reading -- NOT a finding about the resource under test.

    "The field path I was given reads nothing" and "the vendor did the wrong thing" are
    different statements and must never be reported with the same words: the first sends
    the operator to fix the chain fixture, the second sends them to the vendor or the
    controller. Everything raised with this class means the former.
    """


def field_matches(item, dotted, want):
    """True, False, or None meaning THE FIELD COULD NOT BE READ.

    Never folds an unreadable field into False: `str(dig(...))` yields "None", which
    compares, so the str() form turns a failed read into a confident verdict. The
    comparison stays type-tolerant (a vendor returning 123 where the declaration says
    "123" still matches); only None is kept out of it.
    """
    v = dig(item, dotted)
    if v is None:
        return None
    return str(v) == str(want)


def select_by_field(items, dotted, want, where):
    """Items whose `dotted` equals `want`, raising InstrumentError when NOT ONE item in a
    non-empty collection has a readable value at `dotted` -- that is a wrong path, not an
    absent resource.

    If some items read and some do not, the readable ones are usable and nothing raises.
    An empty collection raises nothing either: there is nothing to read, which is a
    different thing from an unreadable path.
    """
    items = list(items or [])
    verdicts = [field_matches(i, dotted, want) for i in items]
    if items and all(v is None for v in verdicts):
        raise InstrumentError(
            f"{where}: none of the {len(items)} item(s) has a readable value at "
            f"'{dotted}' -- the field path is wrong or the shape differs from the "
            f"declaration. This is a failed READ, so no conclusion about "
            f"{dotted} == {want!r} is available from it.")
    return [i for i, v in zip(items, verdicts) if v]


def _collection_items(body):
    """Aruba's list envelope is {total, values[]}; tolerate a plain list too."""
    if isinstance(body, dict):
        for k in ("values", "items", "value"):
            if isinstance(body.get(k), list):
                return body[k]
        return None
    return body if isinstance(body, list) else None


def wait_synced(kind, name, timeout=180):
    """Assert the CR reports Synced=True, which is NOT implied by Ready.

    `Ready` describes the external resource; `Synced` describes whether the last
    reconcile succeeded. The pair can disagree, and the disagreement is the signature of
    oasgen#540: an adopted CR whose Update hard-failed sat at Ready=True with
    Synced=False/ReconcileError and no PUT ever sent. A harness reading only Ready, or
    only ground truth upstream, cannot see it -- which is what this one did until
    2026-11-12, and what azuredevops-provider-kog named as the first limit of their own
    0.57.0 evidence.

    It PRINTS ON SUCCESS, deliberately. The first version returned True silently, and the
    run log then contained no occurrence of the word Synced at all: a pass was
    indistinguishable from the assertion never executing, which is the one thing an
    assertion must never be. Absence of the condition is also reported differently from
    Synced=False -- "the provider never set it" and "the last reconcile failed" need
    different fixes.
    """
    deadline = time.time() + timeout
    started = time.time()
    while True:
        r = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                    'jsonpath={.status.conditions[?(@.type=="Synced")].status}')
        if r.stdout.strip() == "True":
            print(f"    ASSERTED Synced=True on {kind}/{name} "
                  f"after {time.time() - started:.0f}s")
            return True
        if time.time() >= deadline:
            conds = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                            "jsonpath={range .status.conditions[*]}"
                            "{.type}={.status}({.reason}): {.message}; {end}").stdout
            if "Synced=" not in conds:
                print(f"    FAIL: {kind}/{name} reports NO Synced condition at all after "
                      f"{timeout}s -- a missing condition, not a failed reconcile. "
                      f"conditions: {conds.strip()[:400] or '(none)'}", file=sys.stderr)
            else:
                print(f"    FAIL: {kind}/{name} never reached Synced=True after {timeout}s"
                      f"\n      conditions: {conds.strip()[:400]}", file=sys.stderr)
            return False
        time.sleep(5)


def adopt_precreate(res, variables, ids, kind, name):
    """Create the resource AT THE VENDOR before the CR exists, so findby has prey.

    `self` cannot be used: for any kind whose identifier is vendor-assigned, the
    resource's own path is unknowable until the POST answers. So this works from the
    COLLECTION path and reads the new id out of the response.
    """
    ad = res["adopt"]
    coll = expand(ad["path"], variables, ids, kind)
    body = expand(ad["body"], variables, ids, kind)
    idp = ad.get("idPath", "metadata.id")
    match = ad.get("match", "metadata.name")
    mval = str(expand(ad["matchValue"], variables, ids, kind))

    print(f"--- ADOPT: pre-creating {kind}/{name} at the vendor (no CR yet)")
    code, resp = api("POST", coll, body)
    if code not in (200, 201, 202):
        raise RuntimeError(
            f"adopt pre-create failed: POST {coll} -> {code} {str(resp)[:300]}")

    pre = dig(resp, idp) if isinstance(resp, dict) else None
    if pre is None:
        deadline = time.time() + 180
        while True:
            lcode, lbody = api("GET", coll)
            hit = select_by_field(_collection_items(lbody) or [], match, mval,
                                  f"adopt pre-create GET {coll}")
            if len(hit) == 1:
                pre = dig(hit[0], idp)
                if pre is None:
                    raise InstrumentError(
                        f"adopt pre-create: found the pre-created resource by "
                        f"{match}={mval} at {coll} but cannot read its id at "
                        f"idPath '{idp}' -- a failed read, not an adoption result")
                break
            if len(hit) > 1:
                raise RuntimeError(
                    f"adopt pre-create: {len(hit)} resources already carry {match}={mval} "
                    f"before the CR exists -- the fixture is dirty and an adoption test "
                    f"against it would prove nothing")
            if time.time() >= deadline:
                raise RuntimeError(
                    f"adopt pre-create: nothing at {coll} carries {match}={mval} after "
                    f"180s (list said {lcode}); the POST reported {code} but nothing "
                    f"exists for the CR to adopt")
            time.sleep(10)
    if pre is None:
        raise InstrumentError(
            f"adopt pre-create: no id readable at idPath '{idp}' -- a failed read, "
            f"not an adoption result")
    pre = str(pre)
    print(f"    pre-created upstream, {idp}={pre}, {match}={mval}")
    return pre, coll, idp, match, mval, ad


def adopt_assert(kind, name, rid, pre, coll, idp, match, mval, ad):
    """The two claims adoption makes, each failing with its own message.

    A different id means the controller CREATED instead of adopting; two resources with
    the same name mean it created a DUPLICATE. One "adoption failed" message would not
    tell them apart, and the duplicate case is the one that costs money.
    """
    if pre is None:
        raise InstrumentError(
            f"adopt assert: the pre-created id was never read (idPath '{idp}'), so "
            f"'{kind}/{name} id={rid}' has nothing to be compared with")
    if str(rid) != str(pre):
        raise RuntimeError(
            f"ADOPTION FAILED: {kind}/{name} reports id={rid}, but the resource "
            f"pre-created at the vendor has {idp}={pre}. It did not adopt it.")

    code, body = api("GET", coll)
    items = _collection_items(body)
    if items is None:
        # Was a WARNING on stderr and a normal return: the chain went on as though
        # adoption were fully verified, and the duplicate is the case that costs money.
        # Raised as InstrumentError, like the unread pre-created id above: the probe
        # could not take the reading, which is not the same as the reading being bad.
        raise InstrumentError(
            f"adopt assert: GET {coll} returned {code} with no readable list, so the "
            f"no-duplicate claim for '{kind}/{name}' is NOT established (this is not "
            f"evidence that no duplicate exists)")
    else:
        same = select_by_field(items, match, mval, f"adopt assert GET {coll}")
        if len(same) != 1:
            raise RuntimeError(
                f"DUPLICATE CREATED: {len(same)} resources at {coll} carry "
                f"{match}={mval}, expected 1. ids: {[dig(i, idp) for i in same]}")
        print(f"    ADOPTED: CR id == pre-created id ({pre}), and exactly 1 resource "
              f"upstream carries {match}={mval}")


def adopt_corrected(kind, name, coll, pre, ad, variables, ids):
    """Assert the state the resource was ADOPTED IN has actually been corrected.

    Without this the chain proves adoption and then proves a LATER injected drift gets
    corrected, but never that the difference present at adoption time was reconciled --
    which is the Update-after-adoption path oasgen#540 is about. Ready and Synced can
    both be true while this is still wrong, because they report what the controller
    believes, and this reads the vendor.
    """
    spec = ad.get("corrected")
    if not spec:
        return
    path = spec["path"]
    want = expand(spec["equals"], variables, ids, kind)
    url = f"{coll}/{pre}"
    code, body = api("GET", url)
    if code != 200 or not isinstance(body, dict):
        raise RuntimeError(
            f"adopt corrected-check: GET {url} -> {code}; cannot read the adopted "
            f"resource, so the correction is UNVERIFIED (not proven absent)")
    got = dig(body, path)
    if got != want:
        raise RuntimeError(
            f"ADOPTION DID NOT CONVERGE: {kind}/{name} is Ready and Synced, but upstream "
            f"{path}={got!r} while the CR declares {want!r}. The difference present at "
            f"adoption time was never corrected -- this is the oasgen#540 shape.")
    print(f"    CONVERGED: the adoption-time difference was corrected upstream "
          f"({path} == {want!r})")


def wait_settled(url, timeout=None):
    """Poll until the resource is in a state that accepts writes. -> (code, body).

    Unknown states are treated as settled: an unrecognised state must not silently
    cost us the drift assertion, and a refused PUT is retried anyway.

    Three distinct outcomes, kept distinct (the convention of _await_restored: a probe
    that could not take a reading is not a verdict):
      * settled, or a non-200 answer -> returned at once, as before;
      * polled, still busy at the deadline -> the last (200, body) actually read;
      * NEVER read at all (every GET was a transport failure, code 0: dead token, DNS,
        partition) -> (0, None), which drift_check already reports as "cannot read ...
        skipped" rather than as a verdict. A transport blip is still retried, but it no
        longer escapes the deadline: it used to `continue` past the only deadline
        check, so a persistent code 0 looped forever at 10s per iteration, unattended,
        with the billable resources still alive. The deadline is now checked ONCE, at
        the foot of the loop, and no branch skips it.
    """
    timeout = SETTLE_TIMEOUT if timeout is None else timeout
    deadline = time.time() + timeout
    started, seen, last_ok = time.time(), None, None
    name = url.rsplit('/', 1)[-1]
    while True:
        code, body = api("GET", url)
        if code == 0:                      # transport blip: ask again, within the deadline
            state = "(unreachable)"
        elif code != 200 or not isinstance(body, dict):
            return code, body
        else:
            last_ok = (code, body)
            state = (body.get("status") or {}).get("state")
        # Log every TRANSITION. Without this the probe reports only its own verdict
        # and the state that produced it is lost: KaasBackup's drift came back as "400
        # for every body shape" with no record of what the resource was doing, which
        # cannot distinguish "still settling" from "settled and immutable" from
        # "failed". Printing on change costs one line per transition and is the
        # difference between a measurement and a guess. Unreachable is a state too.
        if state != seen:
            print(f"    state {name}: "
                  f"{seen or '(first read)'} -> {state} at t+{time.time()-started:.0f}s")
            seen = state
        if code == 200 and state not in BUSY:
            return code, body
        if time.time() >= deadline:
            break
        time.sleep(10)
    if last_ok is None:
        print(f"    drift: never got a successful read of {name} within {timeout}s "
              f"(transport failure) -- NOT MEASURED", file=sys.stderr)
        return 0, None
    print(f"    drift: {name} still {last_ok[1].get('status', {}).get('state')} "
          f"after {timeout}s", file=sys.stderr)
    return last_ok


# The update method is DERIVED from the vendored OAS, not assumed to be PUT.
#
# This machinery hardcoded `api("PUT", ...)` at both drift call sites. Across the whole
# vendored set, 29 item paths declare PUT and exactly ONE declares PATCH with no PUT:
# `Aruba.Compute/cloudServers/{cloudServerId}`. So CloudServer's drift was PUTting to a
# PATCH-only endpoint, and Aruba answered
#     400 {"errors":[{"fieldName":"Flavor","errorMessage":"Please specify flavor."},
#                    {"fieldName":"Product","errorMessage":"not found"}]}
# which is CREATE-body validation -- the PUT was reaching a create-like handler. I read
# those field names as an update defect in Aruba's API and was one command away from
# filing it upstream, on three servers' worth of evidence for the wrong conclusion.
# The error named the cause and I read it as the symptom.
_OAS_CACHE = {}


def _oas_docs():
    """Every vendored OAS document, loaded once."""
    if not _OAS_CACHE:
        for f in sorted(glob.glob(os.path.join(ROOT, "openapi", "*.json"))):
            try:
                _OAS_CACHE[f] = json.load(open(f))
            except Exception:
                continue
    return _OAS_CACHE


def update_method(url):
    """PUT or PATCH for this concrete URL, per the OAS. None if it declares neither.

    Matches a concrete path against the templated ones: same segment count, and each
    OAS segment either equals the concrete segment or is a `{placeholder}`. Returns
    PUT when both exist, since that is what every native `update` verb declares and what every
    existing drift assertion was proven against.
    """
    concrete = [seg for seg in url.split("?")[0].split("/") if seg]
    for doc in _oas_docs().values():
        for tmpl, ops in (doc.get("paths") or {}).items():
            segs = [seg for seg in tmpl.split("/") if seg]
            if len(segs) != len(concrete):
                continue
            if not all(t.startswith("{") or t == c for t, c in zip(segs, concrete)):
                continue
            verbs = {v.lower() for v in ops}
            if "put" in verbs:
                return "PUT"
            if "patch" in verbs:
                return "PATCH"
    return None


def update_body_props(url):
    """The property names the OAS says this URL's update body accepts, by level.

    Returns {"": {top-level names}, "properties": {names under `properties`}} or None
    when the operation declares no resolvable body. Matched exactly as update_method
    matches, so the two cannot disagree about which operation a URL names.

    This exists because a create body and an update body are different schemas, and
    sending a create-only field to the update endpoint is rejected outright.
    SecurityGroup is the live case: `SecurityGroupDto.properties` carries
    {default, preset} while `SecurityGroupPropertiesUpdateDto` carries {default} ONLY.
    The chain's declared spec is what create sent, so it includes `preset`, and the
    PUT refused it -- which the harness reported as "400 for every body shape tried"
    and I read as Aruba refusing SecurityGroup updates. It was refusing one field.

    Measured against a live Active security group, seven shapes:
        metadata + properties.default      -> 200 accepted
        metadata only (no properties)      -> 500 Internal Server Error
        metadata without location          -> 400 Status: invalid status
        tags only / properties only        -> 400 Name: field is required
        response echo, with or without status -> 400 Status: invalid status
    """
    method = update_method(url)
    if not method:
        return None
    concrete = [seg for seg in url.split("?")[0].split("/") if seg]
    for doc in _oas_docs().values():
        for tmpl, ops in (doc.get("paths") or {}).items():
            segs = [seg for seg in tmpl.split("/") if seg]
            if len(segs) != len(concrete):
                continue
            if not all(t.startswith("{") or t == c for t, c in zip(segs, concrete)):
                continue
            op = ops.get(method.lower())
            if not isinstance(op, dict):
                continue

            def deref(node, _depth=0):
                """Resolve $ref and collapse a description-only allOf wrapper."""
                if not isinstance(node, dict) or _depth > 6:
                    return node if isinstance(node, dict) else {}
                if "$ref" in node:
                    name = node["$ref"].split("/")[-1]
                    return deref((doc.get("components", {})
                                     .get("schemas", {}) or {}).get(name, {}),
                                 _depth + 1)
                if "allOf" in node and len(node["allOf"]) == 1:
                    return deref(node["allOf"][0], _depth + 1)
                return node

            body = (((op.get("requestBody") or {}).get("content") or {})
                    .get("application/json") or {}).get("schema")
            if body is None:
                return None
            top = deref(body)
            props = top.get("properties") or {}
            inner = deref(props.get("properties") or {}).get("properties") or {}
            return {"": set(props), "properties": set(inner)}
    return None


def prune_to_update_schema(cand, url):
    """Drop fields the update body does not declare. Returns (cand, dropped names).

    Silent pruning would be its own bug -- a field the author meant to drift would
    vanish and the assertion would pass on a weaker claim -- so the caller logs what
    went.
    """
    allowed = update_body_props(url)
    if not allowed:
        return cand, []
    dropped = []
    for key in list(cand):
        if allowed[""] and key not in allowed[""]:
            dropped.append(key)
            cand.pop(key)
    if allowed["properties"] and isinstance(cand.get("properties"), dict):
        for key in list(cand["properties"]):
            if key not in allowed["properties"]:
                dropped.append(f"properties.{key}")
                cand["properties"].pop(key)
    return cand, dropped


def _subset(want, got):
    """True when every key/value in `want` appears in `got`, recursively.

    The honest question for an OBJECT field is "did the controller restore the state I
    asked for", not "is the remote object byte-identical to my request". An API that
    echoes `{uri, id, name}` for a field submitted as `{uri}` HAS restored the desired
    state, and deep equality would call that a failure forever -- making object
    assertions unusable on every object field in this catalogue, which is why none
    existed.

    Catches oasgen#322 by construction: a populated desired object against an empty
    remote `{}` returns False here, where the comparison that bug describes returned
    equal. See the assertions in _drift_explicit.
    """
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return False
        return all(k in got and _subset(v, got[k]) for k, v in want.items())
    if isinstance(want, list):
        if not isinstance(got, list) or len(want) != len(got):
            return False
        return all(_subset(w, g) for w, g in zip(want, got))
    return want == got


def _drift_explicit(kind, name, url, body, assertion):
    """Inject drift with an explicit PUT body and converge on one named field.

    `assertion` is {"path": "<dotted path>", "equals": <value>} -- the value the
    controller must restore. Both are required: a probe that injects without
    asserting cannot tell correction from the API quietly ignoring the write.
    """
    # A screen that cannot detect a known-bad case is a function that returns false.
    # Both directions, and the oasgen#322 shape explicitly.
    for _ok, _what in (
            (_subset("a", "a") and not _subset("a", "b"), "scalar equality"),
            (_subset({"uri": "/x"}, {"uri": "/x", "id": "1"}), "api added keys: ok"),
            (not _subset({"uri": "/x"}, {}), "oasgen#322 shape"),
            (not _subset({"uri": "/x"}, None), "None remote"),
            (_subset({"a": {"b": 1}}, {"a": {"b": 1, "c": 2}}), "nested superset"),
            (not _subset({"a": {"b": 1}}, {"a": {"b": 2}}), "nested mismatch")):
        if not _ok:  # explicit, not assert: must survive python -O
            raise RuntimeError(f"_subset screen cannot discriminate: {_what}")

    has = [k for k in ("equals", "contains") if k in (assertion or {})]
    if not assertion or "path" not in assertion or len(has) != 1:
        print(f"    drift: {kind}/{name} declares driftBody without exactly one of "
              f"driftAssert.equals / driftAssert.contains \u2014 skipped",
              file=sys.stderr)
        return None
    path, mode = assertion["path"], has[0]
    want = assertion[mode]

    def restored(observed):
        """Did the controller put the desired state back?

        `equals` is exact and right for a scalar. `contains` is a recursive subset and
        is the only workable form for an object the API decorates with its own fields.
        """
        return (observed == want) if mode == "equals" else _subset(want, observed)

    def read(doc):
        cur = doc
        for part in path.split("."):
            if not isinstance(cur, dict):
                return None
            cur = cur.get(part)
        return cur

    _m = update_method(url) or "PUT"
    if _m != "PUT":
        print(f"    drift: using {_m} — the OAS declares no PUT for this path")
    code, resp = None, None
    for _ in range(3):
        code, resp = api(_m, url, body)
        if code in (200, 202, 204):
            break
        if not busy_refusal(resp):
            break
        wait_settled(url, 120)
    if code not in (200, 202, 204):
        print(f"    drift: PUT returned {code} for {kind}/{name} — cannot inject",
              file=sys.stderr)
        return None

    # Prove the write landed. Without this an API that accepts and ignores the PUT
    # looks identical to a controller that corrected it instantly, and the check
    # passes having tested nothing -- the same vacuous pass oasgen#76 produced.
    #
    # POSITIVE confirmation, not absence of refutation. This used to return None only
    # when ONE read came back 200 AND a dict AND already restored, so a 500, a 429 or a
    # non-dict body fell through as though the drift had landed -- and the next poll that
    # read the untouched original value printed DRIFT CORRECTED for a correction that
    # never happened. Same shape and same retries as the tag path (_confirm_landed):
    # the write may be asynchronous, and not confirming is the probe's problem, never a
    # verdict on the controller, so every non-confirmation returns None.
    landed, code, last = _confirm_landed(
        url, lambda doc: not restored(read(doc)))
    if not landed and last is None:
        print(f"    drift: PUT was accepted ({code}) but {kind}/{name} could not be read "
              f"back, so it is NOT KNOWN whether {path} was changed -- the probe could "
              f"not confirm the condition it tests. Not a controller failure; skipped.",
              file=sys.stderr)
        return None
    if not landed:
        print(f"    drift: PUT was accepted but {path} is still {want!r} — the API "
              f"ignored the write, nothing to correct. Not a controller failure; the "
              f"probe could not create the condition.", file=sys.stderr)
        return None
    print(f"    drift injected via driftBody ({path}={read(last)!r}) and CONFIRMED "
          f"present upstream; waiting for correction to {want!r}")

    kubectl("annotate", f"{kind}.{GROUP}", name, "-n", NS,
            f"drift-probe={int(time.time())}", "--overwrite")
    return _await_restored(kind, name, url, read, restored, path)


def _confirm_landed(url, landed, tries=6, delay=5):
    """Poll until `landed(doc)` is true of a successful read. -> (landed, code, last_doc).

    Positive confirmation that injected drift is really there, shared by both drift
    paths. `last_doc` is the last successfully read (HTTP 200, dict) body, or None when
    no read ever succeeded -- the caller needs that to say "the API dropped the write"
    (a read that disagreed) rather than "we could not look" (no read at all), which are
    different claims and must not share a message.
    """
    code, last = None, None
    for _ in range(tries):
        code, doc = api("GET", url)
        if code == 200 and isinstance(doc, dict):
            last = doc
            if landed(doc):
                return True, code, last
        time.sleep(delay)
    return False, code, last


def _await_restored(kind, name, url, read, restored, where):
    """Poll until `restored(read(doc))`. True corrected, False still drifted, None unread.

    `read` extracts the observed value from a GET body, `where` names it for the message.
    `cur` used to be assigned only inside the HTTP-200 branch, so a token that expired
    mid-wait (every GET non-200), or DRIFT_TIMEOUT=0, reached the final print with it
    unbound (the tag path: NameError) or as None (the explicit path: a "still None"
    controller-failure verdict). "Never managed to read it" is not "read it and it was
    still drifted": it is the probe failing to take a reading, so it is SKIPPED (None),
    like the unreadable-resource return in drift_check, not a failure.
    """
    deadline, cur, read_ok = time.time() + DRIFT_TIMEOUT, None, False
    while time.time() < deadline:
        code, doc = api("GET", url)
        if code == 200 and isinstance(doc, dict):
            read_ok = True
            cur = read(doc)
            if restored(cur):
                print(f"    DRIFT CORRECTED for {kind}/{name}")
                return True
        time.sleep(20)
    if not read_ok:
        print(f"    drift: never got a successful read of {kind}/{name} within "
              f"{DRIFT_TIMEOUT}s -- correction NOT MEASURED, skipped", file=sys.stderr)
        return None
    print(f"    DRIFT NOT CORRECTED for {kind}/{name} ({where} still {cur!r})",
          file=sys.stderr)
    return False


def _await_tags_cleared(kind, name, url):
    """Poll until the drifted tag is gone. True corrected, False still drifted, None unread."""
    return _await_restored(kind, name, url,
                           lambda doc: (doc.get("metadata") or {}).get("tags"),
                           lambda tags: tags == [], "tags")


def drift_check(kind, name, url, spec=None, drift_body=None, drift_assert=None):
    """Set a tag upstream and require the controller to remove it.

    A chain may instead declare `driftBody` + `driftAssert`, which replaces the tag
    trick with an explicit PUT. That is not a convenience: the tag trick assumes the
    resource HAS `metadata.tags`, and the flat project-provider resources do not.
    `FolderUpdateDto` is `{name, default}` with `additionalProperties: false`, so
    adding a `metadata` key is a 400 and the probe reported drift as untestable --
    which is how Folder sat at beta on the claim that its only convergeable field was
    the account-wide `default` switch. It is not: Folder's get/update/delete all build
    their path from `status.id`, never from `name`, so `name` is an ordinary mutable
    field that can be perturbed and converged without touching `default` at all.

    Deliberately the scenario oasgen-provider#76 got wrong: the CR declares
    `tags: []`, and before 0.22.1 an empty list matched any remote list, so this
    assertion passed vacuously while the resource stayed diverged.
    """
    # Same derivation as _drift_explicit: PUT is what every native `update` verb declares,
    # but CloudServer declares PATCH and no PUT, and sending PUT there reaches a
    # create-like handler that answers 400 about a missing Flavor.
    _m = update_method(url) or "PUT"
    if _m != "PUT":
        print(f"    drift: using {_m} — the OAS declares no PUT for this path")
    # Ready on the CR does not mean writable upstream: the controller reports Ready as
    # soon as its observe succeeds, which can be while the resource is still Updating.
    code, body = wait_settled(url)
    if code != 200 or not isinstance(body, dict):
        print(f"    drift: cannot read {kind}/{name} (HTTP {code}) — skipped", file=sys.stderr)
        return None

    if drift_body is not None:
        return _drift_explicit(kind, name, url, drift_body, drift_assert)

    # Build the PUT body from the DECLARED SPEC where we have one, not from the GET
    # response. A response is not necessarily a valid request: Dbaas returns
    # properties.networking as {vpc:{uri}, subnet:{uri}, securityGroup:{uri}} while the
    # update accepts {vpcUri, subnetUri, securityGroupUri}. Echoing the response back
    # therefore reads as setting Vpc to null, and Aruba answers
    #
    #   400 "The field 'Vpc' cannot be modified after the DBaaS has been created."
    #
    # for Vpc, SecurityGroup and Subnet at once -- a create-only-field error for fields
    # the caller never meant to touch. Omitting `networking` does not help (same error,
    # it reads as nulling them) and metadata alone returns 500. Sending the spec's own
    # networking block, which is already in request shape, returns 200 and the
    # controller then converges the tag. Confirmed by hand against a live Active Dbaas.
    #
    # This probe injects drift, so it must send something the API accepts; the declared
    # spec is the only thing guaranteed to be in request shape, being what create sent.
    # The response echo stays as the fallback for resources a chain declares no spec for.
    # Neither shape is universally correct, so try both. Dbaas accepts only the spec
    # shape; SecurityRule accepts only the echo (its declared spec omits fields the
    # update requires, and sending just metadata+properties is a 400). Picking one
    # would silently stop testing drift on whichever resources disagree -- which is
    # exactly how Dbaas drift sat SKIPPED for the whole campaign while reading like a
    # resource limitation rather than a probe bug.
    candidates = []
    if spec and ("metadata" in spec or "properties" in spec):
        candidates.append(("declared spec",
                           {k: json.loads(json.dumps(v)) for k, v in spec.items()
                            if k in ("metadata", "properties")}))
    echo = json.loads(json.dumps(body))
    echo.pop("status", None)
    emd = echo.setdefault("metadata", {})
    for k in ("id", "uri", "creationDate", "updateDate", "createdBy",
              "updatedBy", "project", "category", "version"):
        emd.pop(k, None)
    candidates.append(("response echo", echo))
    for _, cand in candidates:
        cand.setdefault("metadata", {})["tags"] = ["drifted-by-hand"]

    # Prune each candidate to what the UPDATE body declares. The declared spec is what
    # CREATE sent, and a create-only field is rejected by the update endpoint -- which
    # looks identical to the API refusing updates entirely. Logged, never silent: a
    # dropped field the author meant to drift would weaken the assertion invisibly.
    pruned = []
    for label, cand in candidates:
        cand, dropped = prune_to_update_schema(cand, url)
        if dropped:
            pruned.append(f"{label}: dropped {', '.join(sorted(dropped))}")
    for note in pruned:
        print(f"    drift body pruned to the update schema — {note}")

    # 202 Accepted is a normal answer here: storage updates are asynchronous, and
    # treating anything but 200 as a failure silently skipped the drift check on every
    # resource whose update is queued rather than applied inline.
    shape, code, detail = None, None, None
    for label, cand in candidates:
        for _ in range(3):
            code, resp = api(_m, url, cand)
            if code in (200, 202, 204):
                break
            detail = resp
            if not busy_refusal(resp):
                break   # a real rejection: try the next shape, not the same one again
            wait_settled(url, 120)
        if code in (200, 202, 204):
            shape = label
            break
    if shape is None:
        # The field-level errors, not just the code. Aruba answers RFC7807 with
        # `errors: [{field, message}]` -- NOT fieldName/errorMessage, which is what
        # this printed before and why a real "Status: invalid status" came out as
        # "None: None" and sent me looking for a body-shape bug that was not there.
        errs = ""
        if isinstance(detail, dict) and detail.get("errors"):
            errs = " — " + "; ".join(
                f"{e.get('field') or e.get('fieldName')}: "
                f"{e.get('message') or e.get('errorMessage')}"
                for e in detail["errors"][:3] if isinstance(e, dict))
        elif isinstance(detail, dict) and detail.get("title"):
            errs = " — " + str(detail["title"])
        tried = ", ".join(l for l, _ in candidates)
        _, now = api("GET", url)
        st = (now or {}).get("status") if isinstance(now, dict) else None
        cur = st.get("state") if isinstance(st, dict) else st
        print(f"    drift: PUT returned {code} for every body shape tried ({tried})"
              f"{errs} — cannot inject into {kind}/{name} (state at refusal: {cur})",
              file=sys.stderr)
        return None
    # CONFIRM THE INJECTION LANDED BEFORE WAITING FOR IT TO BE UNDONE.
    #
    # Without this the check cannot fail. It sends a PATCH, gets a 2xx, and then polls
    # until `tags == []` -- so an API that ACCEPTS the write and silently does not
    # persist the tag makes the very first poll succeed, and the probe reports
    # DRIFT CORRECTED for a correction that never happened because a drift that never
    # happened. `_drift_explicit`'s own docstring already said this -- "a probe that
    # injects without asserting cannot tell correction from the API quietly ignoring
    # the write" -- and the tag-trick path, which is the one most GA resources use, had
    # no such assertion.
    #
    # Caught on CloudServer: the run reported DRIFT CORRECTED while snowplow's log
    # showed the reconciling stage making ZERO api calls. Nothing corrected anything;
    # the tag was never there to correct. That result was one commit away from being
    # recorded as GA evidence.
    #
    # A short poll, not a single read: the write may be asynchronous, which is why 202
    # is accepted above. Not finding the tag is NOT a pass and NOT a failure of the
    # controller -- it is the probe being unable to create the condition it tests, so
    # it returns None (skipped) and says which shape was accepted.
    injected, code, _ = _confirm_landed(
        url, lambda now: "drifted-by-hand" in ((now.get("metadata") or {}).get("tags") or []))
    if not injected:
        print(f"    drift: {shape} was ACCEPTED ({code}) but the tag did not persist "
              f"for {kind}/{name} — the API took the write and dropped it, so there is "
              f"no drift to correct and this proves NOTHING about convergence. Not a "
              f"controller failure; the probe could not create the condition.",
              file=sys.stderr)
        return None
    print(f"    drift injected via {shape} (tags=[drifted-by-hand]) and CONFIRMED "
          f"present upstream; waiting for correction")

    kubectl("annotate", f"{kind}.{GROUP}", name, "-n", NS,
            f"drift-probe={int(time.time())}", "--overwrite")
    return _await_tags_cleared(kind, name, url)


def drift_tally(observed, drift_results):
    """Count the four drift outcomes over the resources that were actually observed.

    `drift_check` returns True (corrected), False (not corrected) or None (SKIPPED), and a
    chain resource with no `drift:` key never calls it at all. The exit code folds all of
    that into one bit that fails only on False, so a run in which NOTHING was drift-tested
    exits 0 exactly like one where everything was corrected. These counts are what lets a
    caller say which of the two happened. `observed` is the chain resources that reached
    Ready (billable ones skipped without --with-billable are not in it); `drift_results`
    is keyed "Kind/name". Returns corrected/failed/skipped/undeclared/total.
    """
    corrected = sum(1 for v in drift_results.values() if v is True)
    failed = sum(1 for v in drift_results.values() if v is False)
    skipped = sum(1 for v in drift_results.values() if v is None)
    undeclared = sum(1 for r in observed if not r.get("drift"))
    return {"corrected": corrected, "failed": failed, "skipped": skipped,
            "undeclared": undeclared, "total": len(observed)}


def drift_tally_consistent(t):
    """The four counts must add up to the total; anything else is a bug in the tally."""
    return t["corrected"] + t["failed"] + t["skipped"] + t["undeclared"] == t["total"]


# Machine-readable drift line. Why it exists: the exit code is the whole verdict of this
# script and it cannot tell "drift corrected" from "drift never tested" (SKIPPED and
# undeclared both pass, deliberately: a transport-level skip is not a drift failure). A
# shell caller such as upgrade_axis.sh would otherwise have to claim drift coverage from
# an exit code that does not carry it. One line, `GA_DRIFT k=N ...`, printed at the end of
# the observe phase; a caller greps `^GA_DRIFT ` and, if the line is ABSENT (the run died
# before the summary), must treat drift as NOT established.
def drift_line(t):
    return ("GA_DRIFT corrected=%(corrected)d failed=%(failed)d skipped=%(skipped)d "
            "undeclared=%(undeclared)d total=%(total)d" % t)


def parse_drift_line(line):
    """Inverse of drift_line, for the self-test (shell callers parse it with sed)."""
    parts = line.split()
    if not (parts and parts[0] == "GA_DRIFT"):
        raise ValueError(f"not a GA_DRIFT line: {line!r}")
    return {k: int(v) for k, v in (p.split("=", 1) for p in parts[1:])}


def delete_paths(root=None):
    """Map every shipped RestDefinition kind to how the controller can delete it upstream.

    A kind deletes through a native `delete` verb in spec.resource.verbsDescription OR through
    spec.resource.deleteApiRef (delegation to a RESTAction). BOTH are real delete paths:
    CloudServer declares no `delete` verb and is deleted only through deleteApiRef, because
    its delete must detach data volumes first. Reading verbsDescription alone would refuse a
    GA kind. Returns {kind: {"verb": bool, "ref": bool}}.
    """
    out = {}
    pattern = os.path.join(root or os.path.join(ROOT, "restdefinitions"), "**", "*.yaml")
    for f in sorted(glob.glob(pattern, recursive=True)):
        with open(f) as fh:
            for d in yaml.safe_load_all(fh):
                if not isinstance(d, dict) or d.get("kind") != "RestDefinition":
                    continue
                r = (d.get("spec") or {}).get("resource") or {}
                out[r.get("kind")] = {
                    "verb": any((v or {}).get("action") == "delete"
                                for v in r.get("verbsDescription") or []),
                    "ref": bool(r.get("deleteApiRef")),
                }
    return out


def undeletable(chain, flags, defs, chain_file):
    """Resources this run would CREATE whose kind has no upstream delete path.

    Nothing is returned under --existing (it observes, creates nothing), nor for a billable
    resource this run skips for want of --with-billable. A kind with no RestDefinition at all
    is returned too: its delete path cannot be shown, and the refusal is cheaper than a leak.
    """
    if "--existing" in flags:
        return []
    bad = []
    for res in chain["resources"]:
        if res.get("billable") and "--with-billable" not in flags:
            continue
        d = defs.get(res["kind"])
        if d is None:
            bad.append((res["kind"], res["name"], chain_file,
                        "no RestDefinition under restdefinitions/ declares this kind, so "
                        "its delete path cannot be shown"))
        elif not d["verb"] and not d["ref"]:
            bad.append((res["kind"], res["name"], chain_file,
                        "its RestDefinition has no `delete` in verbsDescription and no "
                        "deleteApiRef, so the controller cannot delete it upstream"))
    return bad


UNREAD_URL = "404 FROM A URL THIS RUN NEVER READ"
NO_SELF_URL = "NO UPSTREAM SELF URL"


def read_ok_before(url, tries=3):
    """True iff GET url returned HTTP 200 -- a URL seen to WORK, before it is deleted.

    A 404 is only evidence of deletion if the same URL answered 200 while the resource
    existed; from a URL we never saw work it is equally a wrong path, a wrong api-version
    or a project that does not exist. Retries only on a non-answer (code 0). Never raises.
    """
    try:
        for i in range(tries):
            code, _ = api("GET", url)
            if code == 200:
                return True
            if code != 0:
                return False
            if i + 1 < tries:
                time.sleep(5)
    except Exception:
        pass
    return False


def residue_404_excused(code, url, ids, names, readable_before):
    """(excused, text) for a non-200 residue read. Only a 404 on a collection that
    (a) hangs off a parent this chain deleted AND (b) answered 200 before teardown."""
    if code != 404:
        return False, f"returned HTTP {code}"
    if not any(rid and f"/{rid}" in url for n, rid in ids.items() if n in names):
        return False, "returned HTTP 404 (no deleted parent in the path)"
    if url not in readable_before:
        return False, ("returned HTTP 404 -- " + UNREAD_URL.lower() + ": it was not "
                       "read 200 before teardown, so this is not evidence of deletion "
                       "(wrong path / api-version / project fit it equally)")
    return True, "404 — parent deleted and this URL read 200 before teardown, " \
                 "nothing can remain under it"


# Statuses that say "this resource is absent": 404 Not Found and 410 Gone. Every other
# non-200 (403, 429, 5xx) is the server declining to say, and is not a confirmation.
GONE_CODES = (404, 410)


def verify_delete(kind, name, url, wait_timed_out, unconfirmed, unattributed,
                  seen_readable=None):
    """Prove one resource's DELETE against the API; append to the lists on failure.

    Never raises: a verification step must not be able to stop the teardown.
    """
    try:
        if not url:
            # This used to be a bare `return`: no entry, no line, so a resource whose
            # delete was never checked passed the run as if it had been. Its DELETE was
            # still attempted (it is in `created` before wait_ready), what is lost is
            # the VERIFICATION. Recorded, so teardown_rc_for sees it.
            # The cause is stated as the usual one, not asserted: self_urls is filled
            # only after wait_ready and wait_synced pass, so a resource that never got
            # there has no URL; a fixture declaring neither `self:` nor `drift:` would
            # land here too.
            print(f"    delete UNVERIFIED: {kind}/{name} has no upstream self URL, so "
                  f"its delete was not checked. Usually it never reached Ready/Synced "
                  f"(its self URL is resolved only after both), so it was still "
                  f"deleted as a CR but nothing proves the vendor resource is gone.",
                  file=sys.stderr)
            unconfirmed.append((kind, name, url,
                                NO_SELF_URL + ": its upstream self URL was never "
                                "resolved (it is resolved only after Ready and Synced "
                                "pass, so this resource most likely never reached them), "
                                "so its delete was NOT verified"))
            return
        deadline = time.time() + DELETE_VERIFY_SECONDS
        attempt, confirmed = 0, False
        zero_reads, http_reads = 0, 0     # what the loop actually observed
        while time.time() < deadline:
            attempt += 1
            code, gbody = api("GET", url)
            if code == 0:
                zero_reads += 1
            else:
                http_reads += 1
            if code in GONE_CODES and not seen_readable:
                # Gone, or never there, or the wrong URL: this run never saw the URL
                # answer 200, so the 404 is not evidence of anything. Unconfirmed.
                print(f"    delete UNPROVEN: {url} -> {code}, but this run never read "
                      f"that URL successfully before the delete — a {code} from a URL "
                      f"never seen to work is not evidence the resource was deleted "
                      f"(wrong path, api-version or project fit equally).",
                      file=sys.stderr)
                unconfirmed.append((kind, name, url,
                                    f"{UNREAD_URL}: nothing here shows the resource "
                                    f"existed at this URL, so its absence proves nothing"))
                confirmed = True
                break
            if code in GONE_CODES:
                after = (f" (after {attempt} checks)" if attempt > 1 else "")
                if wait_timed_out:
                    # Gone, but NOT attributable to this controller.
                    print(f"    delete UNATTRIBUTED: {url} -> {code}{after}, "
                          f"but `kubectl delete --wait` had already TIMED OUT "
                          f"— the finalizer was not released in time, so this "
                          f"404 does not prove the controller deleted it. "
                          f"Something removed it while we waited.",
                          file=sys.stderr)
                    unattributed.append((kind, name, url))
                else:
                    print(f"    delete verified: {url} -> {code}{after}")
                confirmed = True
                break
            # A TOMBSTONE counts as gone. security/Kmip answers GET with
            # 200 after a successful delete, carrying `status: Deleted` and
            # a `deletionDate` a live read does not have, while vanishing
            # from its own collection -- including with
            # includeDeleted=true. Demanding a 404 here would call that an
            # unconfirmed delete forever, which is the same mistake RDC
            # made upstream (oasgen#111). The resource is absent by the
            # API's own accounting; only the status code disagrees.
            if code == 200 and isinstance(gbody, dict):
                # `status` is a bare string on the security provider and
                # an object with `.state` elsewhere, so read both shapes.
                st = gbody.get("status")
                state = st if isinstance(st, str) else (
                    st.get("state") if isinstance(st, dict) else None)
                if isinstance(state, str) and state.lower() == "deleted":
                    print(f"    delete verified: {url} -> 200 tombstone "
                          f"(status={state}"
                          + (", deletionDate set"
                             if gbody.get("deletionDate") else "")
                          + ")"
                          + (f" after {attempt} checks" if attempt > 1
                             else ""))
                    confirmed = True
                    break
            if code == 0:            # transport blip: ask again
                time.sleep(15)
                continue
            if code != 200:
                # NOT a confirmation. Only GONE_CODES say "absent" (handled above); a
                # 403/429/5xx says nothing about the resource, so it is UNCONFIRMED and
                # must reach the exit code, not just this log line.
                print(f"    delete UNVERIFIED: {url} -> HTTP {code}",
                      file=sys.stderr)
                unconfirmed.append((kind, name, url,
                                    f"the delete check got HTTP {code}, which says "
                                    f"nothing about whether the resource exists — "
                                    f"it was NOT verified"))
                confirmed = True       # the loop is done; the failure is recorded above
                break
            time.sleep(15)
        if not confirmed:
            mins = DELETE_VERIFY_SECONDS / 60
            # Say what the CR is actually doing rather than assuming it
            # went. This line used to read "the CR is gone but the
            # resource is not" without ever checking, and on Image it was
            # simply false: the CR was still there, Terminating, with its
            # finalizer held -- which is the OPPOSITE failure (a wedged
            # finalizer, not a silent orphan) and wants the opposite fix.
            # An unverified claim in a teardown report is worse than no
            # claim: this is the output someone reads at 2am.
            cr = kubectl("get", f"{kind}.{GROUP}", name, "-n", NS, "-o",
                         "jsonpath={.metadata.deletionTimestamp}|"
                         "{.metadata.finalizers}")
            cr_err = (cr.stderr or "")
            if cr.returncode != 0 and ("NotFound" in cr_err or "not found" in cr_err):
                crstate = "the CR is gone — the resource is ORPHANED"
            elif cr.returncode != 0:
                # kubectl exits non-zero for an unreachable server, a wrong context, an
                # RBAC denial, an unregistered CRD or a missing namespace, not only for
                # NotFound. Only a genuine NotFound may claim ORPHANED; anything else
                # is an instrument that did not run, and asserts neither orphaned nor
                # wedged.
                first = (cr_err.strip().splitlines() or ["(no stderr)"])[0][:200]
                crstate = (f"could not read the CR (kubectl exit {cr.returncode}: "
                           f"{first}) — its state is UNKNOWN, neither orphaned nor wedged")
            else:
                ts, _, fin = (cr.stdout or "").partition("|")
                crstate = (f"the CR is STILL PRESENT, deletionTimestamp="
                           f"{ts or '(none)'} finalizers={fin or '[]'} "
                           f"— it is wedged, not orphaned")
            if http_reads == 0:
                seen = (f"the API never answered ({zero_reads} transport failures, no "
                        f"HTTP status read) — the resource's state is UNKNOWN; this is "
                        f"not evidence that it still exists")
            else:
                seen = "still reads 200"
            print(f"    DELETE NOT CONFIRMED after {mins:.0f} min: {url} "
                  f"{seen} — {crstate}", file=sys.stderr)
            unconfirmed.append((kind, name, url, crstate))
    except Exception as e:                      # never block the teardown
        # An errored check is an UNVERIFIED resource, not an absent one: it must feed
        # teardown_rc, or a run where every check raises returns 0 having verified
        # nothing, with billable resources on the account.
        print(f"    delete check errored for {kind}/{name}: {e}", file=sys.stderr)
        unconfirmed.append((kind, name, url,
                            f"the delete check itself raised {type(e).__name__}: {e} "
                            f"— the resource was NOT verified"))


def teardown_one(kind, name, url, readable_before, unconfirmed, unattributed):
    """Delete one CR and prove its upstream resource gone. May raise; teardown_all is
    what makes a raise from here unable to stop the deletions that follow."""
    r = kubectl("delete", f"{kind}.{GROUP}", name, "-n", NS,
                "--wait=true", f"--timeout={TIMEOUT}s")
    out = (r.stdout + r.stderr).strip().splitlines()
    print("   ", out[-1][:160] if out else "(no output)")
    # Did the CONTROLLER release the finalizer within the timeout? If
    # `kubectl delete --wait` timed out, it did not -- and a later 404 then
    # proves only that the resource is GONE, not that this controller
    # removed it. Tonight that distinction was the entire finding: the
    # delegated delete sent nothing across 23 attempts, I removed the server
    # by hand to stop it billing, the verify loop saw 404 on its 7th check,
    # and the run printed "delete verified" and exited 0. The harness
    # recorded the defect it had just produced as a success.
    wait_timed_out = "timed out waiting for the condition" in (
        r.stdout + r.stderr)

    # Prove the DELETE individually, here, while this resource's parent is
    # still alive. The residue check at the end cannot do it: by then the
    # parent is gone too, and a child that vanished with its parent is
    # indistinguishable from one the controller actually deleted. That
    # distinction is the whole difference between "delete proven" and
    # "delete assumed" for every resource that hangs off another.
    #
    # Wrapped, and deliberately so: the first version of this check raised
    # on a bad path expansion and ABORTED THE REST OF THE TEARDOWN, leaving
    # a live Dbaas billing. A verification step must never be able to stop
    # the deletions it is verifying -- the whole point of this block is to
    # report, and a reporter that can halt the cleanup is worse than no
    # reporter at all.
    verify_delete(kind, name, url, wait_timed_out,
                  unconfirmed, unattributed,
                  seen_readable=url in readable_before)


def teardown_all(created, self_urls, readable_before, unconfirmed, unattributed):
    """Delete every created CR, reverse dependency order; return a deferred exception.

    NOTHING raised by one resource's teardown may stop the next resource's: this is the
    only thing standing between a failed step and a billable resource left running. So
    the catch is BaseException, not Exception -- the first version caught Exception and
    a SystemExit from token() (a failed credential read) walked straight through it, then
    BrokenPipeError the same way. Every failure becomes an `unconfirmed` entry, which is
    the inventory of what was NOT proven deleted and reaches the exit code through
    teardown_rc_for.

    A control-flow exception (SystemExit, KeyboardInterrupt) is not swallowed: the first
    one is RETURNED so the caller re-raises it once the whole teardown, the inventory
    and the Secret cleanup are done. An operator interrupt therefore still ends the run;
    it just cannot end it before the deletes it was asked to survive.
    """
    deferred = None
    for kind, name in reversed(created):
        print(f"--- deleting {kind}/{name}")
        url = self_urls.get(name)
        try:
            teardown_one(kind, name, url, readable_before, unconfirmed, unattributed)
        except BaseException as e:
            print(f"    teardown of {kind}/{name} raised {type(e).__name__}: {e} -- "
                  f"continuing with the remaining resources", file=sys.stderr)
            unconfirmed.append((kind, name, url,
                                f"its teardown raised {type(e).__name__}: {e} — the "
                                f"delete was NOT confirmed and the resource may still "
                                f"be running"))
            if not isinstance(e, Exception) and deferred is None:
                deferred = e
    return deferred


def ignore_signals_for_teardown():
    """Replace the raise-on-signal handler with one that only RECORDS; return the list.

    main()'s handler turns the first SIGTERM/SIGINT/SIGHUP into the KeyboardInterrupt
    that makes the `finally:` teardown run. A second signal arriving inside that block
    would raise again and abandon the remaining deletions, so the teardown installs this
    first. It must not print (a print inside a handler can re-enter the stream the
    interrupted print was using); the caller reports the recorded signals afterwards.
    """
    got = []

    def _record(signum, frame):
        got.append(signum)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _record)
        except Exception:
            pass
    return got


def flag_residue(problems, message):
    """The ONLY way to say "resources may remain": prints it AND records it.

    teardown_rc_for takes `problems` as a required argument, so a residue warning
    printed through here cannot fail to reach the exit code. A bare print of
    "resources may remain" is what this replaces: it set nothing, and a run could list
    a live billable id on every attempt and exit 0.
    """
    print(f"    WARNING: {message}", file=sys.stderr)
    problems.append(message)


RESIDUE_PAGE_LIMIT = 100   # a REQUEST, not a belief about the vendor's page size
RESIDUE_MAX_PAGES = 100


def read_collection(url):
    """Read every item of a paginated Aruba collection, or say why that is not known.

    Returns (code, items, problem). `problem` is None only when the listing is PROVEN
    complete; otherwise it says why it is not, and `items` holds whatever was read (a
    partial listing can still reveal a leftover, it just cannot prove there is none).

    The vendored OAS declares `limit`/`offset` on the collection GETs but a DEFAULT for
    `limit` on none of them, so the vendor's page size is a runtime fact the documents do
    not contain. Nothing here assumes one: an explicit `limit` is sent, and completeness
    is judged from the envelope's `total` against what was actually received, paging by
    `offset` while short. Without a `total` (1 of 13 documents omits it) the end is
    proven only by an EMPTY page, never by a short one -- the server may cap below our
    `limit`. A page that makes no progress, or that contradicts `total`, is a problem,
    not an empty page.
    """
    sep = "&" if "?" in url else "?"
    items, seen, offset = [], set(), 0
    for _ in range(RESIDUE_MAX_PAGES):
        code, body = api("GET", f"{url}{sep}limit={RESIDUE_PAGE_LIMIT}&offset={offset}")
        if code != 200 or not isinstance(body, dict):
            if offset == 0:
                return code, None, None          # caller's unreadable/404 handling
            return 200, items, f"page at offset {offset} could not be read (HTTP {code})"
        page = _collection_items(body)
        if page is None:
            return 200, items, (f"page at offset {offset} has no recognised list "
                                f"envelope -- cannot tell empty from unreadable")
        total = body.get("total")
        if total is not None and (isinstance(total, bool) or not isinstance(total, int)
                                  or total < 0):
            return 200, items + page, f"declared total {total!r} is not a count"
        keys = [json.dumps(i, sort_keys=True, default=str) if not isinstance(i, dict)
                else (i.get("metadata") or {}).get("id") or i.get("id")
                or json.dumps(i, sort_keys=True, default=str) for i in page]
        fresh = [(i, k) for i, k in zip(page, keys) if k not in seen]
        items += [i for i, _ in fresh]
        seen.update(k for _, k in fresh)
        if page and not fresh:
            return 200, items, (f"page at offset {offset} repeated items already read "
                                f"-- offset is not being honoured")
        if total is not None and len(items) >= total:
            return 200, items, None
        if not page:
            if total is not None:
                return 200, items, (f"declared total {total} but only {len(items)} "
                                    f"item(s) are retrievable")
            return 200, items, None              # empty page, no total: end proven
        offset += len(page)
    return 200, items, f"still paging after {RESIDUE_MAX_PAGES} pages"


def residue_check(endpoints, variables, ids, created, readable_before, problems,
                  attempts=6, pause=20):
    """Poll the residue endpoints; return the last `left` list. Anything short of a
    clean, fully-read listing is recorded in `problems` via flag_residue.

    Retries on a failed read as well as on leftovers: a transport blip on attempt 1
    used to leave `left` empty, print "NOT a clean bill" and break with no second look.
    """
    names = {n for _, n in created}
    created_ids = {ids[n] for _, n in created if ids.get(n)}
    nameless = {n for _, n in created if not ids.get(n)}
    left = []
    for attempt in range(1, attempts + 1):
        left = []
        unverified = False        # per attempt: a later clean pass supersedes a blip
        for ep in endpoints:
            url = expand(ep, variables, ids)
            code, vals, why_not_complete = read_collection(url)
            if code != 200 or vals is None:
                # An endpoint that cannot be read proves nothing; counting it as zero
                # leftovers turns a dead token or a typo'd path into a clean bill for
                # billable resources that are still running. One exception: a 404 on a
                # CHILD collection whose parent this chain just deleted, and only if
                # this exact URL answered 200 before teardown (readable_before).
                parent_gone, why = residue_404_excused(
                    code, url, ids, names, readable_before)
                if parent_gone:
                    print(f"    {url}: {why}")
                else:
                    print(f"    UNVERIFIED: {url} {why}", file=sys.stderr)
                    unverified = True
                continue
            if why_not_complete:
                # Unreadable, short of the declared total, or inconsistent: NOT empty.
                print(f"    UNVERIFIED: {url} {why_not_complete}", file=sys.stderr)
                unverified = True
            for v in vals:
                md = v.get("metadata") or {}
                vid = md.get("id") or v.get("id")
                vname = md.get("name") or v.get("name")
                if vid and vid in created_ids:
                    left.append(v)
                    print(f"    leftover: {vname} id={vid}")
                elif vname in nameless:
                    left.append(v)
                    print(f"    leftover (id never recorded): {vname}")
        print(f"    attempt {attempt}: leftovers = {len(left)}")
        if not left and not unverified:
            print("    clean")
            return left
        if attempt == attempts:
            if left:
                flag_residue(problems, f"{len(left)} resource(s) may remain after "
                             f"{attempts} residue attempts — check the Aruba console")
            if unverified:
                flag_residue(problems, "at least one residue endpoint could not be "
                             "read on the last attempt — NOT a clean bill")
            return left
        time.sleep(pause)
    return left


def drop_secrets(secrets_created, problems):
    """Delete the chain's credential Secrets; return how many were confirmed removed.

    Idempotent, and the retry is real: a name leaves `secrets_created` only once its
    delete SUCCEEDED, so a failed delete is still there when the atexit call runs this
    again. The count is of Secrets confirmed removed, not attempted (`--ignore-not-found`
    makes an already-absent Secret rc 0, which is a removal). A Secret that could not be
    removed is recorded via flag_residue so it reaches the exit code. Only the Secret's
    NAME and kubectl's exit code are ever printed, never its contents.
    """
    n = 0
    for sname in list(secrets_created):
        try:
            r = kubectl("delete", "secret", sname, "-n", NS, "--ignore-not-found")
            rc = r.returncode
        except Exception:                 # kubectl missing, etc.: not removed
            rc = None
        if rc == 0:
            secrets_created.remove(sname)
            n += 1
        else:
            # State the condition, disclaim what it does not establish. This used
            # to assert "is still in the cluster": a non-zero exit does not show
            # presence (the delete may have landed before an unrelated error, or
            # another actor removed it), and rc None (kubectl never ran) shows
            # nothing about the Secret at all. Still flagged, so it still fails the
            # run: an unknown-state credential Secret is not a pass.
            check = f"kubectl get secret {sname} -n {NS}"
            if rc is None:
                flag_residue(problems,
                             f"chain Secret {sname}: kubectl did NOT run, so its state is "
                             f"UNKNOWN (nothing was measured about it). It may hold "
                             f"credentials: once kubectl works, check by hand with "
                             f"`{check}` and delete it if present")
            else:
                flag_residue(problems,
                             f"chain Secret {sname}: kubectl delete exited {rc}, so its "
                             f"removal is NOT established (this is not evidence that it is "
                             f"still present: the delete may have taken effect before the "
                             f"error). It may hold credentials: check by hand with "
                             f"`{check}` and delete it if present")
    if n:
        print(f"    removed {n} chain Secret(s)")
    return n


def teardown_rc_for(unconfirmed, unattributed, residue_problems):
    # All three are required, with no default: a new failure channel must be wired in
    # here or it cannot be passed at all.
    return 1 if (unconfirmed or unattributed or residue_problems) else 0


def self_test():
    """Offline controls for the field-reading helpers and the adopt functions.

    Each arm is a control that FAILS if the unreadable-field fix is reverted. The number of
    arms run is asserted, so a self-test that silently skips arms cannot report success.
    """
    EXPECTED_ARMS = 64
    results = []

    def arm(name, fn):
        try:
            fn()
            ok, why = True, ""
        except AssertionError as e:
            ok, why = False, str(e)
        except Exception as e:  # an arm that dies is a failed arm, never a skipped one
            ok, why = False, f"{type(e).__name__}: {e}"
        results.append(ok)
        print("    %s  %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else f"\n          {why}"))

    def raises(exc, fn, needle=None):
        try:
            fn()
        except exc as e:
            if exc is RuntimeError and isinstance(e, InstrumentError):
                raise AssertionError(f"raised InstrumentError, expected the finding: {e}")
            assert needle is None or needle in str(e), f"wrong message: {e}"
            return
        raise AssertionError(f"{exc.__name__} was not raised")

    # Stub the three things the adopt functions reach for: the network, the clock, sleep.
    real_api, real_sleep = globals()["api"], time.sleep
    state = {"post": (201, {}), "get": (200, {"values": []})}

    def fake_api(method, path, body=None, _retried=False):
        return state["post"] if method == "POST" else state["get"]

    ad = {"path": "/c", "body": {}, "matchValue": "web-1"}
    items = [{"metadata": {"id": "A", "name": "web-1"}},
             {"metadata": {"id": "B", "name": "web-2"}}]

    def precreate(idp="metadata.id", match="metadata.name", listing=None, post=None):
        state["post"] = post or (201, {})
        state["get"] = (200, {"values": items if listing is None else listing})
        return adopt_precreate({"adopt": dict(ad, idPath=idp, match=match)}, {}, {}, "K", "n")

    print("  self-test (no cluster, no network): does the field read DISCRIMINATE?")
    globals()["api"], time.sleep = fake_api, lambda *_: None
    try:
        def wrong_path():
            raises(InstrumentError, lambda: select_by_field(items, "metadata.nmae", "web-1", "t"))
            raises(InstrumentError, lambda: precreate(match="metadata.nmae"))

        def wrong_idp():
            # Found by name, id unreadable: must be InstrumentError, not "None", not ADOPTION FAILED.
            raises(InstrumentError, lambda: precreate(idp="metadata.nope"))
            raises(InstrumentError, lambda: precreate(idp="metadata.nope",
                                                      post=(201, {"metadata": {"name": "web-1"}})))
            raises(InstrumentError, lambda: adopt_assert("K", "n", "A", None, "/c",
                                                         "metadata.nope", "metadata.name",
                                                         "web-1", ad))

        def type_tolerant():
            got = select_by_field([{"v": 123}], "v", "123", "t")
            assert got == [{"v": 123}], f"123 did not match '123': {got}"
            assert field_matches({"v": 123}, "v", "123") is True

        def genuine_nonmatch():
            got = select_by_field(items, "metadata.name", "nope", "t")
            assert got == [], f"expected empty, got {got}"
            assert field_matches(items[0], "metadata.name", "nope") is False

        def genuine_duplicate():
            dup = items + [{"metadata": {"id": "C", "name": "web-1"}}]
            state["get"] = (200, {"values": dup})
            raises(RuntimeError, lambda: adopt_assert("K", "n", "A", "A", "/c", "metadata.id",
                                                      "metadata.name", "web-1", ad),
                   "DUPLICATE CREATED: 2 resources")

        def dirty_fixture():
            dup = items + [{"metadata": {"id": "C", "name": "web-1"}}]
            raises(RuntimeError, lambda: precreate(listing=dup), "fixture is dirty")

        def mixed():
            mixed_items = [{"metadata": {"name": "web-1", "id": "A"}}, {"other": 1},
                           {"metadata": {"name": None}}, {"metadata": {"name": "web-2"}}]
            got = select_by_field(mixed_items, "metadata.name", "web-1", "t")
            assert got == [mixed_items[0]], f"readable items not returned: {got}"

        def empty():
            assert select_by_field([], "metadata.name", "x", "t") == []
            assert select_by_field(None, "metadata.name", "x", "t") == []

        def happy_path():
            pre, *_ = precreate()
            assert pre == "A", f"pre-create did not find the id: {pre!r}"
            state["get"] = (200, {"values": items})
            adopt_assert("K", "n", "A", pre, "/c", "metadata.id", "metadata.name", "web-1", ad)

        def unreadable_collection_not_established():
            # Was a stderr WARNING and a normal return: adoption read as fully verified.
            for got in ((500, None), (200, {"total": 1}), (403, "denied"), (0, None)):
                state["get"] = got
                try:
                    adopt_assert("K", "n", "A", "A", "/c", "metadata.id",
                                 "metadata.name", "web-1", ad)
                except InstrumentError as e:
                    assert "no-duplicate claim" in str(e) and "NOT established" in str(e), e
                    assert f"returned {got[0]}" in str(e), e
                else:
                    raise AssertionError(f"{got}: adopt_assert returned normally")

        def tally_all_four():
            obs = [{"kind": "A", "name": "a", "drift": "/x"}, {"kind": "B", "name": "b", "drift": "/x"},
                   {"kind": "C", "name": "c", "drift": "/x"}, {"kind": "D", "name": "d", "drift": "/x"},
                   {"kind": "E", "name": "e"}, {"kind": "F", "name": "f"}]
            res = {"A/a": True, "B/b": True, "C/c": False, "D/d": None}
            t = drift_tally(obs, res)
            want = {"corrected": 2, "failed": 1, "skipped": 1, "undeclared": 2, "total": 6}
            assert t == want, f"{t} != {want}"

        def tally_empty():
            t = drift_tally([], {})
            assert t["corrected"] == 0 and t["total"] == 0, f"empty reported corrected: {t}"

        def tally_single_none():
            t = drift_tally([{"kind": "A", "name": "a", "drift": "/x"}], {"A/a": None})
            assert t["corrected"] == 0 and t["skipped"] == 1, f"None counted as corrected: {t}"

        def tally_single_true():
            t = drift_tally([{"kind": "A", "name": "a", "drift": "/x"}], {"A/a": True})
            assert t["corrected"] == 1 and t["skipped"] == t["failed"] == t["undeclared"] == 0, t

        def tally_consistency():
            good = {"corrected": 1, "failed": 1, "skipped": 1, "undeclared": 1, "total": 4}
            assert drift_tally_consistent(good), "a consistent tally was rejected"
            bad = dict(good, total=5)  # planted inconsistency
            assert not drift_tally_consistent(bad), "planted inconsistency was NOT caught"

        def line_roundtrip():
            t = {"corrected": 5, "failed": 0, "skipped": 2, "undeclared": 3, "total": 10}
            line = drift_line(t)
            assert line == "GA_DRIFT corrected=5 failed=0 skipped=2 undeclared=3 total=10", line
            assert parse_drift_line(line) == t, "line did not parse back to the same counts"

        def poll_with(get, timeout, ticks):
            """Run _await_tags_cleared with api/time stubbed; time advances 100s per call."""
            g = globals(); old = (g["api"], g["DRIFT_TIMEOUT"], time.time)
            clock = {"t": 0.0}
            def fake_time():
                clock["t"] += 100.0 if ticks else 0.0
                return clock["t"]
            g["api"], g["DRIFT_TIMEOUT"], time.time = (lambda m, u, b=None: get()), timeout, fake_time
            try:
                return _await_tags_cleared("K", "n", "/u")
            finally:
                g["api"], g["DRIFT_TIMEOUT"], time.time = old

        def poll_never_runs():
            assert poll_with(lambda: (200, {}), 0, False) is None, "timeout=0 did not return None"

        def poll_all_non200():
            assert poll_with(lambda: (401, None), 250, True) is None, "non-200 did not return None"

        def poll_still_drifted():
            import io, contextlib
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                r = poll_with(lambda: (200, {"metadata": {"tags": ["drifted-by-hand"]}}), 250, True)
            assert r is False, f"a real read of drifted tags returned {r!r}"
            assert "drifted-by-hand" in err.getvalue(), f"message lost the tags: {err.getvalue()!r}"

        def settle_with(seq, timeout=100):
            """Run the real wait_settled with api/clock/sleep stubbed; time +30s per call.
            `seq` is consumed, last entry repeats. -> (result, stdout, stderr, polls)."""
            import io, contextlib
            g = globals(); old = (g["api"], time.time, time.sleep)
            clock, polls, q = {"t": 0.0}, {"n": 0}, list(seq)
            def fake_time():
                clock["t"] += 30.0
                return clock["t"]
            def fake_api(m, u, b=None):
                polls["n"] += 1
                if polls["n"] > 50:
                    raise AssertionError("wait_settled did not terminate (50 polls)")
                return q.pop(0) if len(q) > 1 else q[0]
            g["api"], time.time, time.sleep = fake_api, fake_time, (lambda s: None)
            out, err = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    r = wait_settled("/x/y", timeout)
            finally:
                g["api"], time.time, time.sleep = old
            return r, out.getvalue(), err.getvalue(), polls["n"]

        def settle_persistent_blip_terminates():
            # Used to loop forever: `continue` on code 0 skipped the only deadline check.
            r, out, err, n = settle_with([(0, None)])
            assert r == (0, None), f"never-readable returned {r!r}"
            assert "never got a successful read" in err and "NOT MEASURED" in err, err
            assert "(unreachable)" in out, out

        def settle_blip_then_recovers():
            r, out, err, n = settle_with([(0, None), (0, None), (200, {"status": {"state": "Active"}})],
                                          timeout=1000)
            assert r[0] == 200 and r[1]["status"]["state"] == "Active", r
            assert "(unreachable)" in out and "-> Active" in out, out
            assert err == "", err

        def settle_busy_then_blips_keeps_last_read():
            r, out, err, n = settle_with([(200, {"status": {"state": "Updating"}}), (0, None)])
            assert r[0] == 200 and r[1]["status"]["state"] == "Updating", r
            assert "still Updating" in err, err
            assert "never got a successful read" not in err, err

        def settle_non200_returns_immediately():
            r, out, err, n = settle_with([(404, None)])
            assert r == (404, None) and n == 1, (r, n)

        def explicit_with(gets):
            """Run the real _drift_explicit; PUT always 200, GETs consumed from `gets`
            (the last entry repeats). Returns (result, stdout, stderr). time advances
            100s per time.time() call so the 250s poll window ends after ~3 polls."""
            import io, contextlib
            g = globals(); old = {k: g[k] for k in ("api", "kubectl", "update_method", "DRIFT_TIMEOUT")}
            old_time, seq, clock = time.time, list(gets), {"t": 0.0}
            def fake_time():
                clock["t"] += 100.0
                return clock["t"]
            def fake_api(m, u, b=None):
                if m != "GET":
                    return 200, {}
                return seq.pop(0) if len(seq) > 1 else seq[0]
            g["api"], g["kubectl"] = fake_api, lambda *a, **k: None
            g["update_method"], g["DRIFT_TIMEOUT"], time.time = (lambda u: "PUT"), 250, fake_time
            out, err = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    r = _drift_explicit("K", "n", "/u", {"x": 1}, {"path": "f", "equals": "orig"})
            finally:
                g.update(old); time.time = old_time
            return r, out.getvalue(), err.getvalue()
        _ORIG, _DRIFTED = (200, {"f": "orig"}), (200, {"f": "drifted"})

        def explicit_confirm_unreadable():
            # Every confirm read fails. Used to fall through and then print CORRECTED
            # once a poll read the untouched original.
            r, out, err = explicit_with([(500, None)])
            assert r is None, f"an unconfirmable injection returned {r!r}"
            assert "DRIFT CORRECTED" not in out, out
            assert "could not be read back" in err, err

        def explicit_confirm_non_dict():
            r, out, err = explicit_with([(200, "oops")])
            assert r is None and "DRIFT CORRECTED" not in out, (r, out)
            assert "could not be read back" in err, err

        def explicit_confirm_ignored_write():
            r, out, err = explicit_with([_ORIG])
            assert r is None, f"an ignored write returned {r!r}"
            assert "ignored the write" in err and "could not be read back" not in err, err

        def explicit_confirm_retries():
            # CONTROL for the two above: a transient 429 then the drifted value then the
            # original must still run to a real True, so the strictness costs no coverage.
            r, out, err = explicit_with([(429, None), _DRIFTED, _ORIG])
            assert r is True, (r, out, err)
            assert "CONFIRMED present upstream" in out and "DRIFT CORRECTED" in out, out

        def explicit_poll_unread():
            # Confirmed, then every poll GET fails: not measured, not a controller failure.
            r, out, err = explicit_with([_DRIFTED, (500, None)])
            assert r is None, f"a window with no successful read returned {r!r}"
            assert "NOT MEASURED" in err and "DRIFT NOT CORRECTED" not in err, err

        def explicit_poll_still_drifted():
            r, out, err = explicit_with([_DRIFTED])
            assert r is False, f"a real read of the drifted value returned {r!r}"
            assert "DRIFT NOT CORRECTED" in err and "'drifted'" in err, err

        def _chain(*kinds, billable=False):
            return {"name": "t", "resources": [dict(kind=k, name=k.lower(), billable=billable)
                                               for k in kinds]}
        real_defs = delete_paths()

        def deletable_verb():
            assert real_defs["Vpc"]["verb"], "fixture assumption: Vpc has a delete verb"
            assert undeletable(_chain("Vpc"), set(), real_defs, "c.yaml") == []

        def cloudserver_deleteapiref_no_delete_verb_not_refused():
            cs = real_defs["CloudServer"]
            assert not cs["verb"] and cs["ref"], f"real CloudServer shape changed: {cs}"
            assert undeletable(_chain("CloudServer"), set(), real_defs, "c.yaml") == [], \
                "CloudServer (deleteApiRef, no delete verb) was refused"

        def hpc_refused():
            r = undeletable(_chain("Hpc"), set(), real_defs, "tests/ga/chains/x.yaml")
            assert len(r) == 1 and r[0][0] == "Hpc" and r[0][2] == "tests/ga/chains/x.yaml", r
            assert "no `delete`" in r[0][3] and "deleteApiRef" in r[0][3], r[0][3]

        def loadbalancer_refused():
            r = undeletable(_chain("LoadBalancer"), set(), real_defs, "c.yaml")
            assert [x[0] for x in r] == ["LoadBalancer"], r

        def existing_not_refused():
            assert undeletable(_chain("Hpc", "LoadBalancer"), {"--existing"}, real_defs,
                               "c.yaml") == []

        def skipped_billable_not_refused():
            assert undeletable(_chain("Hpc", billable=True), set(), real_defs, "c.yaml") == []
            assert undeletable(_chain("Hpc", billable=True), {"--with-billable"}, real_defs,
                               "c.yaml") != []

        def refusal_before_any_create():
            # FIXTURE: a temp chain file (Vpc then Hpc). Drives the real main() with api and
            # kubectl stubbed to RECORD; the refusal must come with zero kubectl calls and no
            # POST, i.e. before the Configuration preflight and before any create.
            import tempfile
            calls = []
            real_k, real_a, real_argv = globals()["kubectl"], globals()["api"], sys.argv
            globals()["kubectl"] = lambda *a, **k: calls.append(("kubectl", a)) or (_ for _ in ()).throw(AssertionError("kubectl called"))
            globals()["api"] = lambda m, p, body=None, _retried=False: (calls.append((m, p)) or (200, {}))
            with tempfile.TemporaryDirectory() as td:
                cf = os.path.join(td, "undeletable.yaml")
                with open(cf, "w") as fh:
                    yaml.safe_dump({"name": "t", "resources": [
                        {"kind": "Vpc", "name": "v"}, {"kind": "Hpc", "name": "h"}]}, fh)
                sys.argv = ["ga_chain.py", cf]
                try:
                    try:
                        main()
                    except SystemExit as e:
                        msg = str(e)
                    else:
                        raise AssertionError("main() did not refuse")
                finally:
                    globals()["kubectl"], globals()["api"], sys.argv = real_k, real_a, real_argv
            assert "Hpc/h" in msg and cf in msg and "cannot delete it upstream" in msg, msg
            assert "Vpc/v" not in msg, "a deletable kind was named in the refusal"
            assert all(c[0] != "POST" and c[0] != "kubectl" for c in calls), calls

        def _verify(api_fn, kubectl_fn, wait_timed_out=False, seen_readable=True, url="/x/v"):
            # FIXTURE: verify_delete with api/kubectl stubbed and a fake clock that
            # only time.sleep advances (15s per poll, 60s budget -> 4 polls).
            import contextlib, io, types
            clock = [1000.0]
            real_t, real_s, real_k, real_a = (time.time, time.sleep, globals()["kubectl"],
                                              globals()["api"])
            real_dvs = globals()["DELETE_VERIFY_SECONDS"]
            time.time = lambda: clock[0]
            time.sleep = lambda n: clock.__setitem__(0, clock[0] + n)
            globals()["kubectl"], globals()["api"] = kubectl_fn, api_fn
            globals()["DELETE_VERIFY_SECONDS"] = 60
            unc, una, out, err = [], [], io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    verify_delete("Vpc", "v", url, wait_timed_out, unc, una,
                                  seen_readable=seen_readable)
            finally:
                time.time, time.sleep = real_t, real_s
                globals()["kubectl"], globals()["api"] = real_k, real_a
                globals()["DELETE_VERIFY_SECONDS"] = real_dvs
            return unc, una, out.getvalue(), err.getvalue()

        def _k(rc, stdout="", stderr=""):
            import types
            return lambda *a, **k: types.SimpleNamespace(returncode=rc, stdout=stdout,
                                                         stderr=stderr)

        def check_raises_is_unconfirmed():
            def boom(m, u, body=None, _retried=False):
                raise ValueError("kaboom")
            unc, una, out, err = _verify(boom, _k(0))
            assert len(unc) == 1 and unc[0][0] == "Vpc", unc
            assert "raised ValueError: kaboom" in unc[0][3], unc
            assert teardown_rc_for(unc, una, []) == 1, "an errored check passed the run"

        def no_self_url_is_unconfirmed():
            # Was a bare `return`: nothing appended, nothing printed, rc 0. A resource that
            # failed wait_ready/wait_synced has no self_urls entry and landed here.
            calls = []
            def spy(m, u, body=None, _retried=False):
                calls.append(u)
                return (404, None)
            for missing in (None, ""):
                unc, una, out, err = _verify(spy, _k(0), url=missing)
                assert len(unc) == 1 and unc[0][:2] == ("Vpc", "v"), unc
                assert unc[0][3].startswith(NO_SELF_URL), unc
                assert "never resolved" in unc[0][3] and "NOT verified" in unc[0][3], unc
                # the cause is hedged ("most likely"), never asserted as fact
                assert "most likely" in unc[0][3], unc
                assert "delete UNVERIFIED" in err and "no upstream self URL" in err, err
                assert teardown_rc_for(unc, una, []) == 1, "an unchecked delete passed the run"
            assert calls == [], f"probed the API with no URL: {calls}"

        def all_zero_says_unknown():
            unc, una, out, err = _verify(lambda m, u, body=None, _retried=False: (0, None),
                                         _k(1, stderr="connection refused"))
            assert "still reads 200" not in err, err
            assert "UNKNOWN" in err and "4 transport failures" in err, err
            assert len(unc) == 1 and teardown_rc_for(unc, una, []) == 1

        def nontombstone_200_says_still_reads():
            unc, una, out, err = _verify(
                lambda m, u, body=None, _retried=False: (200, {"status": {"state": "Active"}}),
                _k(0, stdout="|[x]"))
            assert "still reads 200" in err and "wedged, not orphaned" in err, err
            assert len(unc) == 1

        def notfound_claims_orphaned():
            unc, una, out, err = _verify(
                lambda m, u, body=None, _retried=False: (200, {}),
                _k(1, stderr='Error from server (NotFound): vpcs.x "v" not found'))
            assert "ORPHANED" in err and "ORPHANED" in unc[0][3], err

        def connrefused_does_not_claim_orphaned():
            unc, una, out, err = _verify(
                lambda m, u, body=None, _retried=False: (200, {}),
                _k(1, stderr="The connection to the server 1.2.3.4 was refused\nmore"))
            assert "ORPHANED" not in err and "wedged" not in err.replace(
                "neither orphaned nor wedged", ""), err
            assert "could not read the CR" in err and "refused" in err, err
            assert "more" not in err, "only the first stderr line should be quoted"

        def happy_paths_unchanged():
            unc, una, out, err = _verify(
                lambda m, u, body=None, _retried=False: (200, {"status": "Deleted"}), _k(0))
            assert unc == [] and una == [] and "delete verified" in out and "tombstone" in out
            assert teardown_rc_for(unc, una, []) == 0
            unc, una, out, err = _verify(lambda m, u, body=None, _retried=False: (404, None),
                                         _k(0))
            assert unc == [] and "delete verified" in out, out
            # (a 500 used to be asserted here as `unc == []`; that pinned the defect,
            # and is now asserted correctly in non_gone_status_is_unconfirmed.)

        def drop_secrets_failed_delete_is_kept_and_fails_the_run():
            import contextlib, io, types
            real_k = globals()["kubectl"]
            def run(rcs):
                globals()["kubectl"] = lambda *a, **k: types.SimpleNamespace(
                    returncode=rcs[a[2]], stdout="", stderr="SECRETBODY")
                names, problems = list(rcs), []
                out, err = io.StringIO(), io.StringIO()
                try:
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        n = drop_secrets(names, problems)
                finally:
                    globals()["kubectl"] = real_k
                return n, names, problems, out.getvalue(), err.getvalue()
            n, names, problems, out, err = run({"a": 0, "b": 1})
            assert n == 1 and names == ["b"], (n, names)
            assert "removed 1 chain Secret" in out and len(problems) == 1, (out, problems)
            assert "SECRETBODY" not in out + err + "".join(problems)
            assert teardown_rc_for([], [], problems) == 1, "a surviving Secret passed"
            # Message-level (these asserted only the return value / count before):
            # the ran-and-failed message names the exit code and the Secret, disclaims
            # presence, and says to check by hand; it must not claim presence.
            m = problems[0]
            assert "b" in m and "exited 1" in m and "NOT established" in m, m
            assert "check by hand" in m and "kubectl get secret b -n" in m, m
            assert "is still in the cluster" not in m and "still present:" in m
            assert "did NOT run" not in m, "ran-and-failed collapsed into never-ran"
            # never-ran: kubectl raises -> rc None. State unknown, distinct wording,
            # same severity (flagged, exit 1, name kept for the retry).
            def _boom(*a, **k):
                raise FileNotFoundError("kubectl")
            globals()["kubectl"] = _boom
            nn, np_ = ["c"], []
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    assert drop_secrets(nn, np_) == 0 and nn == ["c"]
            finally:
                globals()["kubectl"] = real_k
            assert len(np_) == 1, np_
            m2 = np_[0]
            assert "did NOT run" in m2 and "UNKNOWN" in m2 and "check by hand" in m2, m2
            assert "still in the cluster" not in m2 and "exited" not in m2, m2
            assert teardown_rc_for([], [], np_) == 1, "an unknown-state Secret passed"
            # the atexit retry has something to retry, and succeeds once kubectl does
            globals()["kubectl"] = lambda *a, **k: types.SimpleNamespace(
                returncode=0, stdout="", stderr="")
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    assert drop_secrets(names, []) == 1 and names == []
            finally:
                globals()["kubectl"] = real_k
            # control: all succeed -> count is exact, rc 0
            n, names, problems, out, err = run({"a": 0, "b": 0})
            assert n == 2 and names == [] and problems == [], (n, names, problems)
            assert teardown_rc_for([], [], problems) == 0

        def non_gone_status_is_unconfirmed():
            # Only 404/410 confirm. 403/429/500/502/503 say nothing about the resource:
            # they must land in `unconfirmed` and fail the run.
            for code in (403, 429, 500, 502, 503):
                unc, una, out, err = _verify(
                    lambda m, u, body=None, _retried=False, c=code: (c, None), _k(0))
                assert "delete UNVERIFIED" in err and f"HTTP {code}" in err, err
                assert len(unc) == 1 and f"HTTP {code}" in unc[0][3], (code, unc)
                assert "delete verified" not in out, out
                assert teardown_rc_for(unc, una, []) == 1, f"HTTP {code} passed the run"
            # CONTROLS: the gone statuses still confirm and still pass.
            for code in (404, 410):
                unc, una, out, err = _verify(
                    lambda m, u, body=None, _retried=False, c=code: (c, None), _k(0))
                assert unc == [] and una == [] and "delete verified" in out, (code, out, err)
                assert teardown_rc_for(unc, una, []) == 0, f"HTTP {code} failed the run"

        def _residue(api_fn, endpoints=("/r1",), created=(("Vpc", "v"),), ids=None,
                     readable=("/r1",)):
            # FIXTURE: residue_check with api stubbed and sleep a no-op. Returns
            # (left, problems, out, err, number of api calls).
            import contextlib, io
            real_a, real_s = globals()["api"], time.sleep
            calls = [0]
            def counted(*a, **k):
                calls[0] += 1
                return api_fn(calls[0], *a, **k)
            globals()["api"] = counted
            time.sleep = lambda n: None
            problems, out, err = [], io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    left = residue_check(list(endpoints), {}, ids or {"v": "ID1"},
                                         list(created), set(readable), problems)
            finally:
                globals()["api"], time.sleep = real_a, real_s
            return left, problems, out.getvalue(), err.getvalue(), calls[0]

        def residue_leftover_on_every_attempt_fails_the_run():
            # NOTE (pagination fix): this fixture used to be a bare {"values": [...]}.
            # It carries `total` now because residue_check no longer takes a lone page
            # as the whole collection -- without a total a non-empty page is re-read at
            # the next offset, and this stub (which ignores offset) would answer with the
            # same item, correctly flagged as "offset not honoured". The assertions below
            # are unchanged; the old fixture described a server no real Aruba collection
            # is (one that declares no total and is never paged).
            live = {"total": 1, "values": [{"metadata": {"id": "ID1", "name": "v"}}]}
            left, problems, out, err, n = _residue(lambda i, *a, **k: (200, live))
            assert len(left) == 1 and n == 6, (len(left), n)
            assert "may remain" in err, err
            assert len(problems) == 1 and "ID1" not in problems[0], problems
            assert teardown_rc_for([], [], problems) == 1, "a live resource passed the run"
            # every `may remain` warning must be recorded: nothing prints it bare
            assert err.count("may remain") == len(problems), (err, problems)

        def residue_unreadable_throughout_fails_the_run():
            left, problems, out, err, n = _residue(lambda i, *a, **k: (500, None))
            assert left == [] and n == 6, (left, n)
            assert "NOT a clean bill" in err and len(problems) == 1, (err, problems)
            assert teardown_rc_for([], [], problems) == 1

        def residue_transport_blip_is_retried_not_clean():
            # REAL: attempt 1 code 0 used to break at once (left empty, unverified).
            seq = {1: (0, None)}
            left, problems, out, err, n = _residue(
                lambda i, *a, **k: seq.get(i, (200, {"values": []})))
            assert n == 2, f"a blip on attempt 1 was not retried (api calls: {n})"
            assert problems == [] and "clean" in out, (problems, out)
            assert teardown_rc_for([], [], problems) == 0
            # and a blip that persists through every attempt still fails the run
            left, problems, out, err, n = _residue(lambda i, *a, **k: (0, None))
            assert n == 6 and len(problems) == 1, (n, problems)

        def residue_clean_first_attempt_passes():
            left, problems, out, err, n = _residue(
                lambda i, *a, **k: (200, {"values": []}))
            assert n == 1 and left == [] and problems == [], (n, problems)
            assert teardown_rc_for([], [], problems) == 0
            # and a leftover that clears on attempt 3 is a pass, not a flag
            # NOTE (pagination fix): this fixture used to be a bare {"values": [...]}.
            # It carries `total` now because residue_check no longer takes a lone page
            # as the whole collection -- without a total a non-empty page is re-read at
            # the next offset, and this stub (which ignores offset) would answer with the
            # same item, correctly flagged as "offset not honoured". The assertions below
            # are unchanged; the old fixture described a server no real Aruba collection
            # is (one that declares no total and is never paged).
            live = {"total": 1, "values": [{"metadata": {"id": "ID1", "name": "v"}}]}
            left, problems, out, err, n = _residue(
                lambda i, *a, **k: (200, live if i < 3 else {"values": []}))
            assert n == 3 and problems == [], (n, problems)

        def _paged(items, total="auto", cap=100):
            # A fake collection that honours limit/offset and CAPS the page at `cap`,
            # like a vendor whose runtime page size the OAS does not state.
            import urllib.parse as up
            def fn(i, method, url, *a, **k):
                q = up.parse_qs(up.urlparse(url).query)
                off, lim = int(q["offset"][0]), min(int(q["limit"][0]), cap)
                body = {"values": items[off:off + lim]}
                if total == "auto":
                    body["total"] = len(items)
                elif total is not None:
                    body["total"] = total
                return 200, body
            return fn

        def _vpcs(n, hit=None):
            return [{"metadata": {"id": "ID1" if j == hit else f"o{j}", "name": f"x{j}"}}
                    for j in range(n)]

        def residue_beyond_page_one_is_found():
            # REAL defect: a leftover past the first page printed "leftovers = 0".
            for total, per_attempt in (("auto", 3), (None, 4)):  # total declared / absent
                left, problems, out, err, n = _residue(
                    _paged(_vpcs(250, hit=230), total=total, cap=100))
                assert len(left) == 1 and n == 6 * per_attempt, (total, len(left), n)
                assert teardown_rc_for([], [], problems) == 1, (total, problems)
            # CONTROL: the same 250 items with nothing of ours among them is clean
            left, problems, out, err, n = _residue(_paged(_vpcs(250)))
            assert left == [] and problems == [] and n == 3, (left, problems, n)
            assert teardown_rc_for([], [], problems) == 0, problems

        def residue_sends_explicit_limit_and_offset():
            seen = []
            def fn(i, method, url, *a, **k):
                seen.append(url)
                return 200, {"total": 0, "values": []}
            _residue(fn)
            assert seen and "limit=" in seen[0] and "offset=0" in seen[0], seen

        def residue_total_unreachable_is_flagged_not_clean():
            # total says 5, the vendor yields 2 and then nothing: NOT an empty page.
            def fn(i, method, url, *a, **k):
                off = int(url.split("offset=")[1].split("&")[0])
                return 200, {"total": 5, "values": _vpcs(2)[off:]}
            left, problems, out, err, n = _residue(fn)
            assert problems and "declared total 5" in err, (problems, err)
            assert teardown_rc_for([], [], problems) == 1

        def residue_unrecognised_envelope_is_not_clean():
            # was `[]` -> "clean"; now a failed read via _collection_items
            for body in ({"data": []}, {"values": None}, {"total": 0}):
                left, problems, out, err, n = _residue(lambda i, *a, b=body, **k: (200, b))
                assert problems and "NOT a clean bill" in err, (body, problems, err)
                assert teardown_rc_for([], [], problems) == 1, body

        def residue_offset_ignored_or_total_malformed_is_flagged():
            same = {"total": 500, "values": _vpcs(3)}
            left, problems, out, err, n = _residue(lambda i, *a, **k: (200, same))
            assert problems and "not being honoured" in err, (problems, err)
            for bad in ("7", -1, True, 1.5):
                left, problems, out, err, n = _residue(
                    lambda i, *a, b=bad, **k: (200, {"total": b, "values": _vpcs(1)}))
                assert problems and "not a count" in err, (bad, problems, err)

        def residue_later_page_unreadable_is_flagged():
            def fn(i, method, url, *a, **k):
                if "offset=0" in url:
                    return 200, {"total": 250, "values": _vpcs(100)}
                return 500, None
            left, problems, out, err, n = _residue(fn)
            assert problems and "offset 100" in err, (problems, err)
            assert teardown_rc_for([], [], problems) == 1

        def _real_api_with(urlopen_fn):
            # Drive the REAL api() (the self-test replaces the global with a fake) over a
            # stubbed urlopen and token; nothing touches the network.
            import contextlib, io
            ur, tk = urllib.request.urlopen, globals()["token"]
            urllib.request.urlopen = urlopen_fn
            globals()["token"] = lambda force=False: "t"
            errbuf = io.StringIO()
            try:
                with contextlib.redirect_stderr(errbuf):
                    return real_api("GET", "/x/v"), errbuf.getvalue()
            finally:
                urllib.request.urlopen, globals()["token"] = ur, tk

        def _resp(status, raw):
            import types
            r = types.SimpleNamespace(status=status, read=lambda: raw)
            return type("R", (), {"__enter__": lambda s: r, "__exit__": lambda s, *a: False})()

        def undecodable_2xx_is_not_an_answer():
            for raw in (b"<html><body>502 Bad Gateway</body></html>", b'{"values": [{"id": '):
                before = _CALLS["undecodable"]
                (code, body), err = _real_api_with(lambda req, timeout=0: _resp(200, raw))
                assert (code, body) == (0, None), f"{raw!r} read as {(code, body)}"
                assert _CALLS["undecodable"] == before + 1 and "NOT an answer" in err, err
            # and end to end: a driver polling it says UNKNOWN, never "still reads 200"
            unc, una, out, err = _verify(
                lambda m, u, body=None, _retried=False: _real_api_with(
                    lambda req, timeout=0: _resp(200, b"<html>"))[0], _k(1, stderr="refused"))
            assert "still reads 200" not in err and "UNKNOWN" in err and len(unc) == 1, err

        def decodable_and_empty_bodies_unchanged():
            (code, body), _ = _real_api_with(lambda req, timeout=0: _resp(200, b'{"a": 1}'))
            assert (code, body) == (200, {"a": 1}), (code, body)
            (code, body), _ = _real_api_with(lambda req, timeout=0: _resp(200, b""))
            assert (code, body) == (200, None), "an honestly empty 2xx body changed meaning"

            def http404(req, timeout=0):
                import io
                raise urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b"<html>"))
            (code, body), _ = _real_api_with(http404)
            assert (code, body) == (404, None), "an HTTP error status was lost"

        def unread_url_404_is_not_deletion_evidence():
            unc, una, out, err = _verify(lambda m, u, body=None, _retried=False: (404, None),
                                         _k(0), seen_readable=False)
            assert "delete verified" not in out, out
            assert "delete UNPROVEN" in err and len(unc) == 1 and unc[0][3].startswith(UNREAD_URL), err
            assert teardown_rc_for(unc, una, []) == 1, "an unread-URL 404 passed the run"

        def read_url_404_still_verified_and_attributed():
            unc, una, out, err = _verify(lambda m, u, body=None, _retried=False: (404, None),
                                         _k(0), seen_readable=True)
            assert "delete verified" in out and unc == [] and una == [], (out, err)
            unc, una, out, err = _verify(lambda m, u, body=None, _retried=False: (404, None),
                                         _k(0), wait_timed_out=True, seen_readable=True)
            assert len(una) == 1 and "delete UNATTRIBUTED" in err and unc == [], err

        def residue_excuse_needs_prior_read():
            ids_, names_ = {"p": "PID"}, {"p"}
            u = "/c/PID/backups"
            assert residue_404_excused(404, u, ids_, names_, {u})[0] is True
            ok, why = residue_404_excused(404, u, ids_, names_, set())
            assert ok is False and UNREAD_URL.lower() in why, why
            assert residue_404_excused(500, u, ids_, names_, {u})[0] is False
            assert residue_404_excused(404, "/c/other/backups", ids_, names_,
                                       {"/c/other/backups"})[0] is False
            seq = iter([(0, None), (200, {})])
            real = globals()["api"]
            globals()["api"] = lambda m, p, body=None, _retried=False: next(seq)
            try:
                assert read_ok_before("/u") is True
            finally:
                globals()["api"] = real
            globals()["api"] = lambda m, p, body=None, _retried=False: (404, None)
            try:
                assert read_ok_before("/u") is False
            finally:
                globals()["api"] = real

        arm("wrong field path over a non-empty collection -> InstrumentError, not empty", wrong_path)
        arm("wrong idp -> InstrumentError, not the string 'None', not ADOPTION FAILED", wrong_idp)
        arm("type-tolerant: integer 123 matches wanted '123'", type_tolerant)
        arm("genuine non-match (readable, different) -> empty, not an error", genuine_nonmatch)
        arm("genuine duplicate still raises DUPLICATE CREATED", genuine_duplicate)
        arm("genuine dirty fixture still raises the dirty-fixture error", dirty_fixture)
        arm("mixed collection -> readable ones returned, nothing raises", mixed)
        arm("empty collection -> no InstrumentError", empty)
        arm("happy path: pre-create finds id, adopt_assert passes", happy_path)
        arm("adopt_assert: unreadable collection GET -> InstrumentError, not a pass",
            unreadable_collection_not_established)
        arm("drift tally: all four outcomes counted from a synthetic chain", tally_all_four)
        arm("drift tally: no resources -> nothing corrected", tally_empty)
        arm("drift tally: a single None (SKIPPED) is not corrected", tally_single_none)
        arm("drift tally: a single True is corrected, nothing else", tally_single_true)
        arm("drift tally: counts sum to total; a planted inconsistency is caught", tally_consistency)
        arm("drift poll: loop never runs -> None (skipped), no NameError", poll_never_runs)
        arm("drift poll: every GET non-200 -> None (skipped), no NameError", poll_all_non200)
        arm("drift poll: a real read of non-empty tags -> False, tags named", poll_still_drifted)
        arm("wait_settled: persistent transport failure terminates -> (0, None), logged", settle_persistent_blip_terminates)
        arm("wait_settled: a blip then recovery still settles", settle_blip_then_recovers)
        arm("wait_settled: busy then blips returns the last read, not 'never read'", settle_busy_then_blips_keeps_last_read)
        arm("wait_settled: a non-200 still returns immediately", settle_non200_returns_immediately)
        arm("drift explicit: every confirm read fails -> None, never CORRECTED", explicit_confirm_unreadable)
        arm("drift explicit: a non-dict confirm body -> None, never CORRECTED", explicit_confirm_non_dict)
        arm("drift explicit: an ignored write -> None naming the ignored write", explicit_confirm_ignored_write)
        arm("drift explicit: a transient failure then a landed drift still reaches True", explicit_confirm_retries)
        arm("drift explicit: window with no successful read -> None, NOT MEASURED", explicit_poll_unread)
        arm("drift explicit: a real read of the drifted value -> False, value named", explicit_poll_still_drifted)
        arm("GA_DRIFT line parses to the numbers it was built from", line_roundtrip)
        def token_failure_is_catchable():
            # FIXTURE: kubectl stubbed to fail, as when the context is wrong or the Secret
            # is gone. CONTROL first: the same stub succeeding must still return a token.
            import types
            real_k, real_t = globals()["kubectl"], globals()["_TOKEN"]
            try:
                globals()["_TOKEN"] = None
                globals()["kubectl"] = lambda *a, **k: types.SimpleNamespace(
                    returncode=0, stdout=base64.b64encode(b"tok-123").decode(), stderr="")
                assert token(force=True) == "tok-123", "control: a readable Secret"
                globals()["kubectl"] = lambda *a, **k: types.SimpleNamespace(
                    returncode=1, stdout="", stderr="no such context")
                try:
                    token(force=True)
                except Exception as e:      # NOT SystemExit: that is the defect
                    assert isinstance(e, TokenUnavailable), type(e)
                    assert "tok-123" not in str(e), "the message carries the credential"
                else:
                    raise AssertionError("token() did not raise")
                assert not issubclass(TokenUnavailable, SystemExit)
            finally:
                globals()["kubectl"], globals()["_TOKEN"] = real_k, real_t

        def _run_teardown_all(kubectl_fn, api_fn, created):
            import contextlib, io
            real_t, real_s, real_k, real_a = (time.time, time.sleep, globals()["kubectl"],
                                              globals()["api"])
            real_dvs = globals()["DELETE_VERIFY_SECONDS"]
            clock = [1000.0]
            time.time = lambda: clock[0]
            time.sleep = lambda n: clock.__setitem__(0, clock[0] + n)
            globals()["kubectl"], globals()["api"] = kubectl_fn, api_fn
            globals()["DELETE_VERIFY_SECONDS"] = 30
            unc, una, out, err = [], [], io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    urls = {n: f"/x/{n}" for _, n in created}
                    # every URL "was seen to work before", so a 404 is a real confirmation
                    deferred = teardown_all(created, urls, set(urls.values()), unc, una)
            finally:
                time.time, time.sleep = real_t, real_s
                globals()["kubectl"], globals()["api"] = real_k, real_a
                globals()["DELETE_VERIFY_SECONDS"] = real_dvs
            return deferred, unc, una, err.getvalue()

        def teardown_survives_control_flow_exceptions():
            import types
            created = [("Vpc", "a"), ("Subnet", "b"), ("Vm", "c")]   # deleted c, b, a
            deleted = []

            def k(*a, **kw):
                if a[0] == "delete":
                    deleted.append(a[2])
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            gone = lambda m, u, body=None, _retried=False: (404, None)
            # CONTROL: nothing raises -> every CR attempted, no inventory, no deferred.
            d, unc, una, err = _run_teardown_all(k, gone, created)
            assert d is None and unc == [] and deleted == ["c", "b", "a"], (d, unc, deleted)
            # The defect: b's check raises what token() used to raise (SystemExit), and
            # c's what the stream could (BrokenPipeError). a must STILL be deleted.
            deleted.clear()

            def api_x(m, u, body=None, _retried=False):
                if u.endswith("/c"):
                    raise BrokenPipeError("pipe")
                if u.endswith("/b"):
                    raise SystemExit("no token")
                return 404, None
            d, unc, una, err = _run_teardown_all(k, api_x, created)
            assert deleted == ["c", "b", "a"], f"a later resource was abandoned: {deleted}"
            assert sorted(n for _, n, _, _ in unc) == ["b", "c"], unc
            assert teardown_rc_for(unc, una, []) == 1, "inventory did not reach the exit code"
            assert isinstance(d, SystemExit), f"control-flow exception not deferred: {d!r}"
            # An operator interrupt is deferred, not swallowed, and not early.
            deleted.clear()
            ki = lambda m, u, body=None, _retried=False: (_ for _ in ()).throw(KeyboardInterrupt())
            d, unc, una, err = _run_teardown_all(k, ki, created)
            assert isinstance(d, KeyboardInterrupt) and deleted == ["c", "b", "a"], (d, deleted)
            assert len(unc) == 3 and teardown_rc_for(unc, una, []) == 1

        def teardown_survives_token_failure_through_api():
            # The REAL path: real api() -> 401 -> token(force=True) -> failed read.
            import types
            real_urlopen = urllib.request.urlopen
            real_t = globals()["_TOKEN"]
            globals()["_TOKEN"] = "x"

            def urlopen(req, timeout=None):
                raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, None)
            urllib.request.urlopen = urlopen
            deleted = []

            def k(*a, **kw):
                if a[0] == "delete":
                    deleted.append(a[2])
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                return types.SimpleNamespace(returncode=1, stdout="", stderr="ctx gone")
            try:
                d, unc, una, err = _run_teardown_all(
                    k, globals()["api"], [("Vpc", "a"), ("Subnet", "b")])
            finally:
                urllib.request.urlopen = real_urlopen
                globals()["_TOKEN"] = real_t
            assert deleted == ["b", "a"], deleted
            assert d is None and len(unc) == 2 and teardown_rc_for(unc, una, []) == 1, (d, unc)
            assert "Bearer" not in err

        def second_signal_does_not_interrupt_teardown():
            import os
            saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT,
                                                      signal.SIGHUP)}

            def _raise(signum, frame):
                raise KeyboardInterrupt(f"received signal {signum}")
            try:
                for s in saved:
                    signal.signal(s, _raise)
                # CONTROL: with main()'s handler a signal DOES raise (the instrument works).
                try:
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(0.05)
                except KeyboardInterrupt:
                    pass
                else:
                    raise AssertionError("control: the raising handler did not raise")
                got = ignore_signals_for_teardown()
                for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                    os.kill(os.getpid(), s)
                time.sleep(0.05)     # delivery is asynchronous to the Python-level handler
                assert len(got) == 4, got
            finally:
                for s, h in saved.items():
                    signal.signal(s, h)

        arm("token(): a failed Secret read raises a catchable TokenUnavailable, not SystemExit",
            token_failure_is_catchable)
        arm("teardown: SystemExit/BrokenPipe/KeyboardInterrupt in one resource never skips the "
            "rest; inventory reaches rc", teardown_survives_control_flow_exceptions)
        arm("teardown: a real api() 401 with an unreadable Secret leaves no CR undeleted",
            teardown_survives_token_failure_through_api)
        arm("teardown: signals after the first are recorded, not raised, and the control "
            "raises", second_signal_does_not_interrupt_teardown)
        arm("delete path: a kind with a delete verb is not refused", deletable_verb)
        arm("delete path: CloudServer (deleteApiRef, NO delete verb) is NOT refused -- the trap",
            cloudserver_deleteapiref_no_delete_verb_not_refused)
        arm("delete path: Hpc (neither) is refused, naming kind, chain file and reason", hpc_refused)
        arm("delete path: LoadBalancer (neither) is refused", loadbalancer_refused)
        arm("delete path: --existing with undeletable kinds is not refused", existing_not_refused)
        arm("delete path: a billable kind skipped without --with-billable is not refused",
            skipped_billable_not_refused)
        arm("delete path: refusal precedes any kubectl call or POST (ordering, via main)",
            refusal_before_any_create)
        arm("teardown verify: a delete check that raises -> unconfirmed, rc 1, not a pass",
            check_raises_is_unconfirmed)
        arm("teardown verify: no self URL -> unconfirmed (NO_SELF_URL), rc 1, no API call",
            no_self_url_is_unconfirmed)
        arm("teardown verify: every poll code 0 -> UNKNOWN, never 'still reads 200'",
            all_zero_says_unknown)
        arm("teardown verify: non-tombstone 200 every poll -> still reads 200 kept",
            nontombstone_200_says_still_reads)
        arm("teardown verify: kubectl NotFound -> ORPHANED claimed", notfound_claims_orphaned)
        arm("teardown verify: kubectl connection refused -> NOT orphaned, 'could not read the CR'",
            connrefused_does_not_claim_orphaned)
        arm("teardown verify: tombstone/404 verify clean (controls)",
            happy_paths_unchanged)
        arm("api(): a 2xx body that is not JSON is a non-answer (code 0), never a read",
            undecodable_2xx_is_not_an_answer)
        arm("api(): valid JSON, honestly empty 2xx and HTTP-error statuses unchanged (controls)",
            decodable_and_empty_bodies_unchanged)
        arm("teardown verify: 404 from a URL never read 200 -> UNPROVEN, unconfirmed, rc 1",
            unread_url_404_is_not_deletion_evidence)
        arm("teardown verify: 404 after a prior 200 still verified; timed-out still unattributed",
            read_url_404_still_verified_and_attributed)
        arm("residue: parent-gone 404 excused only if the URL read 200 before teardown",
            residue_excuse_needs_prior_read)
        arm("drop_secrets: a failed delete stays in the list, fails the run, is retried",
            drop_secrets_failed_delete_is_kept_and_fails_the_run)
        arm("teardown verify: 403/429/5xx -> unconfirmed, rc 1; 404 and 410 still confirm",
            non_gone_status_is_unconfirmed)
        arm("residue: a leftover on all six attempts reaches the exit code",
            residue_leftover_on_every_attempt_fails_the_run)
        arm("residue: endpoints unreadable on every attempt reach the exit code",
            residue_unreadable_throughout_fails_the_run)
        arm("residue: a transport blip on attempt 1 is retried, not read as clean",
            residue_transport_blip_is_retried_not_clean)
        arm("residue: clean on attempt 1, or clearing by attempt 3, is a pass (controls)",
            residue_clean_first_attempt_passes)
        arm("residue: a leftover beyond page one is found (total declared or absent)",
            residue_beyond_page_one_is_found)
        arm("residue: an explicit limit and offset are sent",
            residue_sends_explicit_limit_and_offset)
        arm("residue: a total the vendor cannot deliver is flagged, not clean",
            residue_total_unreachable_is_flagged_not_clean)
        arm("residue: an unrecognised envelope is a failed read, not an empty list",
            residue_unrecognised_envelope_is_not_clean)
        arm("residue: ignored offset / malformed total is flagged",
            residue_offset_ignored_or_total_malformed_is_flagged)
        arm("residue: a later page that cannot be read is flagged",
            residue_later_page_unreadable_is_flagged)
    finally:
        globals()["api"], time.sleep = real_api, real_sleep

    assert len(results) == EXPECTED_ARMS, (
        f"self-test ran {len(results)} arms, expected {EXPECTED_ARMS}: an arm was skipped")
    n_ok = sum(results)
    print("  self-test: %d/%d arms passed -> %s" % (n_ok, EXPECTED_ARMS,
                                                    "PASS" if n_ok == EXPECTED_ARMS else "FAIL"))
    return 0 if n_ok == EXPECTED_ARMS else 1


class _PipeSafeStream:
    """A text stream that survives its reader going away.

    Ctrl-C on `ga_chain.py | tee log` signals the whole foreground pipeline, so `tee`
    dies while this process is still inside the teardown. The next print() then raises
    BrokenPipeError, and an exception from a progress line would abort the teardown
    and strand every billable resource after the current one. Output is advisory;
    deletes are not -- so a failed write must never be able to stop a delete.

    On the first BrokenPipeError the underlying descriptor is pointed at /dev/null
    (dup2), after which writes, and the interpreter's own flush at shutdown, succeed
    silently instead of printing "Exception ignored ... BrokenPipeError". Only
    BrokenPipeError is absorbed; any other write error still surfaces.
    """

    def __init__(self, stream):
        self._s = stream

    def _sink(self):
        try:
            self._s.flush()
        except Exception:
            pass
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, self._s.fileno())
        finally:
            os.close(devnull)

    def write(self, data):
        try:
            return self._s.write(data)
        except BrokenPipeError:
            self._sink()
            return len(data)

    def flush(self):
        try:
            self._s.flush()
        except BrokenPipeError:
            self._sink()

    def __getattr__(self, name):
        return getattr(self._s, name)


def _refuse_under_optimize():
    """Bare asserts are the control layer here; `python -O` / PYTHONOPTIMIZE strips them
    and the run would exit 0 having checked nothing. A control that cannot run must not
    report success (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("ga_chain.py: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def main():
    _refuse_under_optimize()
    if "--self-test" in sys.argv[1:]:
        return self_test()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args:
        raise SystemExit(__doc__)
    chain = yaml.safe_load(open(args[0]))
    variables = dict(chain.get("vars", {}))

    # Any var may be overridden from the environment, and a var declared with an empty
    # value MUST be. That is how a secret reaches a run without being committed: a VPN
    # pre-shared key belongs in the operator's shell, not in a fixture in git.
    for k in list(variables) + [k for k in os.environ if k.startswith("GA_")]:
        env_key = k[3:] if k.startswith("GA_") else k
        if k in os.environ:
            variables[k] = os.environ[k]
        elif ("GA_" + k) in os.environ:
            variables[k] = os.environ["GA_" + k]
    missing = [k for k, v in variables.items() if v in (None, "")]
    if missing:
        raise SystemExit(
            f"chain '{chain['name']}' needs these vars supplied from the environment: "
            + ", ".join(missing) + "\n(declared empty in the fixture precisely so they "
            "are never committed — export GA_<NAME> or <NAME> before running)")
    code, _ = api("GET", "/projects")
    if code != 200:
        raise SystemExit(f"token is not usable (HTTP {code})")
    print(f"token OK — chain '{chain['name']}'")

    # PREFLIGHT (first): refuse to CREATE a kind the controller cannot delete upstream. The
    # resource would outlive the run with no teardown path -- for Hpc, a bare-metal cluster
    # (docs/coverage.md documents Hpc as experimental and never created; this enforces it).
    # Nothing is created yet. Not applied under --existing, which creates nothing.
    undel = undeletable(chain, flags, delete_paths(), args[0])
    if undel:
        raise SystemExit(
            "PREFLIGHT FAILED -- nothing was created, nothing was billed.\n"
            + "\n".join(f"  {k}/{n} (asked for by {cf}): {why}" for k, n, cf, why in undel)
            + "\n\nCreating it would leave a resource that cannot be torn down by the "
              "controller. A kind is deletable through a `delete` verb OR a deleteApiRef; "
              "this one has neither. Remove it from the chain, or pass --existing to "
              "observe one that is already there.")

    # PREFLIGHT: every Configuration a resource names must already exist, checked BEFORE
    # anything is created.
    #
    # A dangling `configurationRef` does not fail the apply. The CR is admitted and then
    # cannot reconcile at all -- no auth, no api-version -- so it sits there looking like a
    # controller or credential fault. Registry is the worked example: its
    # `registryconfigurations` and its ElasticIp dependency's `elasticipconfigurations`
    # were both empty while the manifests sat unapplied in samples/, recorded as a
    # pre-flight BLOCKER in tests/ga/derived/payloads.yaml.
    #
    # WHY IT RUNS BEFORE THE FIRST CREATE RATHER THAN PER-RESOURCE: the registry chain
    # creates an ElasticIp and a 20GB BlockStorage before it ever reaches the Registry, and
    # both are BILLABLE and hourly. Discovering the Registry's missing Configuration at its
    # own turn means having already paid for two resources to learn something knowable from
    # one `kubectl get`. Same shape as upgrade_axis.sh refusing before anything moves.
    #
    # Resources that this run will SKIP are not checked -- a billable resource skipped for
    # want of --with-billable needs no Configuration.
    cfg_missing, cfg_seen = [], set()
    for res in chain["resources"]:
        if res.get("billable") and "--with-billable" not in flags:
            continue
        ref = (res.get("spec") or {}).get("configurationRef") or {}
        cname = ref.get("name")
        if not cname:
            continue
        cname = expand(cname, variables, ids={}, self_kind=res["kind"])
        cns = expand(ref.get("namespace") or NS, variables, ids={}, self_kind=res["kind"])
        # The served CRD is <kind-lowercased>configurations.<group> -- the naming rule
        # core-provider/oasgen use, and the same one the probe script reads from status
        # rather than constructing, because a guessed kind fails as "no matches for kind".
        # Here a wrong guess is indistinguishable from a missing object, so the two are
        # reported differently below.
        crd = f"{res['kind'].lower()}configurations.{GROUP}"
        if (crd, cname, cns) in cfg_seen:
            continue
        cfg_seen.add((crd, cname, cns))
        probe = kubectl("get", crd, cname, "-n", cns, "-o", "name")
        if probe.returncode != 0:
            err = (probe.stderr or "").strip().replace("\n", " ")[:160]
            kindless = "server doesn't have a resource type" in err or "no matches for kind" in err
            cfg_missing.append(
                (res["kind"], res["name"], crd, cname, cns,
                 "the Configuration CRD itself is not served" if kindless
                 else "the Configuration object does not exist"))
    if cfg_missing:
        lines = [f"  {k}/{n}: {why}" for k, n, crd, cname, cns, why in cfg_missing]
        lines += [f"    kubectl --context {CONTEXT} get {crd} {cname} -n {cns}"
                  for k, n, crd, cname, cns, why in cfg_missing]
        raise SystemExit(
            "PREFLIGHT FAILED -- nothing was created, nothing was billed.\n"
            + "\n".join(lines)
            + "\n\nA dangling configurationRef does not fail the apply: the CR is admitted "
              "and then cannot reconcile, with no auth and no api-version, which reads like "
              "a broken controller rather than missing setup.\n"
              "Configuration manifests for this repo live under samples/ (e.g. "
              "samples/container/registry-configuration.yaml, "
              "samples/network/elasticip-configuration.yaml); apply the ones this chain "
              "needs, then re-run.")
    if cfg_seen:
        print(f"preflight OK — {len(cfg_seen)} Configuration(s) present")

    ids, created, drift_results = {}, [], {}
    secrets_created = []
    self_urls = {}

    # SIGTERM (a CI timeout, an impatient operator, a harness limit) does not raise in
    # Python, so `finally` never runs and the teardown is skipped -- which already left
    # a resource live once. Turn the signal into an exception so the finally block does
    # its job. A second signal arriving DURING the teardown raises inside the finally
    # and abandons the rest of it; the chain Secrets (credentials) are the one thing
    # that must still go, so _drop_secrets is also registered with atexit below.
    def _term(signum, frame):
        raise KeyboardInterrupt(f"received signal {signum}")
    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, _term)
        except Exception:
            pass

    drift_rc = 0
    teardown_rc = 0
    try:
        for res in chain["resources"]:
            kind, name = res["kind"], res["name"]
            if res.get("billable") and "--with-billable" not in flags:
                print(f"--- SKIP {kind}/{name} (billable; pass --with-billable)")
                continue

            spec = expand(res["spec"], variables, ids, kind)
            version = res.get("version") or served_version(kind) or "v1-0-0"
            manifest = {
                "apiVersion": f"{GROUP}/{version}",
                "kind": kind,
                "metadata": {"name": name, "namespace": NS,
                             "annotations": {"krateo.io/connector-verbose": "true"}},
                "spec": spec,
            }
            # A field sourced through the secretRef resolver has no spec form at all,
            # so the chain must place the Secret itself. Created BEFORE the CR: the
            # controller resolves it on the create call, and a Secret arriving second
            # would make the first attempt fail for a reason that looks like the API
            # rejecting the value.
            sec = res.get("secret")
            if sec and "--existing" in flags:
                # The Secret was placed by the run that created these CRs and left in
                # place by --keep. Re-creating it would need the credential in THIS
                # shell, which the upgrade step has no reason to hold; and its absence
                # must fail loudly, because a resolver whose Secret vanished fails in a
                # way that looks like the upgrade broke the controller.
                sname = expand(sec["name"], variables, ids, kind)
                chk = kubectl("get", "secret", sname, "-n", NS, "-o", "name")
                if chk.returncode != 0:
                    raise RuntimeError(
                        f"--existing: Secret/{sname} for {kind}/{name} is gone, so this "
                        f"run cannot distinguish an upgrade defect from a missing "
                        f"credential")
                print(f"--- Secret/{sname} still present for {kind}/{name}")
            elif sec:
                sname = expand(sec["name"], variables, ids, kind)
                skey = expand(sec["key"], variables, ids, kind)
                svalue = expand(sec["value"], variables, ids, kind)
                print(f"--- creating Secret/{sname} (key {skey}) for {kind}/{name}")
                r = kubectl("create", "secret", "generic", sname, "-n", NS,
                            f"--from-literal={skey}={svalue}",
                            "--dry-run=client", "-o", "yaml")
                if r.returncode != 0:
                    raise RuntimeError(f"secret render failed: {r.stderr.strip()[:200]}")
                secrets_created.append(sname)     # registered BEFORE applying
                r = kubectl("apply", "-f", "-", stdin=r.stdout)
                if r.returncode != 0:
                    raise RuntimeError(f"secret apply failed: {r.stderr.strip()[:200]}")

            adopt_state = None
            if "--existing" in flags:
                # NOT an apply. An apply would rewrite the spec and reset the very
                # state being measured -- the CR as a previous stack stored it.
                if res.get("adopt"):
                    print(f"--- SKIP adopt pre-create for {kind}/{name}: --existing "
                          f"measures a CR that is already adopted")
                g = kubectl("get", kind, name, "-n", NS, "-o", "json")
                if g.returncode != 0:
                    raise RuntimeError(
                        f"--existing: {kind}/{name} is not present. This mode measures "
                        f"CRs an EARLIER run left behind; creating one here would "
                        f"measure a fresh CR and report it as a survivor.")
                live = json.loads(g.stdout)
                lmd = live.get("metadata", {})
                print(f"--- observing existing {kind}/{name} "
                      f"(uid={str(lmd.get('uid'))[:8]}, "
                      f"rv={lmd.get('resourceVersion')}, gen={lmd.get('generation')})")
            else:
                if res.get("adopt"):
                    adopt_state = adopt_precreate(res, variables, ids, kind, name)
                print(f"--- creating {kind}/{name}")
                r = kubectl("apply", "-f", "-", stdin=yaml.safe_dump(manifest))
                if r.returncode != 0:
                    print(f"    apply failed: {r.stderr.strip()[:300]}", file=sys.stderr)
                    raise RuntimeError("apply failed")
            # Registered BEFORE waiting, and under --existing too: the delete half of
            # the axis is the point. These CRs outlived their creating run and the
            # teardown must still prove they go away upstream.
            created.append((kind, name))

            if not wait_ready(kind, name):
                raise RuntimeError(f"{kind}/{name} never became Ready")
            rid = upstream_id(kind, name, res.get("idPath"))
            if not rid:
                raise RuntimeError(f"{kind}/{name} reported no upstream id")
            # Asserted for EVERY resource, not only adopted ones: Ready=True with
            # Synced=False is a silent-failure class this harness could not see.
            if not wait_synced(kind, name):
                raise RuntimeError(f"{kind}/{name} never reached Synced=True")
            if adopt_state:
                adopt_assert(kind, name, rid, *adopt_state)
                adopt_corrected(kind, name, adopt_state[1], adopt_state[0],
                                adopt_state[5], variables, ids)
            # Keyed by BOTH kind and CR name. Kind alone collides as soon as a chain
            # holds two of the same kind -- a VPC peering needs two Vpcs, and the
            # second silently overwrote the first, so ${id:Vpc} meant "whichever ran
            # last". ${id:<name>} is unambiguous; ${id:Kind} still works for the common
            # single-instance case.
            ids[kind] = rid
            ids[name] = rid
            print(f"    Ready, id={rid}")

            # Its own URL, for the per-resource delete check in teardown. A chain
            # states it as `self:`, or gets it free from `drift:`, which is the same
            # path. Stored EXPANDED, here, because `${id:self}` only means anything
            # while `kind` is in scope -- expanding it later in teardown raised
            # `${id:self} used before None was created` and aborted the teardown with
            # a live Dbaas still running. Resolve it where the context exists.
            self_ep = res.get("self") or res.get("drift")
            if self_ep:
                self_urls[name] = expand(self_ep, variables, ids, kind)

            if res.get("drift"):
                url = expand(res["drift"], variables, ids, kind)
                drift_results[f"{kind}/{name}"] = drift_check(
                    kind, name, url, spec,
                    drift_body=expand(res.get("driftBody"), variables, ids, kind)
                    if res.get("driftBody") is not None else None,
                    drift_assert=res.get("driftAssert"))

        verb = "observed (pre-existing)" if "--existing" in flags else "created and observed"
        print(f"\nRESULT: {len(created)} resources {verb}")
        for k, v in drift_results.items():
            print(f"  drift {k}: {'ok' if v else ('SKIPPED' if v is None else 'FAILED')}")
        observed = [r for r in chain["resources"] if (r["kind"], r["name"]) in set(created)]
        tally = drift_tally(observed, drift_results)
        if not drift_tally_consistent(tally):
            raise RuntimeError(f"drift tally does not add up: {tally}")
        print("  drift summary: %(corrected)d corrected, %(failed)d failed, %(skipped)d skipped, "
              "%(undeclared)d undeclared (no drift: key) of %(total)d observed" % tally)
        print(drift_line(tally))
        # NOT `return`: the teardown in the finally below computes its own
        # verdict, and returning here would run it and then discard it.
        drift_rc = 0 if all(v is not False for v in drift_results.values()) else 1

    finally:
        # FIRST, before anything that can take time: stop a further signal from raising
        # inside this block. The handler above turned the FIRST signal into the
        # KeyboardInterrupt that brought us here; left installed, a second one raises
        # again inside the teardown and abandons the remaining deletions of billable
        # resources. The teardown is the one section that must not be interruptible by
        # a signal, so from here the handler only RECORDS (it must not print: a print
        # inside a handler can re-enter the stream the interrupted print was using).
        # Still available to an operator who really means it: SIGQUIT (Ctrl-\) and
        # SIGKILL are untouched. Every wait in the teardown is bounded
        # (--timeout=TIMEOUT, DELETE_VERIFY_SECONDS), so "wait" has an end.
        # docs/credential-window-runbook.md still says a second Ctrl-C "cuts the
        # teardown short"; that was true before this and describes the old behaviour.
        signals_during_teardown = ignore_signals_for_teardown()
        deferred = None

        # Before the first teardown print: see _PipeSafeStream. Installed here rather
        # than at startup so a closed pipe during the run itself still fails loudly.
        sys.stdout = _PipeSafeStream(sys.stdout)
        sys.stderr = _PipeSafeStream(sys.stderr)

        if "--keep" in flags:
            # Deliberately not `return`: returning from a finally block swallows an
            # exception that was propagating, turning a failed run into a silent pass.
            print("\n--keep: leaving resources in place; they may bill")
            created = []
            secrets_created = []

        # Deleted after the CRs, and unconditionally: a Secret left behind holds a
        # credential, so it is removed even on the paths where the CR teardown is
        # skipped or fails.
        def _drop_secrets():
            # Idempotent: it runs once in the normal path below and again from atexit
            # if an exception or a second signal skipped that call.
            drop_secrets(secrets_created, residue_problems)
        atexit.register(_drop_secrets)

        # Deletes that could not be proven. A teardown that leaves a billable
        # resource wedged MUST NOT exit 0: this chain reported exactly that tonight
        # -- CloudServer and BlockStorage both printed DELETE NOT CONFIRMED, the
        # residue check then said "clean", and the run exited 0 with a live server on
        # the account. CI would have read it as a pass.
        unconfirmed = []          # (kind, name, url, crstate)
        # Deletes where the resource ended up gone but this controller cannot be
        # credited for it. Not a pass and not the same failure as `unconfirmed`:
        # the cleanup worked, the PROOF did not.
        unattributed = []         # (kind, name, url)
        residue_problems = []     # strings; written ONLY by flag_residue

        if created:
            # Prove each URL WORKS while its resource still exists, so that a later 404
            # can be told from a 404 on a URL that never answered.
            readable_before = set()
            for _n in [n for _, n in created]:
                _u = self_urls.get(_n)
                if _u and read_ok_before(_u):
                    readable_before.add(_u)
            for _ep in chain.get("residue", []):
                try:
                    _u = expand(_ep, variables, ids)
                except Exception:
                    continue
                if read_ok_before(_u):
                    readable_before.add(_u)
            print("\n=== teardown (reverse dependency order) ===")
            deferred = teardown_all(created, self_urls, readable_before,
                                    unconfirmed, unattributed)

            print("\n=== residue check (ground truth, async deletion allowed for) ===")
            # Match leftovers by ID, not by name. A fixture name is not unique on the
            # account: a BackupPolicyAssignment called `ga-bpa` has been wedged in
            # `Deleting` since 2026-09-04, so a name-keyed check reported `leftovers =
            # 1` against a run that created nothing at all -- blaming this run for a
            # seven-week-old corpse, and in the other direction it would have hidden a
            # real leak behind a same-named stranger. Only a resource whose id this run
            # recorded is this run's to answer for.
            #
            # Name matching survives as a fallback for resources that reached the API
            # but whose id was never captured (a create that timed out before the id
            # could be read); there, a same-named pre-existing resource is the lesser
            # risk against missing a genuine leak.
            left = []
            try:
                left = residue_check(chain.get("residue", []), variables, ids, created,
                                     readable_before, residue_problems)
            except BaseException as e:
                # An unreadable credential (or anything else) mid-check is NOT a clean
                # bill: record it where the exit code reads it, and carry on to the
                # Secret cleanup. Control-flow exceptions are deferred, as in teardown_all.
                flag_residue(residue_problems,
                             f"the residue check itself raised {type(e).__name__}: {e} "
                             f"-- NOT a clean bill; resources may remain")
                if not isinstance(e, Exception) and deferred is None:
                    deferred = e

            # CROSS-CHECK the two instruments against each other. The per-resource
            # check above does an item GET while the parent is alive; the residue
            # check lists collections at the end. When a resource fails the first and
            # is absent from the second, the two DISAGREE -- and tonight the
            # optimistic one won silently: two resources printed DELETE NOT CONFIRMED
            # and the residue check still said "clean".
            #
            # Which reading was right is not decidable from here, so this does not
            # pick one. It reports the disagreement, because a run where two
            # instruments contradict each other has not established anything -- and
            # "clean" from the one that looked second is the least safe thing to
            # believe about a billable resource.
            if unconfirmed:
                left_ids = {((v.get("metadata") or {}).get("id")) for v in left}
                for kind, name, url, crstate in unconfirmed:
                    rid = ids.get(name)
                    if not rid or rid in left_ids:
                        continue
                    if crstate.startswith((UNREAD_URL, NO_SELF_URL)):
                        continue     # never read 200 here: nothing to compare against
                    # The two instruments ran MINUTES APART -- the per-resource check
                    # during this resource's teardown, the residue listing after every
                    # other resource went. A resource deleted in between differs for
                    # them legitimately, and the first version of this check called
                    # that "one of the two is wrong". It happened on the very next run:
                    # the item GET read 200 at ~23:32 and the listing was empty at
                    # ~23:41, nine minutes later, because the delete had succeeded in
                    # between. So RE-READ THE ITEM NOW and compare like with like.
                    try:
                        code_now, _ = api("GET", url)
                    except Exception as e:
                        print(f"    {kind}/{name}: item GET raised {type(e).__name__}: "
                              f"{e} -- cannot compare instruments; treat as unread.",
                              file=sys.stderr)
                        continue
                    if code_now == 404:
                        print(f"    resolved since teardown: {kind}/{name} (id={rid}) "
                              f"read 200 during its own delete but is 404 now — it went "
                              f"after that check. Still not attributable to the "
                              f"controller, but it is GONE.")
                        continue
                    if code_now != 200:
                        print(f"    {kind}/{name}: item GET now HTTP {code_now} — "
                              f"cannot compare instruments; treat as unread.",
                              file=sys.stderr)
                        continue
                    print(f"    INSTRUMENT DISAGREEMENT for {kind}/{name} (id={rid}): "
                          f"its item GET still reads 200 RIGHT NOW, but the residue "
                          f"listing does not report it. Both were read at the same "
                          f"time, so one of them is wrong and this run proves nothing "
                          f"about this resource. Check the console by id.",
                          file=sys.stderr)

        _drop_secrets()

        if unattributed:
            print(f"\n=== {len(unattributed)} DELETE(S) UNATTRIBUTED — the resource is "
                  f"gone but this controller is NOT proven to have removed it ===",
                  file=sys.stderr)
            for kind, name, url in unattributed:
                print(f"    {kind}/{name}: {url}", file=sys.stderr)
            print("    Nothing is billing, so this is not a cleanup failure. It is an "
                  "EVIDENCE failure: do not record these as a proven delete.",
                  file=sys.stderr)

        if teardown_rc_for(unconfirmed, unattributed, residue_problems):
            print(f"\n=== run FAILED: {len(unconfirmed)} unconfirmed, "
                  f"{len(unattributed)} unattributed, "
                  f"{len(residue_problems)} residue problem(s) ===", file=sys.stderr)
            for msg in residue_problems:
                print(f"    residue      {msg}", file=sys.stderr)
            for kind, name, url, crstate in unconfirmed:
                print(f"    unconfirmed  {kind}/{name}: {url}", file=sys.stderr)
            for kind, name, url in unattributed:
                print(f"    unattributed {kind}/{name}: {url}", file=sys.stderr)
            # SET, never return. This block's own comment thirty lines up says that
            # returning from a `finally` swallows a propagating exception and turns a
            # failed run into a silent pass -- I wrote that warning and then added a
            # `return 1` here anyway. Python 3.14 flagged it as a SyntaxWarning during
            # a live billable run, which is the only reason I saw it.
            teardown_rc = 1

        if signals_during_teardown:
            print(f"\n    {len(signals_during_teardown)} signal(s) "
                  f"({sorted(set(signals_during_teardown))}) arrived during the teardown "
                  f"and were ignored so it could finish. The teardown ran to its end.",
                  file=sys.stderr)

        if deferred is not None:
            # A SystemExit / KeyboardInterrupt raised inside the teardown: everything
            # above has now run (every delete, the inventory, the Secrets, the rc), so it
            # may end the run. Raising here is not a `return`: it does not hide the
            # failure, it is the failure.
            raise deferred

    # The attempt census, printed unconditionally. A transport-failure count without
    # a denominator is not a rate, and the per-resource lines above only appear when a
    # state CHANGES -- so the failures are visible and the successes are not. This is
    # the line that makes "7 timeouts" mean something, or nothing.
    print(f"\n=== transport census: {call_census()} ===")

    # Outside the try/finally: an exception from the try has already propagated past
    # here with its traceback intact, which is the whole point of not returning above.
    return max(drift_rc, teardown_rc)


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except TokenUnavailable as _e:
        # The one place a credential failure becomes a process exit: any teardown in
        # main()'s `finally:` has already run to the end by the time it gets here.
        sys.exit(f"{_e}")
