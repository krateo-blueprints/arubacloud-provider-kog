#!/usr/bin/env python3
"""#198, CONTROLLER HALF ONLY: does the pinned controller populate the declared status fields from a
stub response that contains them, and leave them empty when the stub response does not?

    heavy.sh python3 status_fields.py all REPO OUTDIR [--keep]  # kind + oasgen + 28 kinds + stub + CRs + guard + teardown
    python3 status_fields.py finish REPO OUTDIR         # kubectl only, after `all --keep`; then `down`
    python3 status_fields.py down                       # delete the cluster and verify it is gone
    python3 -I status_fields.py judge OUTDIR            # offline: evidence -> results.json + results.md
    python3 -I status_fields.py --self-test             # offline: no cluster, no docker

WHAT THIS IS NOT. A stub proves "the controller populates this field GIVEN A RESPONSE THAT CONTAINS
IT". It does NOT prove Aruba sends it: this vendor returns `nodecidr` for a declared `nodeCidr` and
transmits `linkedResources`, which no document declares. #198's acceptance (observed against a live
install, or reclassified with a reason) is therefore NOT met by anything here, and stays open.

SCOPE: 64 of #198's 76 unobserved declarations = 55 failure-only (`status.error`, `status.failureReason`,
28 kinds) + 9 `metadata.id` of unread parameterless kinds. The counts are computed from the
declarations (scripts/status_field_reachability.py), not typed here; a different count is a finding.

ONE cluster, ONE stub, one controller per kind, and several CRs PER KIND whose name suffix selects what
the stub does (status_stub.py): the positive and the negative arm of each field therefore run on the
same controller, in the same minute. Per group:
  failure-only   positive: `-failget` (create succeeds; the item reads back Failed WITH the fields)
                 negative: `-ok`      (create succeeds; the item carries NO error/failureReason)
                 plus the create-FAILS arms the task asked for: `-p400` `-p500` `-p503`, recorded
                 per field, never folded into the verdict (a failed POST stores no resource)
  identifier     positive: `-ok`   -> status.metadata.id must equal the id the stub issued
                 negative: `-noid` -> the stub omits metadata.id; status.metadata.id must stay empty
EMPTY BECAUSE THE STUB DID NOT SEND IT (the control arms) is kept apart from EMPTY BECAUSE THE
CONTROLLER/CRD CANNOT HOLD IT (EMPTY-STUB-SENT), and a field whose arms did not settle is VOID.
"""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import yaml  # noqa: E402
import harness  # noqa: E402
from waits import wait_until  # noqa: E402

CL = os.environ.get("STATUS_FIELDS_CLUSTER") or "kog-status-fields"
CTX = f"kind-{CL}"
K = ["kubectl", "--context", CTX]
STUB_URL = "http://aruba-stub.aruba-stub.svc.cluster.local:8080"
GROUP_API = "arubacloud.ogen.krateo.io"
FAILURE_FIELDS = ("status.error", "status.failureReason")
FAIL_ARMS = ("p400", "p500", "p503")
EVIDENCE_NAME = "evidence-status-fields"


# ------------------------------------------------------------------ scope and plan (offline, from the declarations)
def _reach():
    import status_field_reachability as sfr
    return sfr


def scope(root=ROOT):
    """{(kind, field): group} for the 64 in-scope declarations, plus the counts around them. FAILURE rows are the
    55; UNREAD rows (identifiers of unread parameterless kinds) are the 9. Computed, never typed."""
    sfr = _reach()
    rows = sfr.classify(sfr.measure(root))
    by = {}
    for kind, fld, g, _fact in rows:
        by[(kind, fld)] = g
    counts = {g: sum(1 for v in by.values() if v == g) for g in ("OBSERVED", "FAILURE", "UNREAD", "VENDOR", "PARENT", "UNREACHABLE")}
    return by, counts


def plan(root=ROOT, by=None):
    """One row per in-scope KIND: how to route it in the stub and which arms it gets."""
    by = by if by is not None else scope(root)[0]
    kinds = sorted({k for (k, _f), g in by.items() if g in ("FAILURE", "UNREAD")})
    rows = []
    import glob
    for f in sorted(glob.glob(os.path.join(root, "restdefinitions", "*", "*.yaml"))):
        rd = yaml.safe_load(open(f))
        r = rd["spec"]["resource"]
        if r["kind"] not in kinds:
            continue
        vs = {v["action"]: v for v in r["verbsDescription"]}
        cms = set()
        for text in re.findall(r"configmap://krateo-system/([^/\s]+)/", open(f).read()):
            cms.add(text)
        ident = sorted(fld for (k, fld), g in by.items() if k == r["kind"] and g == "UNREAD")
        has_create = "create" in vs
        arms = ["ok", "failget"] + (list(FAIL_ARMS) if has_create else []) + (["noid"] if ident else [])
        rows.append({"kind": r["kind"], "prov": os.path.basename(os.path.dirname(f)), "rd": os.path.splitext(os.path.basename(f))[0],
                     "rdname": rd["metadata"]["name"], "coll": vs["findby"]["path"], "has_create": has_create,
                     "failure_fields": sorted(fld for (k, fld), g in by.items() if k == r["kind"] and g == "FAILURE"),
                     "identifier_fields": ident, "arms": arms, "configmaps": sorted(cms),
                     "preseed": [] if has_create else [f"{r['kind'].lower()}-{a}" for a in arms]})
    if sorted(x["kind"] for x in rows) != kinds:
        raise SystemExit(f"plan: kinds {sorted(set(kinds) - {x['kind'] for x in rows})} have no RestDefinition")
    return rows


def cr_name(kind, arm):
    return f"{kind.lower()}-{arm}"


# ------------------------------------------------------------------ CRD-guided spec filling (offline-testable)
def merged(s):
    """Merge `allOf` members into one schema: `.properties` on these kinds is itself an allOf wrapper."""
    s = dict(s or {})
    for sub in s.pop("allOf", None) or []:
        sub = merged(sub)
        for k, v in sub.items():
            if k == "properties":
                s["properties"] = {**v, **s.get("properties", {})}
            elif k == "required":
                s["required"] = sorted(set(s.get("required", [])) | set(v))
            else:
                s.setdefault(k, v)
    return s


