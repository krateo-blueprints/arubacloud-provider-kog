#!/usr/bin/env python3
"""Record parent/child condition behaviour during a chain run, so a FLAP can be told
apart from a SAMPLING GAP.

The question this answers: a child went Ready=True -> False/Creating -> True and the
parent Composition never showed it. Did the flap fail to propagate, or did the parent
simply not run while it lasted? The parent only re-evaluates its children once per pass
(P, roughly the resync), so a flap shorter than P can be invisible without anything being
wrong. Those two outcomes must never share a label:

    D <  P and no parent pass fell inside the flap  ->  NOT SAMPLED
    D >= P (or a pass did fall inside) and no trace ->  NOT PROPAGATED

Modes
  live      python3 scripts/condition_capture.py --context CTX [--duration 600 --interval 5]
  analyse   python3 scripts/condition_capture.py --fixture FILE     (offline, no cluster)

Live mode uses the KUBECONFIG in the environment and never touches another one. It only
READS the cluster (get, logs). Pass --capture-out FILE to keep the raw record, which
`--fixture` can re-analyse later.

What is recorded, per sample
  parent  Ready status/reason/message/lastTransitionTime, status.unevaluatedChildren,
          status.managedChildrenCount, metadata.generation vs status.observedGeneration,
          metadata.resourceVersion, status.writtenBy
  child   Ready status/reason/message, Synced status/reason, lastTransitionTime of each,
          metadata.resourceVersion
Once per run: the parent's Events; the composition-dynamic-controller (cdc) log lines that
mention the composition (their timestamps ARE the parent's pass times); and a provenance
block (RDC + cdc image tags and the unstructured-runtime each embeds, core-provider
version, the resync period actually configured).

CHILDREN are read from the parent's `status.managed` (apiVersion/resource/name/namespace),
the list core-provider writes. A parent without it has no discoverable children, which is
reported as an error, not as "no flaps".

VENDOR GET COUNTS are deliberately NOT produced. See VENDOR_GETS below.

Exit codes
  0  ran, found input, report produced
  2  could not ask the cluster / bad arguments
  3  NOTHING FOUND (no compositions, no children, no cdc log lines, too few samples).
     The message names what was absent. This script never prints a clean empty report.
"""
import argparse
import datetime as dt
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.request

# The create-pending predicate lives in ONE place. `-I` drops the script directory from
# sys.path, so add it explicitly rather than rely on how this was launched.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import create_pending_latch_check as latch  # noqa: E402

# Declared expectations. Every count is compared to one of these, never to itself.
MIN_COMPOSITIONS = 1
MIN_CHILDREN = 1
MIN_SAMPLES = 2          # one sample cannot show a transition
MIN_CDC_LINES = 1
MIN_PASSES_FOR_P = 2     # a pass interval needs two passes
DROPPED_TICK_FACTOR = 1.5  # a gap this far above the median would be a SKIPPED pass
ENQUEUE_CLUSTER_S = 1.0    # items of one pass share an enqueue instant to the millisecond

# cdc may log several lines for one pass; lines closer than this are one pass.
DEFAULT_PASS_GAP_S = 5.0

VENDOR_GETS = """\
Vendor GET counts per created resource: NOT REPORTED. No reliable source exists.
  * rest-dynamic-controller logs no per-request line. The only per-request output is
    httputil.DumpRequestOut/DumpResponse (restclient.go debuggingRoundTripper), gated by
    the per-CR `krateo.io/connector-verbose` annotation, written to stdout with no
    timestamp and no CR name; list/findby GETs carry no resource id. Counting it would
    need that annotation set on every CR (mutating the run) and attributing by URL
    substring, which undercounts findby. (Below 0.26.1 that dump prints the bearer.)
  * REST_CONTROLLER_DEBUG / OASGEN_PROVIDER_DEBUG switch slog debug lines, not the dump.
  * The metrics server (REST_CONTROLLER_METRICS_SERVER_PORT) exposes client-go's
    rest_client_requests_total, which counts Kubernetes-API calls; the vendor client is a
    separate http.Client and is not in it.
  A number from any of these would be one this script cannot defend."""


class NothingFound(Exception):
    """Raised, never swallowed: the input was empty where it must not be."""


# ---------------------------------------------------------------- time helpers
def parse_ts(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = s.strip()
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", s)
    if not m:
        raise ValueError(f"unparseable timestamp {s!r}")
    base = dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    tz = m.group(3)
    if tz in (None, "Z"):
        off = 0
    else:
        sign = 1 if tz[0] == "+" else -1
        off = sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    frac = float(m.group(2)) if m.group(2) else 0.0
    return base.replace(tzinfo=dt.timezone.utc).timestamp() - off + frac


# ------------------------------------------------------------ object summarisers
def cond(obj, typ):
    for c in (obj.get("status") or {}).get("conditions") or []:
        if c.get("type") == typ:
            return {"status": c.get("status"), "reason": c.get("reason"),
                    "message": c.get("message"),
                    "lastTransitionTime": c.get("lastTransitionTime")}
    return None


def summarise_parent(obj):
    # generation / observedGeneration are RECORDED, not judged: see summarise_child (#253 item 3).
    st = obj.get("status") or {}
    md = obj.get("metadata") or {}
    return {
        "name": md.get("name"), "namespace": md.get("namespace"), "uid": md.get("uid"),
        "ready": cond(obj, "Ready"),
        "unevaluatedChildren": st.get("unevaluatedChildren"),
        "managedChildrenCount": st.get("managedChildrenCount"),
        "generation": md.get("generation"),
        "observedGeneration": st.get("observedGeneration"),
        "resourceVersion": md.get("resourceVersion"),
        "writtenBy": st.get("writtenBy"),
    }


def summarise_child(obj):
    md = obj.get("metadata") or {}
    return {
        "kind": obj.get("kind"), "name": md.get("name"),
        "ready": cond(obj, "Ready"), "synced": cond(obj, "Synced"),
        # #253: recorded beside the conditions so a verdict can be attributed to a spec offline.
        # RECORDED, deliberately NOT a VOID (#253 item 3): this is a sampler of a time series whose
        # subject is the TRANSIENT state. generation != observedGeneration is the normal reading of a
        # row taken between a spec edit and its reconcile, and observedGeneration is withheld on every
        # non-converged pass, which is exactly the window the flap analysis measures. A VOID here would
        # fire on the rows this script exists to capture (a guard that cries wolf gets switched off).
        # The judgement is made offline, per row, from these two fields; the stub-harness readers
        # (harness.attribute_generation) judge a SAVED single verdict, where a mismatch is a VOID.
        # Pinned by test_child_summary_records_both_generations: a (3, 2) row is recorded, not raised.
        "generation": md.get("generation"),
        "observedGeneration": (obj.get("status") or {}).get("observedGeneration"),
        "resourceVersion": md.get("resourceVersion"),
        # the four create markers, raw, so the SAME predicate the latch check uses can
        # be applied offline
        "annotations": {k: v for k, v in (md.get("annotations") or {}).items()
                        if k == latch.PENDING or k in latch.CLEARERS},
    }


# ------------------------------------------------------------------ kubectl I/O
class Kube:
    def __init__(self, context):
        self.base = ["kubectl"] + (["--context", context] if context else [])

    def run(self, *args, check=True):
        p = subprocess.run(self.base + list(args), capture_output=True, text=True)
        if check and p.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args)} -> exit {p.returncode}: "
                               f"{p.stderr.strip()}")
        return p

    def json(self, *args):
        return json.loads(self.run(*args, "-o", "json").stdout)


def discover_compositions(kube):
    """Every instance of every CRD in group composition.krateo.io."""
    crds = kube.json("get", "crd")["items"]
    plurals = sorted(c["spec"]["names"]["plural"] + "." + c["spec"]["group"]
                     for c in crds if c["spec"]["group"] == "composition.krateo.io")
    if not plurals:
        raise NothingFound("no CustomResourceDefinition in group composition.krateo.io "
                           "exists on this cluster, so there can be no Composition")
    found = []
    for res in plurals:
        for it in kube.json("get", res, "-A")["items"]:
            found.append((res, it["metadata"].get("namespace", ""), it["metadata"]["name"]))
    if len(found) < MIN_COMPOSITIONS:
        raise NothingFound(
            f"no compositions found: {len(plurals)} composition CRD(s) exist "
            f"({', '.join(plurals)}) but they hold 0 instances (expected >= "
            f"{MIN_COMPOSITIONS})")
    return found


def api_group(api_version):
    """Mirror of k8s.io schema.ParseGroupVersion, which core-provider's childEvalOf uses:
    0 slashes -> core group; 1 slash -> split there (so "/v1" and "v1/" PARSE, and are
    fetched); 2+ slashes -> error, and the rollup counts that entry healthy WITHOUT a GET.
    Returns None only in the error case. The empty string is caught earlier, by the
    empty-field check, and never reaches here."""
    if api_version.count("/") >= 2:
        return None
    return api_version.split("/", 1)[0] if "/" in api_version else ""


