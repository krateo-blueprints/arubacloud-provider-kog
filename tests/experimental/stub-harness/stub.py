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
ITEMS = {}  # id -> stored item (the POSTed body, reshaped like AlertRulesDto)
LIST_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Insight/alertRules$")
ONE_RE = re.compile(r"^/projects/([^/]+)/providers/Aruba\.Insight/alertRules/([^/]+)$")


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


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        sp = urlsplit(self.path)
        q = [(k, red(v) if SENSITIVE.search(k) else v) for k, v in parse_qsl(sp.query, keep_blank_values=True)]
        try:
            body = scrub(json.loads(raw)) if raw else None
        except Exception:
            body = f"<non-json {len(raw)}B>"
        rec = {
            "t": time.strftime("%H:%M:%S"),
            "method": self.command,
            "path": sp.path,
            "raw_query": scrub_raw_query(sp.query),
            "query": q,
            "headers": {k: (red(v) if SENSITIVE.search(k) else v) for k, v in self.headers.items()},
            "body": body,
        }
        status, out = self.route(sp.path, dict(parse_qsl(sp.query)), raw)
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

    def route(self, path, q, raw):
        m = LIST_RE.match(path)
        if m and self.command == "GET":
            vals = list(ITEMS.values())
            return 200, {"total": len(vals), "self": path, "values": vals}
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