def leaf(sch, path):
    sch = merged(sch)
    if sch.get("enum"):
        return sch["enum"][0]
    t = sch.get("type")
    if t == "integer":
        return int(max(1, sch.get("minimum", 1)))
    if t == "number":
        return float(max(1, sch.get("minimum", 1)))
    if t == "boolean":
        return False
    if t == "object" or sch.get("properties"):
        return {k: leaf(v, path + [k]) for k, v in sch.get("properties", {}).items() if k in sch.get("required", [])}
    if t == "array":
        return []
    return "stub-" + (path[-1] if path else "value")


def fill(v, sch, path):
    sch = merged(sch)
    if isinstance(v, dict):
        props = sch.get("properties", {})
        out = {k: fill(x, props.get(k), path + [k]) for k, x in v.items()}
        for r in sch.get("required", []):
            if r not in out and r in props:
                out[r] = leaf(props[r], path + [r])
        return out
    if isinstance(v, list):
        return [fill(x, sch.get("items"), path + ["[]"]) for x in v]
    if isinstance(v, str) and v.startswith("REPLACE"):
        return leaf(sch, path)
    if isinstance(v, (int, float)) and not isinstance(v, bool) and "minimum" in sch and v < sch["minimum"]:
        return sch["minimum"]
    return v


def build_cr(sample, crd_spec_schema, kind, arm):
    """The CR for one arm: the repo's own sample, REPLACE placeholders filled from the CRD schema (enum -> first
    member, integer -> 1, string -> stub-<key>), the name set to the arm's name. No credential anywhere."""
    name = cr_name(kind, arm)
    spec = fill(sample["spec"], crd_spec_schema, ["spec"])
    spec["projectId"] = "stub-project"
    spec.setdefault("metadata", {})["name"] = name
    return {"apiVersion": sample["apiVersion"], "kind": kind,
            "metadata": {"name": name, "namespace": "default"}, "spec": spec}


# ------------------------------------------------------------------ judging (pure functions over the CRs)
def walk(o, path=()):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from walk(v, path + (k,))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from walk(v, path + (str(i),))
    else:
        yield path, o


def status_leaves(cr):
    st = {k: v for k, v in ((cr or {}).get("status") or {}).items() if k != "conditions"}
    return list(walk(st))


def found_at(cr, sentinel):
    """Dotted CR paths (outside conditions) whose value contains `sentinel`."""
    return [".".join(p) for p, v in status_leaves(cr) if isinstance(v, str) and sentinel in v]


def nonempty_failure_keys(cr):
    """Dotted status paths (outside conditions) that carry an `error` / `failureReason` component with a value.
    A default, a placeholder or a copy of something else shows up here whatever its text."""
    return [".".join(p) for p, v in status_leaves(cr)
            if any(c in ("error", "failureReason") for c in p) and v not in (None, "", [], {})]


def in_conditions(cr, sentinel):
    return any(sentinel in (c.get("message") or "") for c in ((cr or {}).get("status") or {}).get("conditions", []))


def cond_types(cr):
    return {c.get("type"): c.get("status") for c in ((cr or {}).get("status") or {}).get("conditions", [])}


def observed(cr):
    """The controller reached the resource and read it back (Observed=True or Ready=True): only then is an empty
    field a statement about the field rather than about a reconcile that never got that far. A CR whose Ready is
    Unknown with reason ObserveFailed (the first run: the per-kind authsecrets Role did not exist yet) is NOT observed."""
    t = cond_types(cr) if cr else {}
    return t.get("Observed") == "True" or t.get("Ready") == "True"


def _sent(kind):
    import status_stub
    return status_stub.sentinels(kind)


def field_sentinels(kind, field):
    s = _sent(kind)
    if field == "status.failureReason":
        return {"failget": s["failget_reason"], "p400": s["p400"], "p500": s["p500_reason"], "p503": s["p503_reason"]}
    return {"failget": s["failget_error_message"], "p400": s["p400"], "p500": s["p500_error_message"], "p503": s["p503_error"]}


def judge_failure(kind, field, crs, post_seen=None):
    """crs: {arm: live CR dict or None (rejected / absent)}. Verdict for ONE declared failure-only field."""
    sen = field_sentinels(kind, field)
    pos, neg = crs.get("failget"), crs.get("ok")
    v = {"kind": kind, "field": field, "group": "FAILURE", "positive_arm": "failget", "negative_arm": "ok"}
    v["create_fails"] = {}
    for a in FAIL_ARMS:
        if a not in crs:
            v["create_fails"][a] = "no create verb: not exercised"
            continue
        c = crs[a]
        if c is None:
            v["create_fails"][a] = "VOID: CR absent or rejected"
        elif post_seen is not None and not post_seen.get(cr_name(kind, a)):
            v["create_fails"][a] = "VOID: the stub never saw the POST"
        else:
            hit, keys = found_at(c, sen[a]), nonempty_failure_keys(c)
            v["create_fails"][a] = ("POPULATED at " + ",".join(hit)) if hit else (
                "empty" + (f"; non-empty error keys {keys}" if keys else "") + ("; text only in a condition message" if in_conditions(c, sen[a]) else ""))
    if not observed(pos) or not observed(neg):
        v["verdict"] = "VOID"
        v["why"] = "the " + ("positive" if not observed(pos) else "negative") + " arm was never observed by the controller"
        return v
    hit = found_at(pos, sen["failget"])
    dirty = nonempty_failure_keys(neg)
    v["negative_clean"] = not dirty
    v["found_at"] = hit
    if dirty:
        v["verdict"] = "CONTROL-FAILED"
        v["why"] = f"the arm whose create succeeded carries non-empty {dirty}: a populated field here could be a default"
    elif hit:
        v["verdict"] = "POPULATED"
        v["why"] = "the stub sent it in the failget arm and it landed at " + ",".join(hit) + "; the ok arm stayed empty"
    else:
        v["verdict"] = "EMPTY-STUB-SENT"
        v["why"] = "the stub DID send it in the failget arm and no status path holds it: the controller or the CRD does not carry it"
    return v