def managed_state(parent_obj):
    """status.managed ABSENT (inventory never recorded) vs present-but-EMPTY (an inventory
    was recorded and holds nothing) vs present. They are different facts: core-provider
    reports Ready=False/InventoryNotRecorded for the first, Ready=True/Available for the
    second."""
    m = (parent_obj.get("status") or {}).get("managed")
    if m is None:
        return "absent", []
    return ("empty" if len(m) == 0 else "present"), m


def managed_refs(entries):
    """(resource, namespace, name) per status.managed entry, using the entry's own
    `resource` (the plural, not the kind) and `namespace` as written. An entry missing
    apiVersion/resource/name, or with an unparsable apiVersion, is healthy WITHOUT a GET
    in core-provider's rollup, so it is returned as skipped, never fetched."""
    refs, skipped = [], []
    for m in entries:
        grp = api_group(m.get("apiVersion"))
        if not (m.get("apiVersion") and m.get("resource") and m.get("name")) or grp is None:
            skipped.append(f"{m.get('resource')}/{m.get('namespace','')}/{m.get('name')}")
            continue
        res = m["resource"] + ("." + grp if grp else "")
        refs.append((res, m.get("namespace", ""), m["name"]))
    return refs, skipped


def sample_once(kube, comps):
    now = time.time()
    out = []
    for res, ns, name in comps:
        nsarg = ["-n", ns] if ns else []
        pobj = kube.json("get", res, name, *nsarg)
        state, entries = managed_state(pobj)
        refs, skipped = managed_refs(entries)
        children = {}
        for cres, cns, cname in refs:
            cnsarg = ["-n", cns] if cns else []
            p = kube.run("get", cres, cname, *cnsarg, "-o", "json", check=False)
            key = f"{cres}/{cns}/{cname}"
            if p.returncode == 0:
                children[key] = summarise_child(json.loads(p.stdout))
            elif "notfound" in p.stderr.lower().replace(" ", ""):
                # NotFound counts as CONVERGING in the parent's rollup: keep it, flagged,
                # as a non-True child rather than dropping it.
                children[key] = {"absent": True, "name": cname,
                                 "ready": {"status": "Absent", "reason": "NotFound"},
                                 "synced": {"status": "Absent", "reason": "NotFound"}}
            else:
                children[key] = {"error": p.stderr.strip()}
        out.append({"composition": f"{res}/{ns}/{name}", "parent": summarise_parent(pobj),
                    "managed_state": state, "managed_entries": len(entries),
                    "managed_skipped_no_get": skipped,
                    "managed_recorded_but_absent": sorted(
                        k for k, v in children.items() if v.get("absent")),
                    "children": children})
    return {"t": now, "compositions": out}


DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def parse_image_ref(ref):
    """(repository, tag, digest) of an image reference; any part is None when absent.
    The ONE image-reference parser (prune_capture.py uses it too). Forms: `repo:tag`,
    `repo@sha256:..`, `repo:tag@sha256:..`, bare `repo`, `host:5000/repo:tag` (a colon in
    the HOST is not a tag: only a colon after the last `/` is), empty/None. A runtime
    prefix such as `docker-pullable://` is dropped. The digest is returned as written
    after `@`, validated or not; use DIGEST_RE to judge it."""
    if not ref or not isinstance(ref, str):
        return None, None, None
    ref = ref.split("://", 1)[-1]
    head, _, digest = ref.partition("@")
    last = head.rsplit("/", 1)[-1]
    tag = last.split(":", 1)[1] if ":" in last else None
    repo = head[:-(len(tag) + 1)] if tag else head
    return (repo or None), (tag or None), (digest or None)


def tag_of(image):
    return parse_image_ref(image)[1]


def running_digest(pod, container_name):
    """The sha256 digest the kubelet resolved for one container, from
    status.containerStatuses[].imageID, or None if absent/unreadable. imageID may be
    `repo@sha256:..` or a bare `sha256:..`."""
    for st in (pod.get("status") or {}).get("containerStatuses") or []:
        if st.get("name") == container_name:
            m = DIGEST_RE.search(st.get("imageID") or "")
            return m.group(0) if m else None
    return None


def go_mod_runtime_version(repo, tag):
    """unstructured-runtime version from the go.mod at the image's git tag. The image does
    not carry it in a readable place, and the binary is distroless."""
    for ref in (tag, "v" + tag if not tag.startswith("v") else tag[1:]):
        url = f"https://raw.githubusercontent.com/krateoplatformops/{repo}/{ref}/go.mod"
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                m = re.search(r"unstructured-runtime\s+(v\S+)", r.read().decode())
                if m:
                    return m.group(1)
        except Exception:
            continue
    return None


def pods_by_image(kube, needle):
    pods = kube.json("get", "pods", "-A")["items"]
    return [p for p in pods
            if any(needle in c.get("image", "")
                   for c in p["spec"].get("containers", []))]


def configured_resync(pod, env_name):
    """Resync as the pod is ACTUALLY configured: a -resync-interval arg wins over the
    env var, which wins over the code default. Reports where the value came from."""
    for c in pod["spec"]["containers"]:
        for a in (c.get("args") or []) + (c.get("command") or []):
            m = re.match(r"^-{1,2}resync-interval[= ](.+)$", a)
            if m:
                return {"value": m.group(1), "source": f"arg {a}"}
        args = (c.get("args") or [])
        for i, a in enumerate(args):
            if re.match(r"^-{1,2}resync-interval$", a) and i + 1 < len(args):
                return {"value": args[i + 1], "source": f"arg {a} {args[i+1]}"}
        for e in c.get("env") or []:
            if e.get("name") == env_name:
                if "value" in e:
                    return {"value": e["value"], "source": f"env {env_name}"}
                return {"value": None, "source": f"env {env_name} via valueFrom "
                                                  "(not resolved)"}
    return {"value": "3m", "source": "code default (no arg or env set)"}


def go_duration_s(txt):
    """A Go duration ("3m", "180s", "1m30s") in seconds, or None if it does not parse.
    Never guess: an unparseable value must not become a number something compares against.
    Deliberately refuses sub-second units, so "500ms" returns None rather than 500 minutes."""
    if not isinstance(txt, str):
        return None
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?"
                     r"(?:(\d+(?:\.\d+)?)s)?", txt.strip())
    if not m or not any(m.groups()):
        return None
    h, mi, sec = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mi * 60 + sec


def enqueue_times(lines):
    """Pass times on the ENQUEUE clock, read from `queuedAt`.

    unstructured-runtime binds queuedAt onto the CONTEXT LOGGER rather than logging it
    (worker.go:536-542 at v1.33.0, `lg.WithValues(..., "queuedAt", evt.QueuedAt)` followed by
    BuildContext), so every later line for that event carries it AT ANY LEVEL -- no debug key
    needed. Present at v1.27.1 (our pin) and v1.33.0 (cdc's) alike.

    This matters because a log line's own timestamp is the COMPLETION clock, and the two
    diverge under contention: a peer measured enqueue->first line at 0.18-0.31s on a quiet host
    and 23.84s under load, with the drain smearing 0.2-0.3s -> 15.8s. Measuring cadence on the
    completion clock made one on-time pass look like a 360.1s interval with a tick dropped.
    Keyed on the FIELD NAME so both the JSON and logfmt envelopes work."""
    out = []
    for ln in lines:
        m = re.search(r'"queuedAt"\s*:\s*"([^"]+)"', ln) or \
            re.search(r"(?<![\w-])queuedAt=(\S+)", ln)
        if not m:
            continue
        try:
            out.append(parse_ts(m.group(1).strip('",')))
        except ValueError:
            continue
    return sorted(out)


def lag_summary(sched, done):
    """enqueue -> first completion line, per pass. This is the contention signal: cadence is
    set by the scheduler and is rock steady, while the WAIT before a worker picks the item up
    is what load moves. None when either clock is unavailable."""
    if not sched or not done:
        return None
    lags = []
    for e in sched:
        nxt = [t for t in done if t >= e]
        if nxt:
            lags.append(min(nxt) - e)
    if not lags:
        return None
    return {"n": len(lags), "median_s": round(statistics.median(lags), 2),
            "min_s": round(min(lags), 2), "max_s": round(max(lags), 2)}


