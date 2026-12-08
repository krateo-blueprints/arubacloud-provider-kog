#!/usr/bin/env python3
"""Stand-in for Aruba, for the #198 controller-half run (status_fields.py). NOT the real API.

It extends stub.py's handler (same request log, same credential redaction) with ONE behaviour per
custom resource, chosen by the SUFFIX of the resource name the controller POSTs (`<kind>-<mode>`).
The same kind therefore carries a positive arm and a negative arm on one controller and one stub.

  ok       POST succeeds; the item reads back state Active and carries NO status.error / failureReason
  failget  POST succeeds; the item reads back state Failed WITH status.failureReason (string) and
           status.error {message, reason} -- the shape the OAS declares (StatusResponseDto)
  p400     POST fails: 400, an RFC 7807 problem-details body (no resource is ever stored)
  p500     POST fails: 500, a body that carries the DECLARED paths (status.failureReason, status.error)
  p503     POST fails: 503, a body with TOP-LEVEL `error` / `failureReason` / `message` keys
  noid     POST succeeds; the item is stored WITHOUT metadata.id (negative control for the identifier)

Every sentinel string embeds the KIND, so a value on a CR can only have come from that kind's arm.
The item id is deterministic (`stub-id-<name>`), so a status.metadata.id on a CR can be checked against
what this stub issued. A kind may be PRESEEDED with named items (a kind with no create verb can only
be observed, never created).

What this proves: the controller's reaction to a response that CONTAINS (or lacks) a field. It proves
nothing about what Aruba sends.
"""
import json
import os
import re
import sys

import stub

MODES = ("ok", "failget", "p400", "p500", "p503", "noid")
TABLE = []      # one entry per kind: kind, coll, list/one regexes, items


def mode_of(name):
    tail = (name or "").rsplit("-", 1)[-1]
    return tail if tail in MODES else "ok"


def sentinels(kind):
    """The exact strings this stub plants for `kind`; status_fields.py looks for the same ones."""
    return {"failget_reason": f"STUB-FAILURE-REASON-{kind}",
            "failget_error_message": f"STUB-ERROR-MESSAGE-{kind}",
            "failget_error_reason": f"STUB-ERROR-REASON-{kind}",
            "p400": f"STUB-POST400-DETAIL-{kind}",
            "p500_reason": f"STUB-POST500-REASON-{kind}",
            "p500_error_message": f"STUB-POST500-MESSAGE-{kind}",
            "p503_error": f"STUB-POST503-ERROR-{kind}",
            "p503_reason": f"STUB-POST503-REASON-{kind}"}


def item_id(name):
    return f"stub-id-{name}"


def make_item(kind, name, mode, props, uri_base):
    i = item_id(name)
    md = {"name": name, "id": i, "uri": f"{uri_base}/{i}", "project": {"id": "stub-project"}}
    if mode == "noid":
        md.pop("id")
    status = {"state": "Active"}
    if mode == "failget":
        s = sentinels(kind)
        status = {"state": "Failed", "failureReason": s["failget_reason"],
                  "error": {"message": s["failget_error_message"], "reason": s["failget_error_reason"]}}
    return i, {"metadata": md, "status": status, "properties": props}


def post_failure(kind, mode):
    s = sentinels(kind)
    if mode == "p400":
        return 400, {"type": "https://tools.ietf.org/html/rfc7231#section-6.5.1", "title": "Bad Request",
                     "status": 400, "detail": s["p400"], "errors": {"properties": [s["p400"]]}}
    if mode == "p500":
        return 500, {"status": {"state": "Failed", "failureReason": s["p500_reason"],
                                "error": {"message": s["p500_error_message"], "reason": s["p500_reason"]}}}
    if mode == "p503":
        return 503, {"error": s["p503_error"], "failureReason": s["p503_reason"], "message": s["p503_error"]}
    return None


def init(rows):
    """rows: [{kind, coll, preseed: [name, ...]}]. Rebuilds the table (the self-test calls it again)."""
    TABLE.clear()
    for k in rows:
        c = re.sub(r"\\\{[^/]*?\\\}", "[^/]+", re.escape(k["coll"]))
        t = {"kind": k["kind"], "coll": k["coll"], "list": re.compile("^" + c + "$"),
             "one": re.compile("^" + c + "/([^/]+)$"), "items": {}}
        TABLE.append(t)
        for name in k.get("preseed") or []:
            i, it = make_item(k["kind"], name, mode_of(name), {}, k["coll"])
            t["items"][i] = it


class S(stub.H):
    def route(self, path, q, raw):
        for t in TABLE:
            m = t["list"].match(path)
            if m and self.command == "GET":
                vals = list(t["items"].values())
                return 200, {"total": len(vals), "self": path, "values": vals}
            if m and self.command == "POST":
                b = json.loads(raw or b"{}")
                name = (b.get("metadata") or {}).get("name")
                mode = mode_of(name)
                fail = post_failure(t["kind"], mode)
                if fail:
                    return fail
                i, it = make_item(t["kind"], name, mode, json.loads(json.dumps(b.get("properties") or {})), path)
                t["items"][i] = it
                return 201, it
            m = t["one"].match(path)
            if m:
                i = m.group(1)
                if i not in t["items"]:
                    return 404, {"title": "Not Found", "status": 404}
                if self.command == "GET":
                    return 200, t["items"][i]
                if self.command in ("PUT", "PATCH"):
                    b = json.loads(raw or b"{}")
                    for sec in ("metadata", "properties"):
                        t["items"][i].setdefault(sec, {}).update(b.get(sec) or {})
                    return 200, t["items"][i]
                if self.command == "DELETE":
                    t["items"].pop(i, None)
                    return 200, None
        return super().route(path, q, raw)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = stub.H._go


if __name__ == "__main__":
    init(json.load(open(os.environ.get("STATUS_KINDS_FILE", "/src/status_kinds.json"))))
    stub.ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), S).serve_forever()