def judge_identifier(kind, field, crs, stub_id):
    """ONE declared `metadata.id` of an unread parameterless kind. stub_id(name) is the id the stub issued."""
    pos, neg = crs.get("ok"), crs.get("noid")
    v = {"kind": kind, "field": field, "group": "UNREAD", "positive_arm": "ok", "negative_arm": "noid"}
    if not observed(pos) or not observed(neg):
        v["verdict"] = "VOID"
        v["why"] = "the " + ("positive" if not observed(pos) else "negative") + " arm was never observed by the controller"
        return v
    got = ((pos.get("status") or {}).get("metadata") or {}).get("id")
    absent = ((neg.get("status") or {}).get("metadata") or {}).get("id")
    v["lifted"] = got
    v["negative_value"] = absent
    if absent not in (None, ""):
        v["verdict"] = "CONTROL-FAILED"
        v["why"] = f"the stub omitted metadata.id and status.metadata.id is {absent!r}: a populated field could be a default"
    elif got == stub_id(cr_name(kind, "ok")):
        v["verdict"] = "POPULATED"
        v["why"] = "status.metadata.id equals the id the stub issued; with the id omitted (noid arm) it stayed empty"
    elif got in (None, ""):
        v["verdict"] = "EMPTY-STUB-SENT"
        v["why"] = "the stub sent metadata.id and status.metadata.id is empty"
    else:
        v["verdict"] = "MISMATCH"
        v["why"] = f"status.metadata.id is {got!r}, not what the stub issued"
    return v


def crd_keys(crd_status_schema):
    """Every property name anywhere in the CRD's status schema (allOf merged)."""
    out = set()

    def rec(s):
        s = merged(s)
        for k, v in s.get("properties", {}).items():
            out.add(k)
            rec(v)
        if s.get("items"):
            rec(s["items"])
    rec(crd_status_schema or {})
    return out


def judge_all(plan_rows, crs_by, scope_by, post_seen=None, crd_status=None):
    import status_stub
    results = []
    for p in plan_rows:
        crs = {a: crs_by.get(cr_name(p["kind"], a)) for a in p["arms"]}
        for f in p["failure_fields"]:
            r = judge_failure(p["kind"], f, crs, post_seen)
            if crd_status is not None and r["verdict"] == "EMPTY-STUB-SENT":
                r["crd_status_declares"] = f.split(".")[-1] in crd_keys(crd_status.get(p["kind"]))
            results.append(r)
        for f in p["identifier_fields"]:
            results.append(judge_identifier(p["kind"], f, crs, status_stub.item_id))
    return results


def markdown(results):
    out = ["| Declaration | Kind | Verdict | Positive arm | Negative arm | Create-fails (400 / 500 / 503) |", "|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda x: (x["group"], x["kind"], x["field"])):
        cf = " / ".join(r["create_fails"].get(a, "-").split(";")[0] if r["group"] == "FAILURE" else "-" for a in FAIL_ARMS) if r["group"] == "FAILURE" else "-"
        out.append(f"| `{r['field']}` | `{r['kind']}` | {r['verdict']} | `{r['positive_arm']}` | `{r['negative_arm']}` | {cf} |")
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ cluster driver (HEAVY: wrap `all` in heavy.sh)
def sh(*a, inp=None, check=True, quiet=False):
    if not quiet:
        print("+", " ".join(a)[:160], flush=True)
    r = subprocess.run(a, input=inp, text=True, capture_output=True)
    if r.stdout.strip() and not quiet:
        print(r.stdout.strip()[-800:])
    if r.returncode and check:
        print(r.stderr[-1500:])
        raise SystemExit(f"failed: {a[:4]}")
    return r


def kube_json(*a):
    r = sh(*K, *a, "-o", "json", check=False, quiet=True)
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"items": []}


def up(repo, rows):
    oasgen, node = harness.read_pins_from_repo(repo)     # VOIDs on a pin it cannot read
    print(f"pins: OASGEN_VERSION={oasgen} KIND_NODE_IMAGE={node}")
    sh("kind", "create", "cluster", "--name", CL, "--image", node, "--wait", "120s")
    for name in ("oasgen-provider-crds", "oasgen-provider"):
        sh("helm", "--kube-context", CTX, "install", name, f"oci://ghcr.io/krateo-platformops/charts/{name}",
           "--version", oasgen, "--namespace", "krateo-system", "--create-namespace", "--wait", "--timeout", "5m")
    for cm in sorted({c for r in rows for c in r["configmaps"]}):
        stem = cm.replace("arubacloud-", "").replace("-openapi", "")
        sh(*K, "apply", "--server-side", "-n", "krateo-system", "-f", f"{repo}/configmaps/{stem}-openapi.yaml")
    for r in rows:
        rd = yaml.safe_load(open(f"{repo}/restdefinitions/{r['prov']}/{r['rd']}.yaml"))
        if rd["spec"]["resource"]["kind"] != r["kind"]:
            raise SystemExit(f"plan row {r['kind']} does not match its RestDefinition file")
        rd["spec"]["serverURL"] = STUB_URL
        sh(*K, "apply", "-n", "krateo-system", "-f", "-", inp=yaml.safe_dump(rd))


def deploy_stub(out, rows):
    sh("docker", "pull", "-q", "python:3.12-alpine", check=False)
    # Only saves a pull: it fails with a containerd image store, and the node then pulls the image itself.
    sh("kind", "load", "docker-image", "python:3.12-alpine", "--name", CL, check=False)
    sh(*K, "create", "ns", "aruba-stub", check=False)
    sh(*K, "-n", "aruba-stub", "delete", "configmap", "stub-src", check=False)
    kinds = [{"kind": r["kind"], "coll": r["coll"], "preseed": r["preseed"]} for r in rows]
    open(f"{out}/status_kinds.json", "w").write(json.dumps(kinds, indent=1))
    sh(*K, "-n", "aruba-stub", "create", "configmap", "stub-src", f"--from-file=stub.py={HERE}/stub.py",
       f"--from-file=status_stub.py={HERE}/status_stub.py", f"--from-file=status_kinds.json={out}/status_kinds.json")
    sh(*K, "apply", "-f", "-", inp="""
apiVersion: apps/v1
kind: Deployment
metadata: {name: aruba-stub, namespace: aruba-stub}
spec:
  replicas: 1
  selector: {matchLabels: {app: aruba-stub}}
  template:
    metadata: {labels: {app: aruba-stub}}
    spec:
      containers:
      - name: stub
        image: python:3.12-alpine
        imagePullPolicy: IfNotPresent
        command: [python3, -u, /src/status_stub.py, "8080"]
        volumeMounts: [{name: src, mountPath: /src}]
      volumes: [{name: src, configMap: {name: stub-src}}]
---
apiVersion: v1
kind: Service
metadata: {name: aruba-stub, namespace: aruba-stub}
spec:
  selector: {app: aruba-stub}
  ports: [{port: 8080, targetPort: 8080}]
""")
    sh(*K, "-n", "aruba-stub", "rollout", "status", "deploy/aruba-stub", "--timeout=120s")