def gap_summary(gaps):
    """The ACHIEVED cadence, which is not the configured one. The median is reported because
    it is the right denominator for "should a pass have happened here" -- but it is also the
    statistic that would HIDE a skipped pass, so the max and the dropped-pass count are
    reported beside it.

    NO MEASUREMENT OF A SKIPPED PASS EXISTS ANYWHERE, and the one apparent sighting was
    retracted: a peer's 360.1s interval was an artefact of timing the pass by when its LINES
    appeared. Re-measured on the enqueue clock the same run gave 32 consecutive intervals of
    180.0s (x30) and 180.1s (x2), with no gap at or above 1.5x the median even at a 1-minute
    host load of 50. The pass whose lines looked 360s late had fired on time and waited 23.84s
    for a worker. So this test is kept because an absent pass has two possible causes -- a gap
    in the LOG and a pass that never ran -- and naming an unmeasured cause is honest where
    asserting the measured one is not. Expect it to stay at zero."""
    if not gaps:
        return None
    med = statistics.median(gaps)
    dropped = [g for g in gaps if med > 0 and g >= DROPPED_TICK_FACTOR * med]
    return {"n": len(gaps), "median_s": round(med, 1), "min_s": round(min(gaps), 1),
            "max_s": round(max(gaps), 1), "dropped_tick_candidates": len(dropped),
            "dropped_tick_gaps_s": [round(g, 1) for g in dropped]}


def build_provenance(kube, comp_summary_first):
    prov = {}
    for key, needle, repo, env_name in (
            ("rdc", "rest-dynamic-controller", "rest-dynamic-controller",
             "REST_CONTROLLER_RESYNC_INTERVAL"),
            ("cdc", "composition-dynamic-controller", "composition-dynamic-controller",
             "COMPOSITION_CONTROLLER_RESYNC_INTERVAL")):
        pods = pods_by_image(kube, needle)
        if not pods:
            prov[key] = {"error": f"no pod runs an image matching {needle!r}"}
            continue
        images = sorted({c["image"] for p in pods for c in p["spec"]["containers"]
                         if needle in c["image"]})
        tags = sorted({tag_of(i) or "?" for i in images})
        rt = {t: go_mod_runtime_version(repo, t) for t in tags if t != "?"}
        prov[key] = {"images": images, "tags": tags,
                     "unstructured_runtime": {t: (v or "UNRESOLVED (go.mod not fetched)")
                                              for t, v in rt.items()},
                     "resync": configured_resync(pods[0], env_name),
                     "pods": len(pods)}
    wb = (comp_summary_first or {}).get("writtenBy") or {}
    if wb.get("version"):
        prov["core_provider"] = {"version": wb["version"],
                                 "source": "status.writtenBy.version"}
    else:
        prov["core_provider"] = {
            "version": None,
            "source": "status.writtenBy is ABSENT on the composition (it exists only "
                      "from core-provider 2.13.135); read the version from the "
                      "core-provider chart/image on the cluster instead"}
    return prov


COMPONENTS = (("cdc", "composition-dynamic-controller"),
              ("rdc", "rest-dynamic-controller"))

# The ONE derivation of the oasgen pin and of the image it names. tests/condition-capture and
# scripts/prune_capture.py both read it from here; a second reader is a second source of truth.
RDC_IMAGE_REPO = "ghcr.io/krateo-platformops/rest-dynamic-controller"


def pinned_oasgen_version(root=None):
    """The pin, read from the one place validate.py's pin check reads it:
    OASGEN_VERSION in .github/workflows/validate.yaml. Raises ValueError if absent, so a
    caller can never compare against an empty or invented pin."""
    root = root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    wf = os.path.join(root, ".github", "workflows", "validate.yaml")
    with open(wf) as f:
        m = re.search(r'^\s*OASGEN_VERSION:\s*"([0-9]+\.[0-9]+\.[0-9]+)"', f.read(), re.M)
    if not m:
        raise ValueError(f"no OASGEN_VERSION in {wf}")
    return m.group(1)


def _parse_ts(v):
    """RFC3339 -> epoch seconds, or None when absent/unparseable."""
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def restart_gap(status, window_start):
    """Does a restart of this container leave part of the --since window unreadable by a
    single `--previous` fetch, and if so why. Returns (restarted_in_window, gap_reasons_if_
    previous_unavailable, extra_gap_reason_even_if_previous_fetched).

    restartCount alone is the signal that a restart happened; lastState.terminated says
    WHEN. `--previous` reaches only the one instance before the current one, so when more
    than one restart happened and that instance started inside the window, an even earlier
    instance overlaps the window and nothing can read it."""
    n = status.get("restartCount") or 0
    if n == 0:
        return False, None, None
    term = ((status.get("lastState") or {}).get("terminated")) or {}
    fin, started = _parse_ts(term.get("finishedAt")), _parse_ts(term.get("startedAt"))
    if fin is not None and fin < window_start:
        return False, None, None          # last restart is older than the window
    when = "finished inside the window" if fin is not None else \
        "finish time unknown, assumed inside the window"
    unavailable = f"restartCount={n}, previous instance {when}, its log could not be read"
    extra = None
    if n >= 2 and (started is None or started > window_start):
        extra = (f"restartCount={n}: --previous reaches only the most recent earlier "
                 "instance, an older one overlaps the window and is unreadable")
    return True, unavailable, extra


def read_component_logs(kube, since, needle, now=None):
    """Logs of every pod whose container image contains `needle`, current instance and, for
    a container whose restartCount > 0, a best-effort `--previous` fetch.

    Returns {"lines": [...], "coverage": {...}}. coverage says which pods were read,
    which containers had a previous instance fetched, and every gap, so a count over
    these lines is reported as covering exactly that and no more. Zero pods is NOT an
    error here: it is recorded as pods=[] so the rejection count says NOT MEASURED."""
    now = time.time() if now is None else now
    window_start = now - since
    pods = pods_by_image(kube, needle)
    cov = {"needle": needle, "pods": [], "previous_fetched": [], "gaps": [],
           "window_s": int(since)}
    lines = []
    for p in pods:
        ns, nm = p["metadata"]["namespace"], p["metadata"]["name"]
        cov["pods"].append(f"{ns}/{nm}")
        statuses = {c.get("name"): c for c in
                    (p.get("status") or {}).get("containerStatuses") or []}
        for c in p["spec"].get("containers", []):
            if needle not in c.get("image", ""):
                continue
            cn = c["name"]
            r = kube.run("logs", "-n", ns, nm, "-c", cn, "--timestamps",
                         f"--since={int(since)}s", check=False)
            if r.returncode != 0:
                cov["gaps"].append(f"{ns}/{nm}/{cn}: current log unreadable "
                                   f"(exit {r.returncode}): {r.stderr.strip()[:200]}")
            lines += r.stdout.splitlines()
            restarted, unavailable, extra = restart_gap(statuses.get(cn) or {}, window_start)
            if not restarted:
                continue
            rp = kube.run("logs", "-n", ns, nm, "-c", cn, "--previous", "--timestamps",
                          f"--since={int(since)}s", check=False)
            if rp.returncode == 0:
                lines += rp.stdout.splitlines()
                cov["previous_fetched"].append(f"{ns}/{nm}/{cn}")
                if extra:
                    cov["gaps"].append(f"{ns}/{nm}/{cn}: {extra}")
            else:
                cov["gaps"].append(f"{ns}/{nm}/{cn}: {unavailable} "
                                   f"(--previous exit {rp.returncode}: "
                                   f"{rp.stderr.strip()[:200]})")
    return {"lines": lines, "coverage": cov}


def filter_cdc_lines(lines, comp_names):
    """The lines that mention a composition name; the cadence analysis reads only these."""
    return [ln for ln in lines if any(n in ln for n in comp_names)]


# Printed verbatim; tests/condition-capture asserts these EXACTLY, so a change to what they
# claim (including a bare negation) fails there. Rewording means updating that golden.
EVENT_LIST_WARNING = (
    "  WARNING: THE EVENT LIST IS INCOMPLETE. An Event note over the apiserver's 1024 bytes "
    "is refused with 'Server rejected event (will not retry!)' and lost permanently. This "
    "applies to Events carrying EventTime (the events/v1 recorder rest-dynamic-controller "
    "uses) and is independent of the oasgen-provider pin, so the LONG notes (stuck/errored "
    "resources) of an emitter that does not clamp are the ones missing. `kubectl describe` "
    "will not show them.")
THIN_LIST_LINE = (
    "  a thin event list is still not proof that nothing happened: Event notes over 1024 "
    "bytes (events carrying EventTime) are dropped by the apiserver, whatever the "
    "oasgen-provider pin")


