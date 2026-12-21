#!/usr/bin/env python3
"""Stand-in for the Aruba metering API. NOT the real API; it answers from memory only.

Logs every request as one JSON object per line on stdout (the driver collects it with
`kubectl logs`) and to $LOG (default /tmp/requests.jsonl). Header values that could carry a
credential, and query/body values under credential-looking names, are replaced by their byte
length before anything is written: the secret never reaches a log line.

Response shapes follow openapi/metering.json (StandardAlertResponse for the list, AlertInfo-ish
for create). State is in memory only.
"""
import json, os, re, sys, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qsl

LOG = os.environ.get("LOG", "/tmp/requests.jsonl")
SENSITIVE = re.compile(r"authorization|token|secret|password|api[-_]?key|cookie|credential", re.I)
IMGS = {}   # id -> stored Image (Aruba.Storage, used by the #201 update-body measurement)
DRIFT_DESC = os.environ.get("DRIFT_DESC", "STUB-DRIFTED-DESCRIPTION")  # what GET-by-id reports for properties.description
IMG_LIST_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Storage/images$")
IMG_ONE_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Storage/images/([^/]+)$")
# Table-driven kinds (#201, prune_kinds.py): [{"coll": path template, "drift": {dotted: value}}],
# loaded from $KINDS_FILE if present. {x} segments are wildcards. Absent file: no generic routes.
GENERIC = []
if os.path.exists(os.environ.get("KINDS_FILE", "/src/kinds.json")):
    for _k in json.load(open(os.environ.get("KINDS_FILE", "/src/kinds.json"))):
        _c = re.sub(r"\\\{[^/]*?\\\}", "[^/]+", re.escape(_k["coll"]))
        GENERIC.append({"list": re.compile("^" + _c + "$"), "one": re.compile("^" + _c + "/([^/]+)$"),
                        "drift": _k.get("drift") or {}, "items": {}})
ITEMS = {}  # id -> stored item (the POSTed body, reshaped like AlertRulesDto)
LIST_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Insight/alertRules$")
ONE_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Insight/alertRules/([^/]+)$")


def list_page(vals, path, q):
    """A list response windowed as Aruba windows it: 50 items, `limit` lowers that and never
    raises it, `offset` skips items, `total` counts the whole collection."""
    start, size = int(q.get("offset") or 0), min(int(q.get("limit") or 50), 50)
    return {"total": len(vals), "self": path, "values": vals[start:start + size]}


def red(v):
    return f"<redacted:{len(str(v).encode())}B>"