NONRECORD = []      # stub-log lines that are not request records (the stdlib server's own tracebacks)


def stub_lines():
    """Every JSON record the stub logged. A fetch that does not decode (a log read torn mid-write was seen once) is
    RETRIED; after 4 tries it raises. An undecodable fragment is never skipped: a skipped record is a missed request."""
    import time
    bad = None
    for attempt in range(4):
        out = sh(*K, "-n", "aruba-stub", "logs", "deploy/aruba-stub", "--tail=-1", check=False, quiet=True).stdout
        dec, recs, bad = json.JSONDecoder(), [], None
        NONRECORD.clear()
        for x in out.splitlines():
            # The stub PRINTS a record before it writes the response, so a client that drops the connection (the host
            # ran at load 60) makes socketserver print a traceback AFTER the record. Such lines are not records and no
            # record is lost with them; they are kept in NONRECORD and saved, never silently skipped. A line that
            # STARTS a record (`{`) but does not decode stays fatal, after a re-read.
            if not x.startswith("{"):
                NONRECORD.append(x)
                continue
            i = 0
            while i < len(x):
                if x[i] != "{":
                    bad = x[i:i + 80]
                    break
                try:
                    r, i = dec.raw_decode(x, i)
                except ValueError:
                    bad = x[i:i + 80]
                    break
                recs.append(r)
        if bad is None:
            return recs
        time.sleep(3)
    raise SystemExit(f"stub log has an undecodable record after 4 reads: {bad!r}")


def post_seen_from(recs, rows):
    """{cr name: True} for every CR name the stub received a POST for on its collection."""
    import prune_kinds_table as pkt
    seen = {}
    pats = {r["kind"]: pkt.coll_re(r["coll"]) for r in rows}
    for r in recs:
        if r.get("method") != "POST":
            continue
        for k, p in pats.items():
            if p.match(r["path"]):
                n = ((r.get("body") or {}).get("metadata") or {}).get("name")
                if n:
                    seen[n] = r.get("status", True)
    return seen


def run(repo, out, rows):
    os.makedirs(out, exist_ok=True)
    deploy_stub(out, rows)

    def rds_ready():
        items = kube_json("-n", "krateo-system", "get", "restdefinition")["items"]
        ok = {i["metadata"]["name"] for i in items for c in i.get("status", {}).get("conditions", [])
              if c.get("type") == "Ready" and c.get("status") == "True"}
        return [1] if all(r["rdname"] in ok for r in rows) else []
    _, ok = wait_until(rds_ready, bool, timeout=2400, step=15)
    if not ok:
        raise SystemExit("not every RestDefinition became Ready")

    def ctls_up():
        d = {i["metadata"]["name"]: i for i in kube_json("-n", "krateo-system", "get", "deploy")["items"]}
        return [1] if all(r["rdname"] + "-controller" in d and d[r["rdname"] + "-controller"].get("status", {}).get("availableReplicas")
                          for r in rows) else []
    _, ok = wait_until(ctls_up, bool, timeout=2400, step=15)
    if not ok:
        raise SystemExit("not every controller deployment is available")
    apply_and_collect(repo, out, rows)


def apply_and_collect(repo, out, rows):
    sh(*K, "create", "secret", "generic", "arubacloud-token", "--from-literal=token=HARNESS-FAKE-TOKEN-not-a-credential", check=False)
    crds = {c["spec"]["names"]["kind"]: c for c in kube_json("get", "crd")["items"] if c["spec"]["group"] == GROUP_API}
    crs, schema_status, missing = [], {}, []
    for r in rows:
        sh(*K, "apply", "-f", f"{repo}/samples/{r['prov']}/{r['rd']}-configuration.yaml", quiet=True)
        crd = crds.get(r["kind"])
        if crd is None:
            missing.append(r["kind"])
            continue
        ver = next(v for v in crd["spec"]["versions"] if v.get("served"))
        top = merged(ver["schema"]["openAPIV3Schema"])
        spec_sch = merged(top["properties"]["spec"])
        schema_status[r["kind"]] = top["properties"].get("status", {})
        sample = next(d for d in yaml.safe_load_all(open(f"{repo}/samples/{r['prov']}/{r['rd']}.yaml")) if d and d.get("kind") == r["kind"])
        for a in r["arms"]:
            cr = build_cr(sample, spec_sch, r["kind"], a)
            if r["kind"] == "Kaas":     # create resolves clientSecret from a Secret named after the CR, keyed by clientId (FAKE value)
                sh(*K, "apply", "-f", "-", quiet=True, inp=yaml.safe_dump({
                    "apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": {"name": cr["metadata"]["name"], "namespace": "default"},
                    "stringData": {cr["spec"]["properties"]["identity"]["clientId"]: "HARNESS-FAKE-SECRET-not-a-credential"}}))
            crs.append(cr)
    json.dump({"apiVersion": "v1", "kind": "List", "items": crs}, open(f"{out}/crs.json", "w"), indent=1)
    json.dump(schema_status, open(f"{out}/crd-status.json", "w"), indent=1)
    ap = sh(*K, "apply", "-f", f"{out}/crs.json", check=False)
    open(f"{out}/apply-errors.txt", "w").write(f"kinds with no CRD: {missing}\nexit {ap.returncode}\n{ap.stderr}")
    plural = ",".join(f"{r['kind'].lower()}.{GROUP_API}" for r in rows if r["kind"] not in missing)

    def live():
        return {"items": kube_json("get", plural, "-A")["items"], "post": post_seen_from(stub_lines(), rows)}

    def settled(snap):
        by = {i["metadata"]["name"]: i for i in snap["items"]}
        done = 0
        for cr in crs:
            n = cr["metadata"]["name"]
            ar = n.rsplit("-", 1)[1]
            c = by.get(n)
            # a create-FAILS arm is settled when the stub saw its POST and the controller recorded a Synced condition;
            # every other arm only when the controller OBSERVED the resource (Observed=True / Ready=True)
            done += bool(c) and ((("Synced" in cond_types(c)) and bool(snap["post"].get(n))) if ar in FAIL_ARMS else observed(c))
        print(f"CRs settled: {done}/{len(crs)}", flush=True)
        return done == len(crs)
    snap, met = wait_until(live, settled, timeout=1800, step=30)
    items = snap["items"]
    print("every CR settled:", met)
    recs = stub_lines()
    open(f"{out}/requests.jsonl", "w").write("\n".join(json.dumps(r, sort_keys=True) for r in recs) + "\n")
    open(f"{out}/stub-nonrecord-lines.txt", "w").write("\n".join(NONRECORD) + "\n")
    json.dump({"apiVersion": "v1", "kind": "List", "items": items}, open(f"{out}/crs-live.json", "w"), indent=1)
    open(f"{out}/events.json", "w").write(sh(*K, "get", "events", "-A", "-o", "json", check=False, quiet=True).stdout)
    open(f"{out}/pods.json", "w").write(sh(*K, "-n", "krateo-system", "get", "pods", "-o", "json", check=False, quiet=True).stdout)
    os.makedirs(f"{out}/controller-logs", exist_ok=True)
    for r in rows:
        lg = sh(*K, "-n", "krateo-system", "logs", f"deploy/{r['rdname']}-controller", "--tail=400", check=False, quiet=True)
        open(f"{out}/controller-logs/{r['kind']}.log", "w").write(lg.stdout + lg.stderr)
    print(f"saved {len(recs)} stub records, {len(items)} live CRs; all_settled={met}")