def capture_events(kube, comps):
    """Read Kubernetes Events for each composition. THE LIST IS A LOWER BOUND.

    An Event whose note exceeds the apiserver's 1024-byte limit (NoteLengthLimit) is
    refused with "Server rejected event (will not retry!)" and lost permanently;
    `kubectl get events` and `kubectl describe` never show it. The limit is applied only to
    Events that carry EventTime, i.e. those written through client-go's events/v1 recorder,
    which is what rest-dynamic-controller uses; a legacy core/v1 Event has no EventTime and
    its message is not validated. It does not depend on the oasgen-provider pin. An emitter
    that does not clamp its own notes loses its long ones, which are the ones on stuck or
    errored resources. rest-dynamic-controller does clamp (event_clamp.go), so what is lost
    is another emitter's. A missing event is therefore NOT evidence that nothing happened. No verdict reads this list; event_rejections() counts the rejections
    in the captured controller log so the hole is reported, not silent.
    """
    ev = []
    for res, ns, name in comps:
        nsarg = ["-n", ns] if ns else ["-A"]
        d = kube.json("get", "events", *nsarg, "--field-selector",
                      f"involvedObject.name={name}")
        ev += [{"composition": f"{res}/{ns}/{name}", "type": e.get("type"),
                "reason": e.get("reason"), "message": e.get("message"),
                "lastTimestamp": e.get("lastTimestamp") or e.get("eventTime")}
               for e in d["items"]]
    return ev


REJECT_EXACT = "Server rejected event"
REJECT_LOOSE = "will not retry"
REJECT_SAMPLE_CAP = 5
REJECT_LINE_CHARS = 300
SRC_UNFILTERED = "unfiltered"
SRC_FILTERED = "filtered"
_INVOLVED = re.compile(r'involvedObject:\{[^}]*?Name:"?([A-Za-z0-9._-]+)')


def rejection_lines(lines):
    """Every raw line holding a rejection string, with NO composition-name filter.

    A client-go rejection line carries the Event's involvedObject, which may be a CHILD
    resource, and its text is client-go's, so it need not contain a composition name and
    filter_cdc_lines drops it.
    """
    return [ln for ln in lines if REJECT_EXACT in ln or REJECT_LOOSE in ln]


def event_rejections(lines, source=SRC_FILTERED):
    """Scan captured controller log lines for apiserver refusals of an Event.

    A line counts if it holds the exact client-go text `Server rejected event`, or the
    looser `will not retry`. Loose-only lines ARE counted in `total` and reported in
    `loose_only`; that is deliberate: a false positive costs one warning a reader can
    dismiss, a false negative reopens the silent hole.
    `source` says what `lines` was. SRC_UNFILTERED (record key event_rejection_lines, all
    controller log lines in the --since window): `total` is the full count for that window.
    SRC_FILTERED (cdc_log_lines of a record captured before that key existed: only lines
    naming a composition): `total` is a FLOOR, since a rejection naming only a child is gone.
    """
    hits = [ln for ln in lines if REJECT_EXACT in ln or REJECT_LOOSE in ln]
    exact = sum(1 for ln in hits if REJECT_EXACT in ln)
    samples = []
    for ln in hits[:REJECT_SAMPLE_CAP]:
        m = _INVOLVED.search(ln)
        samples.append({"involved_object": m.group(1) if m else None,
                        "exact": REJECT_EXACT in ln,
                        "line": ln[:REJECT_LINE_CHARS]})
    return {"total": len(hits), "exact": exact, "loose_only": len(hits) - exact,
            "samples": samples, "source": source}


CDC_CAPS_FROM = (2, 13, 160)   # first core-provider release whose cdc caps notes (plumbing v1.121.0)


def cdc_cap_state(rec):
    """('capped'|'drops'|'unknown', version-or-None) from the DEPLOYED core-provider version
    already in the record's provenance. Unparseable or absent is 'unknown', never a branch."""
    v = (((rec.get("provenance") or {}).get("core_provider")) or {}).get("version")
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(v)) if v else None
    if not m:
        return "unknown", v
    return ("capped" if tuple(int(x) for x in m.groups()) >= CDC_CAPS_FROM else "drops"), v


# A constant fact about the images in scripts/rdc-image-digests.yaml, not a state of any
# record: rest-dynamic-controller's event_clamp.go (present in every recorded
# image; check the tree before adding an older one) truncates its own Event notes to the apiserver's 1024 bytes
# instead of having the Event refused. cdc_cap_note's wording is DERIVED from this value, so
# inverting the claim means flipping it, and the tests pin both the value and the derivation.
RDC_CLAMPS_OWN_NOTES = True


def rdc_clamp_clause(clamps):
    """The sentence about rdc and the length cause, derived from the one boolean."""
    if clamps:
        what = ("clamp their own notes (event_clamp.go), so a length refusal is NOT expected "
                "from them: an rdc zero is not explained by an unguarded length cause, and a "
                "nonzero rdc count points at another cause")
    else:
        what = ("do NOT clamp their own notes, so a length refusal IS possible from them: an "
                "rdc zero is meaningful for the length cause, and a nonzero rdc count may be "
                "that cause")
    return ("The rest-dynamic-controller images this repo records "
            "(scripts/rdc-image-digests.yaml) " + what + ". This note says nothing about "
            "whether the running rdc image is one of those recorded")


def cdc_cap_note(rec):
    st, v = cdc_cap_state(rec)
    tail = "; the patterns match a refusal from ANY cause. " + rdc_clamp_clause(RDC_CLAMPS_OWN_NOTES)
    if st == "capped":
        return (f"deployed core-provider {v} >= 2.13.160, whose composition-dynamic-controller "
                "caps notes client-side: a cdc zero for the 1024-byte NOTE-LENGTH cause is "
                "expected, not reassurance" + tail)
    if st == "drops":
        return (f"deployed core-provider {v} < 2.13.160, whose composition-dynamic-controller "
                "does NOT cap notes: over-long cdc notes are refused and lost, so the cdc "
                "count is meaningful for the length cause, not structurally zero" + tail)
    return ("deployed core-provider version UNKNOWN (status.writtenBy absent or "
            "unparseable): whether the composition-dynamic-controller caps notes "
            "(core-provider >= 2.13.160) is not established, so a cdc zero is neither "
            "expected nor meaningful on that ground" + tail)


def component_report(rec):
    """Per component: what was read, what the count covers, and its own count.
    measured is False when no pod of that component was found: that is NOT MEASURED,
    never a count of 0."""
    by = rec.get("event_rejection_lines_by_component") or {}
    out = {}
    for key, needle in COMPONENTS:
        cov = (rec["log_coverage"] or {}).get(key)
        if cov is None:
            out[key] = {"needle": needle, "measured": False, "pods": [],
                        "previous_fetched": [], "gaps": ["record has no coverage entry"],
                        "total": None}
            continue
        er = event_rejections(by.get(key) or [], SRC_UNFILTERED)
        out[key] = {"needle": cov.get("needle", needle), "measured": bool(cov.get("pods")),
                    "pods": cov.get("pods") or [],
                    "previous_fetched": cov.get("previous_fetched") or [],
                    "gaps": cov.get("gaps") or [], "window_s": cov.get("window_s"),
                    "total": er["total"] if cov.get("pods") else None}
    return out


def live_capture(a):
    kube = Kube(a.context)
    comps = discover_compositions(kube)
    started = time.time()
    samples = []
    end = started + a.duration
    while True:
        samples.append(sample_once(kube, comps))
        if time.time() + a.interval > end:
            break
        time.sleep(a.interval)
    first = samples[0]["compositions"][0]["parent"] if samples[0]["compositions"] else {}
    since = int(time.time() - started) + 60
    logs = {key: read_component_logs(kube, since, needle) for key, needle in COMPONENTS}
    by_comp = {key: rejection_lines(v["lines"]) for key, v in logs.items()}
    return {"provenance": build_provenance(kube, first), "samples": samples,
            "events": capture_events(kube, comps),
            # cadence reads composition-dynamic-controller lines ONLY: rdc lines must never
            # reach it, parent pass times come from the cdc
            "cdc_log_lines": filter_cdc_lines(logs["cdc"]["lines"], [c[2] for c in comps]),
            "event_rejection_lines": [ln for key in by_comp for ln in by_comp[key]],
            "event_rejection_lines_by_component": by_comp,
            "log_coverage": {key: v["coverage"] for key, v in logs.items()}}


# ---------------------------------------------------------------------- analysis
QUEUED_FIELD_RE = re.compile(r'"queuedAt"\s*:\s*"[^"]*"|(?<![\w-])queuedAt=\S+')


def cdc_times(lines):
    """The COMPLETION clock: each line's own timestamp.

    queuedAt is stripped FIRST. Every line carries it -- the runtime binds it onto the context
    logger rather than logging it once (worker.go:536-542) -- so a line whose own stamp is
    missing or malformed would otherwise fall through to the first timestamp it does find,
    which is the ENQUEUE time. That silently mixes the two clocks this function exists to keep
    apart, and the mixture is invisible: every value is a real timestamp from the right run.
    Found by a test whose own fixture dropped a trailing Z."""
    ts = []
    for ln in lines:
        m = re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)",
                      QUEUED_FIELD_RE.sub("", ln))
        if m:
            ts.append(parse_ts(m.group(0)))
    return sorted(ts)


