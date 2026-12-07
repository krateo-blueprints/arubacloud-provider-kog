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
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)            # -I drops the script dir from sys.path
import stub  # noqa: E402
import waits  # noqa: E402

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
        raw = r.get("body_raw")
        if isinstance(raw, str):
            for m in stub.RAW_SECRET.finditer(raw):
                if not REDACTED.match(m.group(2).strip("\"'")):
                    bad.append(f"#{n}.body_raw.{m.group(1).strip(chr(34) + chr(39) + ' :=')}")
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
                 ("body", json.dumps(r.get("body"), sort_keys=True)),
                 ("body_raw", r.get("body_raw") or "")]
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


def _call(port, method, path, headers=None, body=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=data,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:      # a refusal is an answer, not a harness failure
        return e.code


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

    print("self-test: log before parse (#241 a): a body that is not JSON must still be a record")
    log2 = os.path.join(tmp, "malformed.jsonl")
    garbage = b'{"metadata": {"name": "a"}, "properties": {"description": "SENT-MALFORMED-9d1", "password": "RAWPW9d2'
    with contextlib.redirect_stdout(io.StringIO()):
        stub.LOG = log2
        srv2 = stub.ThreadingHTTPServer(("127.0.0.1", 0), stub.H)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        p2 = srv2.server_address[1]
        st_bad = _call(p2, "PUT", "/projects/p1/providers/Aruba.Storage/images/x",
                       {"Content-Type": "application/json"}, raw=garbage)
        st_bad2 = _call(p2, "POST", f"{base}?api-version=1.0", {"Content-Type": "application/json"},
                        raw=b"not json at all")
        _call(p2, "GET", f"{base}")
        srv2.shutdown()
    raw2 = open(log2, encoding="utf-8").read()
    r2 = load(log2)
    arm("malformed PUT body: a record exists (the old code raised before writing it)",
        len(r2) == 3 and r2[0]["method"] == "PUT", f"records={len(r2)}")
    arm("malformed body is marked unparseable, with its byte count",
        r2[0].get("body_unparseable") is True and r2[0].get("body_bytes") == len(garbage)
        and r2[0]["body"] is None)
    arm("malformed body's text is kept, so a sentinel in it is FOUND (in body_raw)",
        verdict(r2, "SENT-MALFORMED-9d1")[0] == 0 and "in body_raw" in verdict(r2, "SENT-MALFORMED-9d1")[1])
    arm("malformed body: a credential-named value in the raw text is redacted, not logged",
        "RAWPW9d2" not in raw2 and leaks(r2) == [])
    arm("a POST the route cannot parse is a record too, answered 400 (not a dropped connection)",
        r2[1]["method"] == "POST" and r2[1]["status"] == 400 and st_bad2 == 400, f"status={st_bad2}")
    arm("a well-formed body is NOT marked unparseable", "body_unparseable" not in r2[2]
        and all("body_unparseable" not in r for r in recs))
    arm("planted unredacted credential in body_raw -> VOID (leak check covers the new field)",
        verdict([{"method": "PUT", "path": "/x", "headers": {}, "query": [], "raw_query": "",
                  "body": None, "body_unparseable": True, "body_raw": 'oops "password": "RAW'}], "x")[0] == 2)

    print("self-test: waits (#241 b): a condition, not a clock")
    rec_list = {"method": "GET", "path": base, "raw_query": "api-version=1.0"}
    arm("is_request: the exact list path matches",
        waits.is_request(rec_list, "GET", "/alertRules"))
    arm("is_request: a sub-path /alertRules/abc does NOT match (the old test's over-match)",
        not waits.is_request({**rec_list, "path": base + "/abc"}, "GET", "/alertRules"))
    arm("is_request: /alertRulesX does not match, nor does a different method",
        not waits.is_request({**rec_list, "path": base + "X"}, "GET", "/alertRules")
        and not waits.is_request({**rec_list, "method": "POST"}, "GET", "/alertRules"))
    arm("is_request: query_has is honoured",
        waits.is_request(rec_list, "GET", "/alertRules", "api-version=1.0")
        and not waits.is_request(rec_list, "GET", "/alertRules", "api-version=9.9"))

    class FakeClock:
        def __init__(self):
            self.t, self.sleeps = 0.0, 0

        def now(self):
            return self.t

        def sleep(self, s):
            self.t += s
            self.sleeps += 1

    fc = FakeClock()
    arrive_at = 37.0                    # the awaited request lands LATE, long after any fixed 8s
    fetch = lambda: ([{"method": "PUT", "path": "/x", "raw_query": ""}] if fc.t >= arrive_at else [])
    got, met = waits.wait_until(fetch, lambda rs: any(r["method"] == "PUT" for r in rs),
                                timeout=120, step=4, clock=fc.now, sleep=fc.sleep)
    arm("wait_until: a request that arrives at t=37s is waited for (a fixed 8s sleep would miss it)",
        met and len(got) == 1 and fc.t >= arrive_at, f"returned at t={fc.t}")
    fc2 = FakeClock()
    got, met = waits.wait_until(lambda: [], lambda rs: bool(rs), timeout=20, step=4,
                                clock=fc2.now, sleep=fc2.sleep)
    arm("wait_until: a condition that never holds returns met=False (timeout is not 'not sent')",
        met is False and got == [] and fc2.t >= 20)
    fc3 = FakeClock()
    got, met = waits.wait_until(lambda: [1], lambda rs: bool(rs), timeout=20, step=4,
                                clock=fc3.now, sleep=fc3.sleep)
    arm("wait_until: an already-true condition returns at once without sleeping",
        met and fc3.sleeps == 0)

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