def redo(repo, out, rows):
    """kubectl only. oasgen provisions each kind's credential-Secret Role LAZILY (observed: 27 of 28 after ~90 minutes at
    host load 60). Some CRs stayed at `krateo.io/external-create-pending` ("the create outcome is unresolved"), which an
    interrupted create leaves behind and a missing Role alone does not (#255). So: wait until EVERY kind's controller may read the token
    Secret, delete each CR that is not yet observed (stripping its finalizer), and let apply_and_collect recreate it.
    The same CR spec is re-applied; the stub is stateful by name, so a half-made item is adopted, not duplicated."""
    import time
    crds = {c["spec"]["names"]["kind"]: c["spec"]["names"]["plural"] for c in kube_json("get", "crd")["items"] if c["spec"]["group"] == GROUP_API}
    sa = lambda kind: f"system:serviceaccount:krateo-system:{crds[kind]}-{GROUP_API}-v1alpha1"
    end = time.monotonic() + 3000
    while True:
        blocked = [r["kind"] for r in rows if sh(*K, "auth", "can-i", "get", "secrets/arubacloud-token", "-n", "default", "--as", sa(r["kind"]),
                                                  check=False, quiet=True).stdout.strip() != "yes"]
        print("kinds whose controller still cannot read the token Secret:", blocked, flush=True)
        if not blocked or time.monotonic() > end:
            break
        time.sleep(30)
    plural = ",".join(f"{r['kind'].lower()}.{GROUP_API}" for r in rows)
    posts = post_seen_from(stub_lines(), rows)
    for cr in kube_json("get", plural, "-A")["items"]:
        n = cr["metadata"]["name"]
        ar = n.rsplit("-", 1)[1]
        ok = (("Synced" in cond_types(cr)) and bool(posts.get(n))) if ar in FAIL_ARMS else observed(cr)
        if ok:
            continue
        res = f"{cr['kind'].lower()}.{GROUP_API}"
        print("recreating the unobserved CR", n, flush=True)
        sh(*K, "delete", res, n, "--wait=false", check=False, quiet=True)
        sh(*K, "patch", res, n, "--type=merge", "-p", '{"metadata":{"finalizers":null}}', check=False, quiet=True)
    time.sleep(5)
    apply_and_collect(repo, out, rows)


def image_pin(out):
    import prune_capture as pc
    import condition_capture as cc
    try:
        line, void = pc.check_image_pin(cc.Kube(CTX)), None
    except pc.Void as e:
        line, void = str(e), str(e)
    open(f"{out}/image-pin.txt", "w").write(line + "\n")
    print("IMAGE PIN GUARD ->", line, flush=True)
    return void


def down(out=None):
    sh("kind", "delete", "cluster", "--name", CL, check=False)
    left = sh("kind", "get", "clusters", quiet=True).stdout.split()
    ctxs = sh("kubectl", "config", "get-contexts", "-o", "name", quiet=True).stdout.split()
    boxes = sh("docker", "ps", "-a", "--format", "{{.Names}}", quiet=True).stdout.split()
    stray = [b for b in boxes if b.startswith(CL)]
    msg = f"clusters now: {left} | context {CTX} present: {CTX in ctxs} | containers named {CL}*: {stray}"
    print(msg)
    if out:
        open(f"{out}/teardown.txt", "w").write(msg + "\n")
    if CL in left or CTX in ctxs or stray:
        raise SystemExit("TEARDOWN INCOMPLETE")
    print("teardown verified: cluster, context and containers are gone")


def drive(repo, out, keep=False):
    """keep=True leaves the cluster up for kubectl-only follow-ups (`finish`); the caller then owns `down`."""
    rows = plan(repo)
    os.makedirs(out, exist_ok=True)
    json.dump(rows, open(f"{out}/plan.json", "w"), indent=1)
    void = None
    try:
        up(repo, rows)
        run(repo, out, rows)
        void = image_pin(out)
    finally:
        if not keep:
            down(out)
    if void:
        raise SystemExit("image-pin guard VOID: stopped, nothing worked around")
    judge(out, repo)