def passes_from(times, gap):
    passes = []
    for t in times:
        if not passes or t - passes[-1] >= gap:
            passes.append(t)
    return passes


# externalCreateRecoveryGracePeriod in unstructured-runtime (2 minutes, relayed from a
# reading of the runtime, not re-verified here). While a create is incomplete AND its
# pending stamp is younger than this, the runtime re-observes every 15s
# (externalCreateRecoveryReobserveInterval, present since v1.27.1).
CREATE_GRACE_S = 120.0
REOBSERVE_S = 15.0


UNCONFIRMED_NOTE = (
    "Every [create unconfirmed] verdict is a Synced-only flap (a Ready flap needs a prior "
    "Ready=True, which would confirm the create) and the parent reads only Ready, so none "
    "of them can bear on parent propagation.")

CONFIRMED, REFUSED, NOT_ATTEMPTED, UNCONFIRMED = (
    "confirmed", "refused", "not-attempted", "unconfirmed")


def create_state(rows):
    """Did this child's create actually run? (state, evidence)

    CONFIRMED      Ready was True in some sample, or the runtime recorded
                   external-create-succeeded.
    otherwise, with neither ever seen:
    REFUSED        Synced=False/ReconcileError was seen: the handler ran and the create
                   was refused (a 4xx). EXCLUDED from verdicts.
    NOT_ATTEMPTED  Synced reason ReconcileDeferred or ReconcilePaused: the runtime did NOT
                   call the handler (deferred this pass / reconciliation paused), so no
                   create was attempted. EXCLUDED from verdicts.
    UNCONFIRMED    no error, no defer, no pause: perhaps just slow. MEASURED, but every
                   verdict is flagged and it is counted, because it rests on a create
                   nobody saw succeed.
    ReconcileError wins over Deferred/Paused when both appear: the handler did run."""
    for _, ch, _ in rows:
        if (ch.get("ready") or {}).get("status") == "True":
            return CONFIRMED, ""
        if (ch.get("annotations") or {}).get("krateo.io/external-create-succeeded"):
            return CONFIRMED, ""
    tail = f"Ready never True in {len(rows)} sample(s); no external-create-succeeded"
    err = defer = None
    for _, ch, _ in rows:
        sy = ch.get("synced") or {}
        if sy.get("status") != "False":
            continue
        if sy.get("reason") == "ReconcileError" and err is None:
            err = sy
        if sy.get("reason") in ("ReconcileDeferred", "ReconcilePaused") and defer is None:
            defer = sy
    if err:
        return REFUSED, f"Synced=False/ReconcileError {err.get('message')!r}; {tail}"
    if defer:
        return NOT_ATTEMPTED, (f"Synced=False/{defer.get('reason')}: the runtime declined "
                               f"to call the handler / reconciliation is paused; {tail}")
    return UNCONFIRMED, tail


def create_pending_report(rows):
    """Per child: for how long was the create INCOMPLETE, by the predicate in
    create_pending_latch_check.latch_state (pending strictly newer than the newest of
    succeeded/failed/not-requested). Presence of the annotation alone is NOT 'pending':
    the stamp stays on the object after the create completes, and what clears the state
    is a newer clearer. Runs of consecutive incomplete samples are spans; a span's
    duration is sample-resolution (+/- one --interval)."""
    if not rows or any("annotations" not in r[1] for r in rows):
        return {"recorded": False}
    spans, cur, unorderable = [], None, []
    incomplete = within = 0
    for t, ch, _ in rows:
        ann = ch["annotations"]
        try:
            state = latch.latch_state(ann)
        except ValueError as e:
            unorderable.append(str(e))
            cur = None
            continue
        if state != latch.LATCHED:
            cur = None
            continue
        incomplete += 1
        in_grace = t - latch_epoch(ann[latch.PENDING]) <= CREATE_GRACE_S
        within += in_grace
        if cur is None:
            cur = {"first": t, "last": t, "stamp": ann[latch.PENDING]}
            spans.append(cur)
        cur["last"] = t
    return {"recorded": True, "samples": len(rows), "incomplete_samples": incomplete,
            "within_grace_samples": within, "unorderable": unorderable,
            "spans": [{"stamp": x["stamp"], "observed_s": x["last"] - x["first"]}
                      for x in spans]}


def latch_epoch(stamp):
    return latch._ts(stamp, "pending")[0].timestamp()


def _safe_state(ann):
    try:
        return latch.latch_state(ann)
    except ValueError:
        return None



def series(samples, comp, child):
    out = []
    for s in samples:
        for c in s["compositions"]:
            if c["composition"] == comp and child in c["children"] \
                    and "error" not in c["children"][child]:
                out.append((s["t"], c["children"][child], c["parent"]))
    return out


def find_flaps(rows, which):
    """Windows during which condition `which` was not True, bracketed by True on both
    sides. start/end come from lastTransitionTime where present (the controller's own
    record, finer than the sample interval) else from the sample times.

    A flap that began AND ended between two samples leaves status True on both, but moves
    lastTransitionTime. It is reported with `bound` set: its start is unknown, so D is an
    UPPER bound (end minus the earlier sample), never a measurement."""
    flaps, cur, seen_true, prev = [], None, False, None
    for t, ch, _ in rows:
        c = ch.get(which) or {}
        if c.get("status") == "True":
            ltt = c.get("lastTransitionTime")
            if cur is not None:
                # A child that reappears (NotFound -> back) keeps its OLD
                # lastTransitionTime, which predates the window: use it only if it
                # does not, else the sample time.
                lt = parse_ts(ltt) if ltt else None
                cur["end"] = lt if lt is not None and lt >= cur["start"] else t
                flaps.append(cur)
                cur = None
            elif prev is not None and ltt and ltt != prev[1] and prev[0] is not None:
                flaps.append({"which": which, "start": prev[0], "end": parse_ts(ltt),
                              "bound": True, "status": "hidden", "reasons": {"(hidden)"},
                              "messages": set()})
            seen_true, prev = True, (t, ltt)
        elif seen_true:
            if cur is None:
                cur = {"which": which, "start": t, "bound": False,
                       "status": c.get("status"), "reasons": set(), "messages": set()}
            cur["reasons"].add(c.get("reason"))
            if c.get("message"):
                cur["messages"].add(c["message"])
            if c.get("lastTransitionTime"):
                lt = parse_ts(c["lastTransitionTime"])
                if lt <= cur["start"]:
                    cur["start"] = lt
            prev = None
    return flaps


_MSG_PREFIX = re.compile(r"^(?:\d+ of \d+ managed children are not ready|"
                         r"managed children not healthy): ")


def parse_names(msg):
    """The child names a parent Ready message lists, or None when the message is not one
    of the two known formats (never guess). Formats, from core-provider:
        "N of M managed children are not ready: a, b, c (+N more)"
        "managed children not healthy: a, b, c (+N more)"
    An empty/absent message is the healthy state and lists nothing ([])."""
    if not msg:
        return []
    m = _MSG_PREFIX.match(msg)
    if not m:
        return None
    rest = re.sub(r"\s*\(\+\d+ more\)\s*$", "", msg[m.end():])
    return [t.strip() for t in rest.split(", ") if t.strip()]