def scrub(o):
    if isinstance(o, dict):
        return {k: (red(v) if SENSITIVE.search(k) else scrub(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [scrub(x) for x in o]
    return o


def scrub_raw_query(qs):
    """Raw query string with the value of every credential-named parameter replaced. Uses the
    SAME predicate as the parsed `query` list (SENSITIVE), so the two cannot disagree."""
    out = []
    for part in qs.split("&"):
        name, eq, _ = part.partition("=")
        out.append(f"{name}=<redacted>" if eq and SENSITIVE.search(name) else part)
    return "&".join(out)


RAW_SECRET = re.compile(r"""(["']?[\w.-]*(?:authorization|token|secret|password|api[-_]?key|cookie|credential)[\w.-]*["']?\s*[:=]\s*)("[^"]*"?|'[^']*'?|[^&,;\s}\]]*)""", re.I)


def scrub_raw_body(raw):
    """Text of a body that is not valid JSON, with the value after any credential-looking name
    replaced. Best effort (a secret not preceded by such a name survives, like one in a URL path);
    capture.leaks() re-checks it with the same pattern."""
    text = raw.decode("utf-8", "replace")
    return RAW_SECRET.sub(lambda m: m.group(1) + red(m.group(2)), text)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        sp = urlsplit(self.path)
        q = [(k, red(v) if SENSITIVE.search(k) else v) for k, v in parse_qsl(sp.query, keep_blank_values=True)]
        # The raw bytes are already in hand. Parse AFTER, and never let a parse failure stop the
        # record: a request that is not valid JSON is logged, marked unparseable, with its (scrubbed)
        # text kept, so "it sent garbage" can never read as "it sent nothing" (#241).
        body, unparseable = None, False
        if raw:
            try:
                body = scrub(json.loads(raw))
            except Exception:
                unparseable = True
        rec = {
            "t": time.strftime("%H:%M:%S"),
            "method": self.command,
            "path": sp.path,
            "raw_query": scrub_raw_query(sp.query),
            "query": q,
            "headers": {k: (red(v) if SENSITIVE.search(k) else v) for k, v in self.headers.items()},
            "body": body,
        }
        if unparseable:
            rec["body_unparseable"] = True
            rec["body_bytes"] = len(raw)
            rec["body_raw"] = scrub_raw_body(raw)
        try:
            status, out = self.route(sp.path, dict(parse_qsl(sp.query)), raw)
        except Exception as e:                      # a route that cannot cope is still a record
            status, out = 400, {"title": f"stub: route failed: {type(e).__name__}", "status": 400}
        rec["status"] = status
        line = json.dumps(rec, sort_keys=True)
        print(line, flush=True)
        with open(LOG, "a") as f:
            f.write(line + "\n")
        data = json.dumps(out).encode() if out is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route_image(self, path, q, raw):
        """Aruba.Storage images, shaped like ImageResponseDto/ImageListResponseDto. The drift is
        PLANTED at create time: GET-by-id reports DRIFT_DESC for properties.description, so the
        controller sees a difference and issues an update. A PUT stores the body it received
        (so the item then converges and the update is not re-sent forever)."""
        m = IMG_LIST_RE.match(path)
        if m and self.command == "GET":
            vals = list(IMGS.values())
            return 200, list_page(vals, path, q)
        if m and self.command == "POST":
            b = json.loads(raw or b"{}")
            i = "img-" + uuid.uuid4().hex[:10]
            md = dict(b.get("metadata") or {})
            md.update({"id": i, "uri": f"{path}/{i}", "project": {"id": m.group(1)}})
            props = json.loads(json.dumps(b.get("properties") or {}))
            props["description"] = DRIFT_DESC
            IMGS[i] = {"metadata": md, "status": {"state": "Active"}, "properties": props}
            return 201, IMGS[i]
        m = IMG_ONE_RE.match(path)
        if m:
            i = m.group(2)
            if i not in IMGS:
                return 404, {"title": "Not Found", "status": 404}
            if self.command == "GET":
                return 200, IMGS[i]
            if self.command in ("PUT", "PATCH"):
                b = json.loads(raw or b"{}")
                IMGS[i]["properties"].update(b.get("properties") or {})
                return 200, IMGS[i]
            if self.command == "DELETE":
                IMGS.pop(i, None)
                return 200, None
        return None

    def route_generic(self, path, q, raw):
        """Any kind in the KINDS table. Create stores the POSTed body shaped like the vendor's
        *ResponseDto (metadata + status.state Active + properties) with the table's DRIFT applied,
        so GET-by-id differs from the spec and the controller issues an update. A PUT merges the
        body it received (shallow, per section) so the item then converges."""
        for g in GENERIC:
            m = g["list"].match(path)
            if m and self.command == "GET":
                vals = list(g["items"].values())
                return 200, list_page(vals, path, q)
            if m and self.command == "POST":
                b = json.loads(raw or b"{}")
                i = "g-" + uuid.uuid4().hex[:10]
                md = json.loads(json.dumps(b.get("metadata") or {}))
                md.update({"id": i, "uri": f"{path}/{i}", "project": {"id": "stub-project"}})
                item = {"metadata": md, "status": {"state": "Active"},
                        "properties": json.loads(json.dumps(b.get("properties") or {}))}
                for dotted, val in g["drift"].items():
                    cur = item
                    parts = dotted.split(".")
                    for p in parts[:-1]:
                        cur = cur.setdefault(p, {})
                    cur[parts[-1]] = val
                g["items"][i] = item
                return 201, item
            m = g["one"].match(path)
            if m:
                i = m.group(1)
                if i not in g["items"]:
                    return 404, {"title": "Not Found", "status": 404}
                if self.command == "GET":
                    return 200, g["items"][i]
                if self.command in ("PUT", "PATCH"):
                    b = json.loads(raw or b"{}")
                    for sec in ("metadata", "properties"):
                        g["items"][i].setdefault(sec, {}).update(b.get(sec) or {})
                    return 200, g["items"][i]
                if self.command == "DELETE":
                    g["items"].pop(i, None)
                    return 200, None
        return None

    def route(self, path, q, raw):
        r = self.route_image(path, q, raw)
        if r is not None:
            return r
        r = self.route_generic(path, q, raw)
        if r is not None:
            return r
        m = LIST_RE.match(path)
        if m and self.command == "GET":
            vals = list(ITEMS.values())
            return 200, list_page(vals, path, q)
        if m and self.command == "POST":
            b = json.loads(raw or b"{}")
            i = uuid.uuid4().hex[:12]
            name = (b.get("metadata") or {}).get("name")
            ITEMS[i] = {"id": i, "request": {"name": name}, "alertModel": {}, "resourceVersion": "1"}
            return 201, {"id": i, "name": name}
        m = ONE_RE.match(path)
        if m:
            i = m.group(2)
            if self.command == "GET":
                return (200, ITEMS[i]) if i in ITEMS else (404, {"title": "Not Found", "status": 404})
            if self.command == "PUT":
                return (200, ITEMS[i]) if i in ITEMS else (404, {"title": "Not Found", "status": 404})
            if self.command == "DELETE":
                ITEMS.pop(i, None)
                return 200, None
        return 404, {"title": "stub: no such route", "status": 404}

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _go


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), H).serve_forever()