def load_json(p):
    return json.load(open(p))


def generation_states(items):
    """#253: every CR's conditions are read beside metadata.generation / status.observedGeneration. A pair that
    disagrees VOIDs; an ABSENT observedGeneration (a Create-fails arm never converges) is counted, not an error.
    Returns the per-state counts plus the limit, so the limit travels with the result."""
    counts = {harness.GEN_VERIFIED: 0, harness.GEN_UNVERIFIABLE: 0}
    for cr in items:
        st, _ = harness.attribute_generation(cr, cr["metadata"]["name"])
        counts[st] += 1
    counts["limit"] = harness.GEN_LIMIT
    return counts


def judge(out, repo=ROOT, write=True):
    by, counts = scope(repo)
    rows = load_json(f"{out}/plan.json")
    items = load_json(f"{out}/crs-live.json")["items"]
    crs_by = {i["metadata"]["name"]: i for i in items}
    gens = generation_states(items)      # VOIDs on a CR whose conditions describe a different spec (#253)
    print("generation attribution:", {k: v for k, v in gens.items() if k != "limit"}, "|", gens["limit"])
    recs = [json.loads(x) for x in open(f"{out}/requests.jsonl").read().splitlines() if x.strip()]
    results = judge_all(rows, crs_by, by, post_seen_from(recs, rows), load_json(f"{out}/crd-status.json"))
    summary = {"scope_counts": counts, "in_scope": len(results), "rows": results}
    if write:
        json.dump(summary, open(f"{out}/results.json", "w"), indent=1, sort_keys=True)
        open(f"{out}/results.md", "w").write(markdown(results))
    return summary