def _count(msg):
    m = re.match(r"\s*(\d+) of (\d+) ", msg or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _fmt(r):
    return f"{r.get('status')}/{r.get('reason')}/{r.get('message')!r}"


def _pass_without_write(rows, in_win, margin):
    """True/False/None. Did the parent's resourceVersion stay put across at least one
    pass inside the window? Compares the last sample at or before the pass with the first
    sample more than `margin` seconds after it. None when no pass has both samples."""
    tested = False
    for p in in_win:
        pre = [r for r in rows if r[0] <= p]
        post = [r for r in rows if r[0] > p + margin]
        if not pre or not post:
            continue
        tested = True
        if pre[-1][2].get("resourceVersion") == post[0][2].get("resourceVersion"):
            return True
    return False if tested else None


def parent_evidence(rows, flap, P, concurrent):
    """What did the PARENT show for this flap? Returns (evidence, parent_was_down, context).

    lastTransitionTime moves ONLY when a condition's status changes (condition.Upsert
    keeps the old time when the status is unchanged), so a parent already Ready!=True
    rewrites reason/message and leaves the timestamp alone. Priority:
      1. ATTRIBUTABLE message diff: this child's NAME appears in / disappears from the
         parent's Ready message between consecutive samples. The message lists at most 3
         children ("a, b, c (+N more)"), so a flapping child is often not named.
      2. A count-only change ("4 of 36" -> "5 of 36") is "some child", not this one: it
         is recorded as UNATTRIBUTED COUNT CHANGE and counts as evidence only when this
         was the sole Ready flap in the window (`concurrent` == 1), which is stated.
      3. A STATUS transition (lastTransitionTime in window, or parent not-True when it was
         True at start).
    resourceVersion is NOT evidence of propagation (it moves on any write); it is only the
    no-write test that NOT PROPAGATED requires, applied in classify().
    """
    start, end, name = flap["start"], flap["end"], flap["child"]
    hi = end + (P or 0)
    before = [r for r in rows if r[0] <= start]
    base = (before[-1] if before else rows[0])[2].get("ready") or {}
    was_down = base.get("status") != "True"
    ctx = []
    for i in range(1, len(rows)):
        t, _, cur = rows[i]
        if not (start <= t <= hi):
            continue
        pr, cr = rows[i - 1][2].get("ready") or {}, cur.get("ready") or {}
        if pr.get("message") == cr.get("message") and pr.get("reason") == cr.get("reason"):
            continue
        shown = f"before {_fmt(pr)} -> after {_fmt(cr)}"
        pn, cn = parse_names(pr.get("message")), parse_names(cr.get("message"))
        if pn is None or cn is None:
            ctx.append(f"message not in a known format, attribution unavailable: {shown}")
            continue
        if (name in pn) != (name in cn):
            return (f"attributable (name {'gained' if name in cn else 'lost'}"
                    f" at +{t-start:.0f}s): {shown}", was_down, ctx)
        pc, cc = _count(pr.get("message")), _count(cr.get("message"))
        if pc and cc and pc != cc:
            if concurrent == 1:
                return (f"count change attributable only because this was the SOLE Ready "
                        f"flap in the window (+{t-start:.0f}s): {shown}", was_down, ctx)
            ctx.append(f"UNATTRIBUTED COUNT CHANGE ({concurrent} Ready flaps overlapped "
                       f"the window): {shown}")
        else:
            ctx.append(f"parent message/reason changed but does not name {name!r}: {shown}")
    if not was_down:
        for t, _, par in rows:
            r = par.get("ready") or {}
            if start <= t <= hi and r.get("status") != "True":
                return (f"status transition: parent Ready={_fmt(r)} sampled at "
                        f"+{t-start:.0f}s", was_down, ctx)
    for t, _, par in rows:
        ltt = (par.get("ready") or {}).get("lastTransitionTime")
        if ltt and start <= parse_ts(ltt) <= hi:
            return (f"status transition: parent Ready lastTransitionTime {ltt} falls in "
                    "the window", was_down, ctx)
    return None, was_down, ctx


def classify(flap, rows, passes, P, concurrent=1, margin=DEFAULT_PASS_GAP_S):
    D = flap["end"] - flap["start"]
    bound = flap.get("bound", False)
    in_win = [p for p in passes if flap["start"] <= p <= flap["end"]]
    if P is None:
        rel = "D vs P: UNDEFINED (fewer than 2 parent passes observed)"
    else:
        rel = (("D < P" if D < P else "D >= P") +
               f"  (D={'<=' if bound else ''}{D:.1f}s, P={P:.1f}s)")
        if bound and D >= P:
            rel += "  [D is only an upper bound: start fell between samples]"
    # A Synced flap is invisible to the parent unless the child's READY also flapped over
    # the same window: the cdc reads Ready, not Synced. Decided from Ready's own flaps
    # (non-True bracketed by True), so a child whose Ready is steady at False is invisible
    # too: nothing about Ready moved.
    ready_down = any(g["start"] <= flap["end"] and g["end"] >= flap["start"]
                     for g in find_flaps(rows, "ready"))
    if flap["which"] == "synced" and not ready_down:
        verdict = ("INVISIBLE TO PARENT: the child's Ready did not flap; only Synced "
                   "flapped, and the parent decides on Ready")
        return {"D": D, "relation": rel, "passes_in_window": len(in_win),
                "verdict": verdict}
    ev, was_down, ctx = parent_evidence(rows, flap, P, concurrent)
    if ev:
        verdict = f"PROPAGATED ({ev})"
    elif P is None:
        verdict = "INDETERMINATE (no pass interval to compare D against)"
    elif not in_win and D < P:
        verdict = ("NOT SAMPLED: D < P and no parent pass fell inside the flap; the "
                   "parent never had the chance to observe it. This is NOT a "
                   "propagation failure")
    elif bound and D >= P:
        verdict = ("INDETERMINATE: the flap began between samples, so D is only an "
                   "upper bound that is not below P; shorten --interval")
    elif not in_win:
        verdict = ("INDETERMINATE: D >= P yet the pass log shows no pass inside the "
                   "window; either the cdc log has a gap or a pass was skipped (never "
                   "measured anywhere; the cadence is steady at 180.0s even under load), "
                   "so neither 'not sampled' nor 'not propagated' can be claimed")
    elif was_down:
        verdict = ("NOT ASSESSABLE: the parent was already Ready != True at flap start "
                   "(no status transition available to make) and no change attributable "
                   "to this child appeared. Neither propagation nor its failure")
    else:
        nowrite = _pass_without_write(rows, in_win, margin)
        if nowrite is True:
            verdict = (f"NOT PROPAGATED: {len(in_win)} parent pass(es) fell inside the "
                       "flap, the parent's resourceVersion did not move across at least "
                       "one of them (no write attempted), and Ready showed nothing")
        elif nowrite is False:
            verdict = ("NOT ASSESSABLE: the parent WAS written across every pass in the "
                       "window (resourceVersion moved) but nothing attributable to this "
                       "child changed; something was written and it cannot be said to "
                       "be about this child")
        else:
            verdict = ("NOT ASSESSABLE: no sample brackets any pass inside the window, so "
                       "'no write across a pass' cannot be tested; shorten --interval")
    # raw strings beside every verdict, so a reader can judge the diff themselves
    before = [r for r in rows if r[0] <= flap["start"]]
    pre = (before[-1] if before else rows[0])[2].get("ready") or {}
    post = [r for r in rows if r[0] <= flap["end"] + (P or 0)][-1][2].get("ready") or {}
    verdict += f"  [parent Ready at flap start: {_fmt(pre)}; at window end: {_fmt(post)}]"
    if ctx:
        verdict += "  [context: " + "; ".join(ctx) + "]"
    return {"D": D, "relation": rel, "passes_in_window": len(in_win), "verdict": verdict}


def mismatches(samples, comp):
    """status.managed is what the parent RECORDED when it last wrote the release, not
    what exists now. State every disagreement with live existence."""
    out, absent, skipped, counts = [], {}, set(), set()
    n = 0
    for s in samples:
        for c in s["compositions"]:
            if c["composition"] != comp:
                continue
            n += 1
            for k, v in c["children"].items():
                if v.get("absent"):
                    absent[k] = absent.get(k, 0) + 1
            skipped.update(c.get("managed_skipped_no_get") or [])
            mc, me = c["parent"].get("managedChildrenCount"), c.get("managed_entries")
            if mc is not None and me is not None and mc != me:
                counts.add((mc, me))
    for k, v in sorted(absent.items()):
        out.append(f"recorded in status.managed but NotFound live in {v} of {n} "
                   f"sample(s): {k} (deleted out of band, or not yet created)")
    for k in sorted(skipped):
        out.append(f"entry {k} is malformed; the parent counts it healthy without a GET, "
                   "so it was not fetched")
    for mc, me in sorted(counts):
        out.append(f"status.managedChildrenCount={mc} but status.managed holds {me} "
                   "entries")
    return out


def analyse(rec, pass_gap=DEFAULT_PASS_GAP_S):
    a_gap = pass_gap
    samples = rec.get("samples") or []
    if not samples:
        raise NothingFound("the record holds 0 samples")
    if len(samples) < MIN_SAMPLES:
        raise NothingFound(f"the record holds {len(samples)} sample(s); at least "
                           f"{MIN_SAMPLES} are needed to see any transition")
    comps = sorted({c["composition"] for s in samples for c in s["compositions"]})
    if len(comps) < MIN_COMPOSITIONS:
        raise NothingFound(f"no compositions in any sample (found {len(comps)}, "
                           f"expected >= {MIN_COMPOSITIONS})")
    lines = rec.get("cdc_log_lines") or []
    times = cdc_times(lines)
    cdc_cov = (rec.get("log_coverage") or {}).get("cdc")
    if cdc_cov is not None and not cdc_cov.get("pods"):
        raise NothingFound("no composition-dynamic-controller pod found on the cluster; "
                           "there are no cdc log lines to read parent pass times from")
    if len(times) < MIN_CDC_LINES:
        raise NothingFound(f"no cdc log lines mentioning the composition(s) with a "
                           f"parseable timestamp ({len(lines)} line(s) given, "
                           f"{len(times)} timestamped; expected >= {MIN_CDC_LINES}); "
                           "parent pass times cannot be derived")
    passes = passes_from(times, pass_gap)
    if rec.get("event_rejection_lines") is not None:
        rejections = event_rejections(rec["event_rejection_lines"], SRC_UNFILTERED)
        if rec.get("log_coverage"):
            rejections["components"] = component_report(rec)
    else:
        rejections = event_rejections(lines, SRC_FILTERED)
    # TWO CLOCKS, and each question takes the one that answers it.
    #   cadence / "should a pass have happened in this window"  -> the ENQUEUE clock, because
    #       that is when the scheduler acted; the completion clock lags it by the queue wait.
    #   "did the parent actually SAMPLE during the flap"         -> the COMPLETION clock, kept
    #       below as `passes`, because the state a worker saw is the state at read time.
    sched = passes_from(enqueue_times(lines), ENQUEUE_CLUSTER_S)
    if len(sched) >= MIN_PASSES_FOR_P:
        basis, clock = sched, "enqueue (queuedAt)"
    else:
        basis, clock = passes, "completion (log line timestamps; no queuedAt found)"
    gaps = [b - a for a, b in zip(basis, basis[1:])]
    P = statistics.median(gaps) if len(basis) >= MIN_PASSES_FOR_P else None
    report = {"passes_observed": len(passes), "P": P, "P_clock": clock,
              "scheduler_passes": len(sched), "pass_gaps": gap_summary(gaps),
              "queue_lag": lag_summary(sched, times),
              "events_captured": len(rec.get("events") or []),
              "event_rejections": rejections,
              "compositions": {}, "children": 0, "excluded": [], "unconfirmed": []}
    for comp in comps:
        kids = sorted({k for s in samples for c in s["compositions"]
                       if c["composition"] == comp for k in c["children"]})
        if len(kids) < MIN_CHILDREN:
            states = {c.get("managed_state", "unknown") for s in samples
                      for c in s["compositions"] if c["composition"] == comp}
            what = []
            if "absent" in states:
                what.append("status.managed is ABSENT: the inventory was never recorded "
                            "(core-provider reports Ready=False/InventoryNotRecorded)")
            if "empty" in states:
                what.append("status.managed is present but EMPTY: the parent recorded an "
                            "inventory with nothing in it (Ready=True/Available)")
            if not what:
                what.append("status.managed state was not recorded in this record")
            raise NothingFound(f"composition {comp} has 0 children in every sample "
                               f"(expected >= {MIN_CHILDREN}); " + "; ".join(what))
        rvs = [c["parent"].get("resourceVersion") for s in samples
               for c in s["compositions"] if c["composition"] == comp]
        entry = {"parent_writes_seen": len(set(rvs)) - 1, "children": {},
                 "mismatches": mismatches(samples, comp)}
        per, pending, states = {}, {}, {}
        for k in kids:
            rows = series(samples, comp, k)
            if not rows:
                report["excluded"].append((comp, k, REFUSED,
                                           "no readable sample of this child"))
                continue
            cstate, why = create_state(rows)
            if cstate in (REFUSED, NOT_ATTEMPTED):
                report["excluded"].append((comp, k, cstate, why))
                continue
            states[k] = (cstate, why)
            if cstate == UNCONFIRMED:
                report["unconfirmed"].append((comp, k, why))
            pending[k] = create_pending_report(rows)
            per[k] = (rows, find_flaps(rows, "ready") + find_flaps(rows, "synced"))
        ready_flaps = [f for _, fl in per.values() for f in fl if f["which"] == "ready"]
        for k, (rows, flaps) in per.items():
            out = []
            for f in flaps:
                f = dict(f, child=(rows[-1][1].get("name") or k.rsplit("/", 1)[-1]))
                hi = f["end"] + (P or 0)
                conc = sum(1 for g in ready_flaps
                           if g["start"] <= hi and g["end"] >= f["start"])
                cl = classify(f, rows, passes, P, conc, a_gap)
                if states[k][0] == UNCONFIRMED:
                    cl["verdict"] += "  [create unconfirmed]"
                out.append(dict(f, concurrent_ready_flaps=conc, **cl))
            entry["children"][k] = {
                "samples": len(rows),
                "child_writes_seen": len({r[1].get("resourceVersion") for r in rows}) - 1,
                "create_state": states[k][0], "create_pending": pending[k],
                "flaps": out}
            report["children"] += 1
        report["compositions"][comp] = entry
    exc = report["excluded"]
    confirmed = report["children"] - len(report["unconfirmed"])
    report["premise"] = None
    if confirmed < MIN_CHILDREN and (exc or report["unconfirmed"]):
        nref = sum(1 for e in exc if e[2] == REFUSED)
        nna = sum(1 for e in exc if e[2] == NOT_ATTEMPTED)
        nun = len(report["unconfirmed"])
        first = (exc or [(None, k, None, w) for _, k, w in report["unconfirmed"]])[0]
        msg = (f"no child's create was confirmed, so no verdict rests on an established "
               f"create ({nref} refused, {nna} not attempted, {nun} unconfirmed; expected "
               f">= {MIN_CHILDREN} confirmed). First: {first[1]}: {first[3]}")
        if not report["unconfirmed"]:
            # refused / not attempted only: no transitions were observed to show
            raise NothingFound(msg)
        # unconfirmed children WERE observed: keep that data, but the run still fails
        report["premise"] = {"message": msg, "header": (
            f"PREMISE FAILED: no child's create was confirmed ({nref} refused, {nna} not "
            f"attempted, {nun} unconfirmed). The verdicts below are what was observed; "
            "none of them rests on an established create, so none should be cited as a "
            "result.\n" + UNCONFIRMED_NOTE)}
        return report
    if report["children"] < MIN_CHILDREN:
        raise NothingFound("no children found")
    return report


def render_pending(cp):
    if not cp.get("recorded"):
        return ("create-pending: NOT RECORDED (this record has no annotations); the "
                "15s create-recovery re-observe cannot be ruled in or out")
    if cp["unorderable"]:
        return "create-pending: UNORDERABLE stamp(s): " + "; ".join(cp["unorderable"])
    if not cp["spans"]:
        return (f"create-pending: never incomplete in {cp['samples']} samples "
                "(the 15s create-recovery re-observe was not active)")
    sp = "; ".join(f"stamp {x['stamp']} observed incomplete for {x['observed_s']:.0f}s"
                   for x in cp["spans"])
    return (f"create-pending: INCOMPLETE in {cp['incomplete_samples']} of "
            f"{cp['samples']} samples, {len(cp['spans'])} span(s) [{sp}] (sample "
            f"resolution, +/- one --interval); {cp['within_grace_samples']} sample(s) within the "
            f"{CREATE_GRACE_S:.0f}s grace, where the runtime re-observes every "
            f"{REOBSERVE_S:.0f}s. Those 15s re-observes are NOT the mechanism of any "
            "hint arm")


VERDICTS = ("PROPAGATED", "NOT PROPAGATED", "NOT SAMPLED", "NOT ASSESSABLE",
            "INDETERMINATE", "INVISIBLE TO PARENT")


def verdict_counts(rep):
    n = {v: 0 for v in VERDICTS}
    for e in rep["compositions"].values():
        for c in e["children"].values():
            for f in c["flaps"]:
                lab = max((v for v in VERDICTS if f["verdict"].startswith(v)), key=len)
                n[lab] += 1
    return n


def render(rec, rep):
    o = []
    o.append("== provenance ==")
    for k, v in (rec.get("provenance") or {}).items():
        o.append(f"  {k}: {json.dumps(v, sort_keys=True)}")
    o.append("== events ==")
    er = rep["event_rejections"]
    if er["total"]:
        o.append(f"  events captured: {rep['events_captured']}  \u00b7  events REJECTED BY THE "
                 f"APISERVER: {er['total']} ({er['exact']} exact, {er['loose_only']} "
                 "looser-match only)")
        o.append("  count source: the UNFILTERED controller log (every line in the --since "
                 "window)" if er["source"] == SRC_UNFILTERED else
                 "  count source: FLOOR, from composition-named lines only (record has no "
                 "event_rejection_lines); rejections naming only a child are not counted")
        o.append(EVENT_LIST_WARNING)
        for sm in er["samples"]:
            o.append(f"    rejected: involvedObject={sm['involved_object'] or 'not in line'}"
                     f"{'' if sm['exact'] else ' (looser match)'}: {sm['line']}")
        if er["total"] > len(er["samples"]):
            o.append(f"    ... {er['total'] - len(er['samples'])} more not shown")
    else:
        head = (f"  events captured: {rep['events_captured']}  \u00b7  events REJECTED BY "
                "THE APISERVER: ")
        comps = er.get("components")
        if er["source"] == SRC_UNFILTERED and comps:
            holes = [k for k, c in comps.items() if not c["measured"] or c["gaps"]]
            if holes:
                o.append(head + "none seen in what was read (NOT a zero: "
                         + ", ".join(holes) + " not fully covered, see coverage below)")
            else:
                o.append(head + "0 in the scanned logs (every pod of both components "
                         "read over the --since window, unfiltered; see coverage below)")
        elif er["source"] == SRC_UNFILTERED:
            o.append(head + "0 in the captured window of the composition-dynamic-"
                     "controller log ONLY (this record has no log_coverage: the "
                     "rest-dynamic-controller pods, which emit the Events for the managed "
                     "resources, were NOT read, so this says nothing about them)")
        else:
            o.append(head + "none seen in the captured window (FLOOR, not a zero: this "
                     "record has no event_rejection_lines, so only log lines naming a "
                     "composition were scanned and the window is bounded by --since; this "
                     "does NOT show that zero occurred)")
        o.append(THIN_LIST_LINE)
    for key, c in (er.get("components") or {}).items():
        if not c["measured"]:
            o.append(f"  rejection coverage {key} ({c['needle']}): NOT MEASURED, no pod "
                     "whose image matches was found; the count above says nothing about it")
            continue
        prev = (f"--previous included for {', '.join(c['previous_fetched'])}"
                if c["previous_fetched"] else "--previous: none fetched (no restart reported inside the window)")
        o.append(f"  rejection coverage {key} ({c['needle']}): scanned "
                 f"{', '.join(c['pods'])}; {prev}; {c['total']} rejection line(s) in the "
                 f"last {c.get('window_s', '?')}s window")
        for g in c["gaps"]:
            o.append(f"    GAP (count is a floor for this component): {g}")
    if er.get("components"):
        o.append("  note: " + cdc_cap_note(rec))
    o.append("== parent passes (from cdc log timestamps) ==")
    P = rep["P"]
    o.append(f"  passes observed: {rep['passes_observed']}   "
             f"P (median interval): {'%.1fs' % P if P is not None else 'UNDEFINED'}")
    o.append(f"  P measured on the {rep.get('P_clock', 'completion')} clock   "
             f"(scheduler passes seen: {rep.get('scheduler_passes', 0)})")
    lag = rep.get("queue_lag")
    if lag:
        o.append(f"  enqueue -> first line over {lag['n']} pass(es): median "
                 f"{lag['median_s']}s  min {lag['min_s']}s  max {lag['max_s']}s"
                 "   (queue wait; contention moves THIS, not the cadence)")
    gs = rep.get("pass_gaps")
    if gs:
        o.append(f"  achieved cadence over {gs['n']} interval(s): "
                 f"median {gs['median_s']}s  min {gs['min_s']}s  max {gs['max_s']}s")
        if gs["dropped_tick_candidates"]:
            o.append(f"  DROPPED PASS CANDIDATES: {gs['dropped_tick_candidates']} gap(s) at or "
                     f"above {DROPPED_TICK_FACTOR}x the median -> {gs['dropped_tick_gaps_s']}s. "
                     "No skipped pass has ever been measured (the one apparent sighting was an "
                     "artefact of the completion clock and was retracted), so treat this as a "
                     "finding about THIS run and check the clock above before believing it")
    conf = (((rec.get("provenance") or {}).get("cdc") or {}).get("resync") or {})
    if conf:
        cs = go_duration_s(conf.get("value"))
        src = conf.get("source")
        if cs is None:
            o.append(f"  configured resync {conf.get('value')!r} ({src}) -- NOT compared: "
                     "not a parseable Go duration")
        elif P is None:
            o.append(f"  configured resync {cs:.1f}s ({src}) -- NOT compared: no achieved "
                     "cadence (fewer than two passes)")
        else:
            ratio = P / cs
            o.append(f"  configured {cs:.1f}s ({src})  vs  achieved median {P:.1f}s   "
                     f"ratio {ratio:.2f}x"
                     + ("   <-- DIVERGENT" if abs(ratio - 1.0) > 0.1 else ""))
    o.append(f"== vendor GETs ==\n  {VENDOR_GETS.splitlines()[0]} (reason: see --help)")
    for comp, e in rep["compositions"].items():
        o.append(f"== {comp}   parent writes seen: {e['parent_writes_seen']} ==")
        for m in e["mismatches"]:
            o.append(f"  MISMATCH: {m}")
        for k, c in e["children"].items():
            o.append(f"  child {k}: {c['samples']} samples, "
                     f"{c['child_writes_seen']} writes seen, {len(c['flaps'])} flap(s)"
                     + ("  [create unconfirmed]" if c["create_state"] == UNCONFIRMED else ""))
            o.append("    " + render_pending(c["create_pending"]))
            for f in c["flaps"]:
                o.append(f"    flap on {f['which']}: reasons={sorted(map(str, f['reasons']))}"
                         f"  D={'<=' if f.get('bound') else ''}{f['D']:.1f}s  P={'%.1fs' % P if P is not None else 'n/a'}"
                         f"  passes observed={rep['passes_observed']}"
                         f"  passes in window={f['passes_in_window']}"
                         f"  Ready flaps overlapping window={f['concurrent_ready_flaps']}")
                o.append(f"      relation: {f['relation']}")
                o.append(f"      verdict:  {f['verdict']}")
    n = verdict_counts(rep)
    o.append("== VERDICT SUMMARY (%d flap(s)) ==" % sum(n.values()))
    for v in VERDICTS:
        o.append(f"  {v:20s} {n[v]}")
    exc = rep["excluded"]
    o.append(f"  {'CREATE REFUSED':20s} {sum(1 for e in exc if e[2] == REFUSED)}  "
             "(excluded from every verdict above)")
    o.append(f"  {'CREATE NOT ATTEMPTED':20s} {sum(1 for e in exc if e[2] == NOT_ATTEMPTED)}  "
             "(excluded from every verdict above)")
    o.append(f"  {'CREATE UNCONFIRMED':20s} {len(rep['unconfirmed'])}  "
             "(measured; every verdict for these children is flagged [create unconfirmed])")
    if rep["unconfirmed"]:
        o.append("    " + UNCONFIRMED_NOTE)
    for comp, k, st, why in exc:
        if st == REFUSED:
            o.append("    PRECONDITION FAILED: create refused, nothing was measured for "
                     f"this child: {k} ({why})")
        else:
            o.append("    PRECONDITION FAILED: create not attempted, nothing was measured "
                     f"for this child: {k} ({why})")
    for comp, k, why in rep["unconfirmed"]:
        o.append(f"    create unconfirmed (measured, flagged): {k} ({why})")
    if n["NOT ASSESSABLE"] > sum(n.values()) / 2:
        o.append("  NOTE: most flaps are NOT ASSESSABLE. The parent's status cannot "
                 "attribute them at this scale (three-name cap, parent already not "
                 "Ready); that is a finding about observability, not a failure of the run.")
    return "\n".join(o)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 epilog=VENDOR_GETS,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--context", default=os.environ.get("KUBE_CONTEXT"))
    ap.add_argument("--duration", type=float, default=600)
    ap.add_argument("--interval", type=float, default=5,
                    help="seconds between samples (default 5). A flap that starts and "
                         "ends between two samples only gets an upper bound on D; if "
                         "that bound is not below P the verdict is INDETERMINATE and "
                         "the remedy is a smaller --interval. P comes ONLY from cdc log "
                         "pass timestamps, with no fallback to the configured resync")
    ap.add_argument("--pass-gap", type=float, default=DEFAULT_PASS_GAP_S,
                    help="cdc log lines closer than this are one parent pass")
    ap.add_argument("--fixture", help="analyse this recorded JSON instead of a cluster")
    ap.add_argument("--capture-out", help="write the raw record here")
    a = ap.parse_args(argv)
    try:
        if a.fixture:
            rec = json.load(open(a.fixture))
        else:
            if not a.context:
                print("ERROR: pass --context (or KUBE_CONTEXT); refusing to use the "
                      "current-context of whatever kubeconfig is ambient", file=sys.stderr)
                return 2
            rec = live_capture(a)
        if a.capture_out:
            json.dump(rec, open(a.capture_out, "w"), indent=1, default=str)
        rep = analyse(rec, a.pass_gap)
    except NothingFound as e:
        print(f"NOTHING FOUND: {e}", file=sys.stderr)
        return 3
    except (RuntimeError, OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if rep.get("premise"):
        print(rep["premise"]["header"])
        print(render(rec, rep))
        print(f"NOTHING FOUND: {rep['premise']['message']}", file=sys.stderr)
        return 3
    print(render(rec, rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
