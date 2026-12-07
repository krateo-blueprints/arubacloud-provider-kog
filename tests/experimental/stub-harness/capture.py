#!/usr/bin/env python3
"""Read the stub's request log and answer one question: did a value reach the vendor?

    python3 -I tests/experimental/stub-harness/capture.py LOG --find VALUE   # one log
    python3 -I tests/experimental/stub-harness/capture.py --self-test        # offline, no cluster

      exit 0  FOUND   VALUE appears in at least one request, location named
      exit 1  ABSENT  the log was read, holds requests, and VALUE is in none of them. This is a
              FINDING about the controller, never a pass: "the value did not reach the wire"
      exit 2  VOID    the instrument could not see what it measures: no such file, zero
              records, a line that is not a record, or a credential-named field that is NOT in
              the redacted `<redacted:NB>` form (the stub failed its one job). NOT a pass.

WHAT "FOUND" MEANS. The value is searched in the path, every query pair, the raw query, every
header VALUE and the JSON body, all as the stub recorded them. Credential-named fields are
byte lengths by construction, so a value placed in one can never be found; that is the
redaction working, and it is why a sentinel must be an ordinary field.

The self-test starts the real stub handler on 127.0.0.1 (an ephemeral port, in this process),
so the redaction under test is the redaction that runs in the cluster. No kind, no docker, no
kubectl, no network beyond loopback. It uses no `assert`: every check is an explicit arm.
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)            # -I drops the script dir from sys.path
import stub  # noqa: E402

REDACTED = re.compile(r"^<redacted:\d+B>$")
EVIDENCE = os.path.join(HERE, "evidence", "requests-all.json")
SENTINEL_SPEC = "SENTINEL-TYPOLOGY-7f3a"


class Void(Exception):
    """The instrument could not see what it measures."""


def load(path):
    """Records from a .jsonl log or a .json array. Raises Void, never returns [] silently."""
    try:
        text = open(path, encoding="utf-8").read().strip()
    except OSError as e:
        raise Void(f"cannot read {path}: {e}")
    if text.startswith("["):
        try:
            recs = json.loads(text)
        except ValueError as e:
            raise Void(f"{path} is not a JSON array: {e}")
    else:
        recs = []
        for n, ln in enumerate(text.splitlines(), 1):
            if not ln.strip():
                continue
            try:
                recs.append(json.loads(ln))
            except ValueError:
                raise Void(f"{path}:{n} is not a request record (a truncated log, or "
                           f"controller output mixed in)")
    if not recs:
        raise Void(f"{path} holds zero request records: an instrument that saw nothing, "
                   f"not a controller that sent nothing")
    for n, r in enumerate(recs, 1):
        if not isinstance(r, dict) or "method" not in r or "path" not in r:
            raise Void(f"{path}: record {n} has no method/path")
    return recs


def leaks(recs):
    """Credential-named fields that are not in redacted form. [] means the log is clean."""
    bad = []

    def walk(o, where):
        if isinstance(o, dict):
            for k, v in o.items():
                if stub.SENSITIVE.search(str(k)) and not (isinstance(v, str) and REDACTED.match(v)):
                    bad.append(f"{where}.{k}")
                else:
                    walk(v, f"{where}.{k}")
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{where}[{i}]")

    for n, r in enumerate(recs, 1):
        walk(r.get("headers") or {}, f"#{n}.headers")
        walk(r.get("body"), f"#{n}.body")
        for k, v in r.get("query") or []:
            if stub.SENSITIVE.search(k) and not REDACTED.match(str(v)):
                bad.append(f"#{n}.query.{k}")
    return bad


def locate(recs, value):
    """[(record number, 'METHOD path', where)] for every place `value` appears."""
    hits = []
    for n, r in enumerate(recs, 1):
        tag = f"{r['method']} {r['path']}"
        spots = [("path", r["path"]), ("raw_query", r.get("raw_query") or ""),
                 ("body", json.dumps(r.get("body"), sort_keys=True))]
        spots += [(f"query:{k}", str(v)) for k, v in r.get("query") or []]
        spots += [(f"header:{k}", str(v)) for k, v in (r.get("headers") or {}).items()]
        hits += [(n, tag, where) for where, text in spots if value in text]
    return hits


def verdict(recs, value):
    """-> (code, text). The leak check runs first: a log that fails it is VOID whatever it holds."""
    bad = leaks(recs)
    if bad:
        return 2, "VOID: credential-named field(s) not redacted: " + ", ".join(bad)
    hits = locate(recs, value)
    if hits:
        return 0, "FOUND: " + "; ".join(f"#{n} {t} in {w}" for n, t, w in hits)
    return 1, (f"ABSENT: {value!r} is in none of {len(recs)} request(s). A FINDING about what "
               f"the controller sent, not a pass")


def main_find(path, value):
    try:
        code, text = verdict(load(path), value)
    except Void as e:
        code, text = 2, f"VOID: {e}"
    print(text)
    return code


# ------------------------------------------------------------------ self-test
def _serve(logfile):
    stub.LOG = logfile
    srv = stub.ThreadingHTTPServer(("127.0.0.1", 0), stub.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _call(port, method, path, headers=None, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def self_test():
    fails = []

    def arm(name, ok, detail=""):
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}")
        if not ok:
            fails.append(name)

    def void_arm(name, fn):
        try:
            fn()
        except Void as e:
            arm(name, True, f"VOID ({str(e)[:60]}...)")
        else:
            arm(name, False, "no VOID raised")

    # planted secret VALUES (the part after "Bearer "), none of which may reach the log file
    sec = {"auth": "SECRETAUTH9a1", "cookie": "COOKIEVAL9a2", "apikey": "APIKEYVAL9a3",
           "tokenq": "TOKENQ9a4", "passwd": "PASSWD9a5", "cred": "CREDQ9a6", "body": "SECRETBODY9a7"}
    tmp = tempfile.mkdtemp(prefix="stub-selftest-")
    log = os.path.join(tmp, "requests.jsonl")
    base = "/projects/p1/providers/Aruba.Insight/alertRules"
    print("self-test: the real stub handler on loopback")
    with contextlib.redirect_stdout(io.StringIO()):     # the stub echoes each record to stdout
        srv = _serve(log)
        port = srv.server_address[1]
        _call(port, "GET", f"{base}?serviceTypology=PLAIN-OK-9b1&token={sec['tokenq']}"
              f"&cookie={sec['cookie']}&credential={sec['cred']}",
              {"Authorization": "Bearer " + sec["auth"], "Cookie": sec["cookie"],
               "X-Api-Key": sec["apikey"]})
        _call(port, "POST", f"{base}?api-version=1.0", {"Content-Type": "application/json"},
              {"metadata": {"name": "a"}, "password": sec["passwd"],
               "nested": {"clientSecret": sec["body"]}, "serviceTypology": SENTINEL_SPEC})
        srv.shutdown()
    raw = open(log, encoding="utf-8").read()
    found = [k for k, v in sec.items() if v in raw]
    arm(f"redaction: none of {len(sec)} planted secret values appears in the log file",
        not found, f"leaked: {found}" if found else "")
    arm("redaction: Authorization is a byte length", f'"Authorization": "<redacted:{len("Bearer " + sec["auth"])}B>"' in raw)
    arm("redaction: raw_query redacts token, cookie and credential (same predicate as `query`)",
        all(f"{k}=<redacted>" in raw for k in ("token", "cookie", "credential")))
    arm("redaction: non-credential fields survive, so the log is still evidence",
        "PLAIN-OK-9b1" in raw and SENTINEL_SPEC in raw)
    recs = load(log)
    arm("log parses: 2 records, method/path present", len(recs) == 2 and recs[1]["method"] == "POST")
    arm("leak check passes on the stub's own output", leaks(recs) == [])

    print("self-test: planted logs, named arms")
    code, text = verdict(recs, SENTINEL_SPEC)
    arm("sentinel in a POST body -> FOUND (exit 0), location named",
        code == 0 and "#2 POST" in text and "in body" in text)
    code, text = verdict(recs, "PLAIN-OK-9b1")
    arm("sentinel in a query value -> FOUND at query:serviceTypology",
        code == 0 and "query:serviceTypology" in text)
    code, text = verdict(recs, "NEVER-SENT-9c0")
    arm("planted ABSENCE -> ABSENT (exit 1), reported as a finding and not as a pass",
        code == 1 and text.startswith("ABSENT"))
    code, text = verdict(recs, sec["auth"])
    arm("a credential value that WAS sent is ABSENT from the log: redaction means it cannot be found",
        code == 1)
    leaky = [{"method": "GET", "path": "/x", "headers": {"Authorization": "Bearer RAW"},
              "query": [], "raw_query": "", "body": None}]
    code, text = verdict(leaky, "anything")
    arm("planted unredacted Authorization -> VOID (exit 2), whatever is searched for",
        code == 2 and "headers.Authorization" in text)
    leaky[0]["headers"], leaky[0]["body"] = {}, {"deep": [{"apiKey": "RAW"}]}
    arm("planted unredacted credential nested in a body list -> VOID", verdict(leaky, "x")[0] == 2)
    leaky[0]["body"], leaky[0]["query"] = None, [["token", "RAW"]]
    arm("planted unredacted credential query pair -> VOID", verdict(leaky, "x")[0] == 2)

    print("self-test: the log itself is unreadable")
    empty = os.path.join(tmp, "empty.jsonl")
    open(empty, "w").close()
    void_arm("empty log is VOID, not 'nothing was sent'", lambda: load(empty))
    junk = os.path.join(tmp, "junk.jsonl")
    with open(junk, "w") as f:
        f.write(json.dumps(recs[0]) + "\nGET /x HTTP/1.1\n")
    void_arm("a non-record line (controller output mixed in) is VOID", lambda: load(junk))
    void_arm("a missing file is VOID", lambda: load(os.path.join(tmp, "nope")))
    nometh = os.path.join(tmp, "nomethod.json")
    with open(nometh, "w") as f:
        f.write('[{"path": "/x"}]')
    void_arm("a record without a method is VOID", lambda: load(nometh))
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main_find(empty, "x")
    arm("--find on the empty log exits 2", rc == 2)

    print("self-test: the committed evidence (evidence/requests-all.json)")
    ev = load(EVIDENCE)
    arm("evidence log is leak-clean", leaks(ev) == [])
    gets = [r for r in ev if r["method"] == "GET" and r["path"].endswith("/alertRules")]
    arm("evidence: the sentinel set on spec...alertInfo.serviceTypology reached a POST body",
        any(w == "body" and t.startswith("POST") for _, t, w in locate(ev, SENTINEL_SPEC)))
    arm("evidence: ... and is ABSENT from every findby GET (serviceTypology= is empty there)",
        all(SENTINEL_SPEC not in r["raw_query"] for r in gets)
        and gets[0]["raw_query"] == "api-version=1.0&serviceName=&serviceTypology=",
        gets[0]["raw_query"])
    arm("evidence control: a value set on the Configuration findby DID reach a findby GET",
        any("serviceTypology=CONFIG-TYPOLOGY-C1" in r["raw_query"] for r in gets))

    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all ' + 'arms ok'}")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["--self-test"]:
        sys.exit(self_test())
    if len(a) == 3 and a[1] == "--find":
        sys.exit(main_find(a[0], a[2]))
    sys.exit(__doc__)