# ------------------------------------------------------------------ self-test
def self_test():
    fails, n = [], [0]

    def arm(name, ok):
        n[0] += 1
        print(f"  [{'ok' if ok else 'FAIL'}] {name}")
        if not ok:
            fails.append(name)

    # 1. the scope is computed from the declarations and matches the issue's corrected table
    by, c = scope()
    arm("scope: 55 failure-only declarations on 28 kinds", c["FAILURE"] == 55 and len({k for (k, _), g in by.items() if g == "FAILURE"}) == 28)
    arm("scope: 9 identifiers of unread parameterless kinds", c["UNREAD"] == 9)
    arm("scope: the 12 left out are 10 parent-scoped + 2 vendor-404, and nothing is unreachable by declaration",
        c["PARENT"] == 10 and c["VENDOR"] == 2 and c["UNREACHABLE"] == 0)
    arm("scope: 55 + 9 = 64 and 64 + 10 + 2 = 76 unobserved", c["FAILURE"] + c["UNREAD"] == 64 and 64 + c["PARENT"] + c["VENDOR"] == 76)
    pl = plan()
    arm("plan: 28 kinds (every UNREAD kind also declares failure-only fields)", len(pl) == 28)
    arm("plan: only LoadBalancer and AiKey have no create verb, and they are PRESEEDED", sorted(r["kind"] for r in pl if not r["has_create"]) == ["AiKey", "LoadBalancer"]
        and all(r["preseed"] for r in pl if not r["has_create"]) and not any(r["preseed"] for r in pl if r["has_create"]))
    arm("plan: 9 kinds get the noid arm, 19 do not", sum("noid" in r["arms"] for r in pl) == 9)
    arm("plan: Kms declares only status.failureReason", [r["failure_fields"] for r in pl if r["kind"] == "Kms"] == [["status.failureReason"]])
    arm("plan: every kind has exactly the ok and failget arms (the controls), create-fail arms only with a create verb",
        all(r["arms"][:2] == ["ok", "failget"] and (set(FAIL_ARMS) <= set(r["arms"])) == r["has_create"] for r in pl))
    # 2. the stub, in-process on loopback: every mode does what the module says
    lg = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
    os.environ["LOG"] = lg.name
    import status_stub
    status_stub.init([{"kind": "Vpc", "coll": "/projects/{p}/providers/Aruba.Network/vpcs"},
                      {"kind": "AiKey", "coll": "/projects/{p}/providers/Aruba.Profile/aiKeys", "preseed": ["aikey-ok", "aikey-failget", "aikey-noid"]}])
    srv = status_stub.stub.ThreadingHTTPServer(("127.0.0.1", 0), status_stub.S)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/projects/P/providers/Aruba.Network/vpcs"

    def call(method, url, body=None):
        rq = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                    headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(rq) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")
    try:
        code, it = call("POST", base, {"metadata": {"name": "vpc-ok"}, "properties": {}})
        arm("stub ok: 201, id is the deterministic stub id, state Active, no error / failureReason",
            code == 201 and it["metadata"]["id"] == status_stub.item_id("vpc-ok") and it["status"] == {"state": "Active"})
        code, it = call("POST", base, {"metadata": {"name": "vpc-failget"}})
        s = status_stub.sentinels("Vpc")
        arm("stub failget: 201 and the read-back item is Failed WITH both fields carrying the kind's sentinels",
            code == 201 and it["status"]["failureReason"] == s["failget_reason"] and it["status"]["error"]["message"] == s["failget_error_message"])
        code, it = call("POST", base, {"metadata": {"name": "vpc-noid"}})
        arm("stub noid: 201 and metadata carries NO id", code == 201 and "id" not in it["metadata"] and "uri" in it["metadata"])
        before = len(call("GET", base)[1]["values"])
        r4, r5, r3 = (call("POST", base, {"metadata": {"name": f"vpc-{m}"}}) for m in ("p400", "p500", "p503"))
        arm("stub p400/p500/p503: status codes 400/500/503", (r4[0], r5[0], r3[0]) == (400, 500, 503))
        arm("stub p400 is problem-details; p500 carries the DECLARED paths; p503 carries TOP-LEVEL keys",
            r4[1]["title"] == "Bad Request" and r5[1]["status"]["failureReason"] == s["p500_reason"]
            and r3[1]["failureReason"] == s["p503_reason"] and "status" not in r3[1])
        arm("stub: a failed create stores NO resource (the list did not grow)", len(call("GET", base)[1]["values"]) == before)
        code, it = call("GET", base + "/" + status_stub.item_id("vpc-failget"))
        arm("stub: GET by id returns the stored item; an unknown id is 404", code == 200 and call("GET", base + "/nope")[0] == 404)
        pre = call("GET", "http://127.0.0.1:%d/projects/P/providers/Aruba.Profile/aiKeys" % srv.server_address[1])[1]["values"]
        arm("stub preseed: a create-less kind lists its three named items; the noid one lacks metadata.id, the failget one is Failed",
            sorted(x["metadata"]["name"] for x in pre) == ["aikey-failget", "aikey-noid", "aikey-ok"]
            and all(("id" in x["metadata"]) == (x["metadata"]["name"] != "aikey-noid") for x in pre)
            and [x["status"]["state"] for x in pre if x["metadata"]["name"] == "aikey-failget"] == ["Failed"])
        arm("stub: a path in no kind falls through to stub.py's 404", call("GET", "http://127.0.0.1:%d/elsewhere" % srv.server_address[1])[0] == 404)
        arm("stub: the request log keeps the POST body name and the response status",
            any(json.loads(x)["method"] == "POST" and json.loads(x)["status"] == 500 and json.loads(x)["body"]["metadata"]["name"] == "vpc-p500"
                for x in open(lg.name).read().splitlines() if x.strip()))
    finally:
        srv.shutdown()
        os.unlink(lg.name)
    # 3. judging, on planted CRs. Each arm can FAIL: the dirty-negative and wrong-id plants are the controls.
    obs = [{"type": "Observed", "status": "True"}]

    def cr(status=None, conds=obs):
        return {"status": {"conditions": conds, **(status or {})}}
    s = status_stub.sentinels("Vpc")
    good_pos = cr({"status": {"failureReason": s["failget_reason"], "error": {"message": s["failget_error_message"]}}})
    j = judge_failure("Vpc", "status.failureReason", {"failget": good_pos, "ok": cr()})
    arm("judge: positive found + negative clean -> POPULATED, naming the landing path", j["verdict"] == "POPULATED" and j["found_at"] == ["status.failureReason"])
    j = judge_failure("Vpc", "status.failureReason", {"failget": good_pos, "ok": cr({"status": {"failureReason": "a default"}})})
    arm("judge: negative arm ALSO populated -> CONTROL-FAILED (a default would read as a pass otherwise)", j["verdict"] == "CONTROL-FAILED")
    j = judge_failure("Vpc", "status.failureReason", {"failget": cr(), "ok": cr()})
    arm("judge: stub sent it, nothing landed -> EMPTY-STUB-SENT (not 'unreachable', not a pass)", j["verdict"] == "EMPTY-STUB-SENT")
    j = judge_failure("Vpc", "status.failureReason", {"failget": None, "ok": cr()})
    arm("judge: a rejected positive CR -> VOID, never POPULATED or EMPTY", j["verdict"] == "VOID")
    j = judge_failure("Vpc", "status.failureReason", {"failget": cr(conds=[{"type": "Synced", "status": "False"}]), "ok": cr()})
    arm("judge: a positive CR the controller never observed -> VOID (empty would be vacuous)", j["verdict"] == "VOID")
    forbidden = cr(conds=[{"type": "Ready", "status": "Unknown", "reason": "ObserveFailed"}, {"type": "Synced", "status": "False"}])
    arm("judge: Ready=Unknown / ObserveFailed (no RBAC yet) is NOT observed -> VOID, not an EMPTY verdict",
        judge_failure("Vpc", "status.failureReason", {"failget": forbidden, "ok": cr()})["verdict"] == "VOID" and not observed(forbidden))
    other = status_stub.sentinels("Subnet")
    j = judge_failure("Vpc", "status.failureReason", {"failget": cr({"status": {"failureReason": other["failget_reason"]}}), "ok": cr()})
    arm("judge: ANOTHER kind's sentinel does not count (the sentinel embeds the kind)", j["verdict"] == "EMPTY-STUB-SENT")
    j = judge_failure("Vpc", "status.error", {"failget": good_pos, "ok": cr(), "p500": cr({"status": {"error": {"message": s["p500_error_message"]}}}, conds=[{"type": "Synced", "status": "False"}]),
                                             "p400": cr(conds=[{"type": "Synced", "status": "False", "message": "x " + s["p400"]}])}, {"vpc-p500": 500, "vpc-p400": 400})
    arm("judge: create-fail arms are recorded per field and do not move the verdict",
        j["verdict"] == "POPULATED" and j["create_fails"]["p500"].startswith("POPULATED at") and "only in a condition message" in j["create_fails"]["p400"]
        and j["create_fails"]["p503"].startswith("no create verb"))
    sid = status_stub.item_id
    j = judge_identifier("Vpc", "metadata.id", {"ok": cr({"metadata": {"id": sid("vpc-ok")}}), "noid": cr()}, sid)
    arm("judge id: id equals the stub's and the noid arm is empty -> POPULATED", j["verdict"] == "POPULATED")
    j = judge_identifier("Vpc", "metadata.id", {"ok": cr({"metadata": {"id": sid("vpc-ok")}}), "noid": cr({"metadata": {"id": "x"}})}, sid)
    arm("judge id: a value where the stub sent none -> CONTROL-FAILED", j["verdict"] == "CONTROL-FAILED")
    j = judge_identifier("Vpc", "metadata.id", {"ok": cr({"metadata": {"id": "WRONG"}}), "noid": cr()}, sid)
    arm("judge id: an id the stub did not issue is not a pass", j["verdict"] == "MISMATCH")
    arm("schema merge: leaves under an allOf wrapper are seen (the slip that printed EMPTY)",
        sorted(crd_keys({"allOf": [{"properties": {"a": {"allOf": [{"properties": {"b": {}}}]}}}]})) == ["a", "b"])
    arm("fill: REPLACE -> first enum member / integer minimum / stub-<key>; a required property the sample lacks is added",
        fill({"k": "REPLACE", "n": "REPLACE", "e": "REPLACE", "z": 0}, {"properties": {"k": {"type": "string"}, "n": {"type": "integer", "minimum": 5},
             "e": {"enum": ["Basic", "Advanced"]}, "z": {"type": "integer", "minimum": 3}, "need": {"type": "boolean"}}, "required": ["need"]}, [])
        == {"k": "stub-k", "n": 5, "e": "Basic", "z": 3, "need": False})
    # 3b. generation attribution (#253): the judge's input is checked, absence is counted not VOIDed
    mkc = lambda n, g, o: {"metadata": {"name": n, "generation": g}, "status": ({} if o is None else {"observedGeneration": o})}
    with open(os.devnull, "w") as dn, contextlib.redirect_stderr(dn):
        g = generation_states([mkc("a", 2, 2), mkc("b", 1, None)])
        arm("generation: one verified + one unstamped (create-fails never converges) are COUNTED, and absence does not VOID",
            g[harness.GEN_VERIFIED] == 1 and g[harness.GEN_UNVERIFIABLE] == 1 and "non-converged" in g["limit"])
        try:
            generation_states([mkc("a", 2, 2), mkc("planted", 3, 2)])
            planted = False
        except harness.Void:
            planted = True
        arm("generation: a planted generation 3 / observedGeneration 2 CR VOIDs the whole judgement", planted)
    # 4. the committed evidence, if present: recompute and compare, then assert the facts the doc relies on
    ev = os.path.join(HERE, EVIDENCE_NAME)
    if os.path.exists(os.path.join(ev, "results.json")):
        got = load_json(os.path.join(ev, "results.json"))
        again = judge(ev, ROOT, write=False)
        arm(f"{EVIDENCE_NAME}: results.json is what judging the committed CRs gives (no hand edit)", got == json.loads(json.dumps(again, sort_keys=True)))
        rs = got["rows"]
        arm(f"{EVIDENCE_NAME}: 64 in-scope rows = 55 failure-only + 9 identifier, one row per declaration",
            len(rs) == 64 and sum(r["group"] == "FAILURE" for r in rs) == 55 and sum(r["group"] == "UNREAD" for r in rs) == 9
            and len({(r["kind"], r["field"]) for r in rs}) == 64)
        tally = {v: sum(r["verdict"] == v for r in rs) for v in sorted({r["verdict"] for r in rs})}
        print("   verdicts:", tally)
        arm(f"{EVIDENCE_NAME}: measured outcome is 63 POPULATED + 1 VOID (DatabaseBackup metadata.id, negative arm never observed) and no "
            "EMPTY-STUB-SENT / CONTROL-FAILED / MISMATCH",
            tally == {"POPULATED": 63, "VOID": 1} and [(r["kind"], r["field"]) for r in rs if r["verdict"] == "VOID"] == [("DatabaseBackup", "metadata.id")])
        posts = [json.loads(x) for x in open(os.path.join(ev, "requests.jsonl")) if x.strip()]
        want = {"p400": 400, "p500": 500, "p503": 503}
        plan_rows = load_json(os.path.join(ev, "plan.json"))
        arm(f"{EVIDENCE_NAME}: every create-FAILS CR had its POST answered with exactly the arm's status (the failed create really was sent)",
            all(any(((p.get("body") or {}).get("metadata") or {}).get("name") == cr_name(r["kind"], a) and p["status"] == want[a] for p in posts)
                for r in plan_rows for a in FAIL_ARMS if a in r["arms"]))
        arm(f"{EVIDENCE_NAME}: a FAILED create populated NO status.error / status.failureReason on any kind, under any of the three bodies",
            all(not v.startswith("POPULATED") and not v.startswith("VOID") for r in rs if r["group"] == "FAILURE"
                for a, v in r["create_fails"].items() if not v.startswith("no create verb")))
        arm(f"{EVIDENCE_NAME}: the failget arm landed status.failureReason at status.failureReason and status.error at status.error.message, on every kind",
            all(r["found_at"] == [{"status.failureReason": "status.failureReason", "status.error": "status.error.message"}[r["field"]]]
                for r in rs if r["group"] == "FAILURE"))
        arm(f"{EVIDENCE_NAME}: every POPULATED failure-only row has a clean negative arm and its landing path is in the live CR",
            all(r["negative_clean"] and r["found_at"] for r in rs if r["group"] == "FAILURE" and r["verdict"] == "POPULATED"))
        t = open(os.path.join(ev, "image-pin.txt")).read()
        arm(f"{EVIDENCE_NAME}: the image-pin guard line is OK", t.startswith("image pin OK:"))
        tr = open(os.path.join(ev, "teardown.txt")).read()
        arm(f"{EVIDENCE_NAME}: teardown was verified (cluster, context and containers gone)", "present: False" in tr and "[]" in tr)
    print(f"self-test: {'FAILED ' + str(fails) if fails else 'all arms ok'} ({n[0]} arms)")
    return 1 if fails else 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if sys.flags.optimize or not __debug__:
        sys.exit("status_fields.py: refusing to run under python -O")
    if a == ["--self-test"]:
        sys.exit(self_test())
    if a[:1] == ["all"] and len(a) in (3, 4):
        drive(a[1], a[2], keep=a[3:] == ["--keep"])
    elif a[:1] == ["finish"] and len(a) == 3:        # kubectl only: re-apply, re-collect, re-run the guard, re-judge
        apply_and_collect(a[1], a[2], load_json(f"{a[2]}/plan.json"))
        v = image_pin(a[2])
        judge(a[2], a[1])
        sys.exit("image-pin guard VOID" if v else 0)
    elif a[:1] == ["redo"] and len(a) == 3:          # kubectl only: recreate the CRs that never got observed, then collect + guard + judge
        redo(a[1], a[2], load_json(f"{a[2]}/plan.json"))
        v = image_pin(a[2])
        judge(a[2], a[1])
        sys.exit("image-pin guard VOID" if v else 0)
    elif a[:1] == ["down"] and len(a) in (1, 2):      # `down OUTDIR` also writes OUTDIR/teardown.txt
        down(a[1] if len(a) == 2 else None)
    elif a[:1] == ["judge"] and len(a) == 2:
        s = judge(a[1])
        print({v: sum(r["verdict"] == v for r in s["rows"]) for v in sorted({r["verdict"] for r in s["rows"]})}, "of", s["in_scope"])
    else:
        sys.exit(__doc__)
