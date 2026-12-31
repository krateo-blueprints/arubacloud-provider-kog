#!/usr/bin/env python3
"""Static validation of the generated artifacts (no cluster needed):
  * the vendored Aruba OAS documents are UNMODIFIED (sha256 vs openapi/CHECKSUMS.txt);
  * every RestDefinition verb path+method exists in its referenced OAS;
  * every fieldMapping.inPath is a real path parameter of that verb's path;
  * every oasPath configmap:// reference resolves to a generated ConfigMap;
  * all RestDefinition / ConfigMap / sample / restaction YAML is parseable;
  * every Composition chart passes `helm lint` and renders valid YAML with
    `helm template` (skipped with a warning if the helm binary is absent).
Exits non-zero if anything fails.
"""
import ast
import copy
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import warnings
import sys

import yaml

ROOT = os.path.join(os.path.dirname(__file__), "..")
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from providers import CONFIGMAP_PROVIDERS, PROVIDERS  # one list; see scripts/providers.py


# Verbatim from the RestDefinition CRD (ogen.krateo.io_restdefinitions.yaml).
OASPATH_PATTERN = r"^(configmap:\/\/([a-z0-9-]+)\/([a-z0-9-]+)\/([a-zA-Z0-9.-_]+)|https?:\/\/\S+)$"


def _refuse_under_optimize():
    """Bare asserts are the control layer here; `python -O` / PYTHONOPTIMIZE strips them
    and the run would exit 0 having checked nothing. A control that cannot run must not
    report success (#205). Exits 1 (never 2: 2 means VOID elsewhere in this repo)."""
    import sys as _s
    if _s.flags.optimize or not __debug__:
        _s.exit("validate.py: refusing to run under python -O / PYTHONOPTIMIZE -- assert "
                "statements are stripped, so its controls would be silently skipped")


def main():
    _refuse_under_optimize()
    os.chdir(ROOT)
    errors = []
    verify_oas_unmodified(errors)
    # CONFIGMAP_PROVIDERS, not PROVIDERS: a verb may resolve against a document
    # that is not a provider of its own. compute11 is exactly that -- it ships as
    # a ConfigMap and carries CloudServer's create, but generates no resources.
    specs = {p: json.load(open(f"openapi/{fn}"))
             for p, fn in CONFIGMAP_PROVIDERS.items()}
    cm_names = {yaml.safe_load(open(f))["metadata"]["name"]
                for f in glob.glob("configmaps/*.yaml")}

    rds = glob.glob("restdefinitions/**/*.yaml", recursive=True)
    for f in rds:
        doc = yaml.safe_load(open(f))
        prov = f.split(os.sep)[1]
        spec = specs[prov]
        oas_path = doc["spec"]["oasPath"]
        # Mirror the RestDefinition CRD's own oasPath pattern. Note the key segment's
        # class is [a-zA-Z0-9.-_] -- a RANGE '.'-'_' that excludes '-', so a ConfigMap
        # key containing a hyphen is rejected by the API server. Checking it here turns
        # an apply-time failure into a validation-time one.
        if not re.match(OASPATH_PATTERN, oas_path):
            errors.append(f"{f}: oasPath rejected by the CRD pattern: {oas_path}")
        cm = oas_path.split("/")[3]
        if cm not in cm_names:
            errors.append(f"{f}: oasPath ConfigMap '{cm}' not found")
        for v in doc["spec"]["resource"]["verbsDescription"]:
            p, m = v["path"], v["method"].lower()
            # A verb may override the document it resolves against (oasgen 0.34.0,
            # #227). Checking every verb against the RESOURCE's document would then
            # be checking the wrong file: CloudServer's create is a POST that exists
            # only in compute-provider_v1.1.json, and validating it against
            # compute-provider.json reports a missing method that is not missing.
            vspec, vlabel = spec, prov
            if v.get("oasPath"):
                if not re.match(OASPATH_PATTERN, v["oasPath"]):
                    errors.append(f"{f}: {v['action']} oasPath rejected by the CRD "
                                  f"pattern: {v['oasPath']}")
                    continue
                vcm = v["oasPath"].split("/")[3]
                if vcm not in cm_names:
                    errors.append(f"{f}: {v['action']} oasPath ConfigMap '{vcm}' "
                                  f"not found")
                    continue
                vprov = v["oasPath"].rsplit("/", 1)[-1].removesuffix(".json")
                if vprov not in specs:
                    errors.append(f"{f}: {v['action']} oasPath names an unknown "
                                  f"document: {vprov}")
                    continue
                vspec, vlabel = specs[vprov], vprov
            if p not in vspec["paths"]:
                errors.append(f"{f}: path missing in {vlabel} OAS: {p}")
            elif m not in vspec["paths"][p]:
                errors.append(f"{f}: method {m.upper()} not on {p} in {vlabel} OAS")
            pps = re.findall(r"\{([^}]+)\}", p)
            for rfm in v.get("fieldMapping", []):
                if "inPath" in rfm and rfm["inPath"] not in pps:
                    errors.append(f"{f}: {v['action']} inPath '{rfm['inPath']}' not in {pps}")
            # Async poll path contract, mirroring oasgen >= 0.18.0's own admission
            # check (restdefinition/helper.go validateAsyncPollPaths):
            #   1. the poll path must be an EXACT key of the OAS paths object --
            #      paths are resolved by exact string lookup (restclient.go);
            #   2. it must contain the {handleParam} token, i.e. the parameter the
            #      extracted operation handle binds to. handleParam defaults to
            #      "operationId" when not declared.
            poll = v.get("async", {}).get("poll", {})
            if poll.get("path"):
                handle = poll.get("handleParam") or "operationId"
                if poll["path"] not in spec["paths"]:
                    errors.append(f"{f}: async poll path not in OAS verbatim: {poll['path']}")
                if "{" + handle + "}" not in poll["path"]:
                    errors.append(f"{f}: async poll path lacks the {{{handle}}} token "
                                  f"(handleParam={poll.get('handleParam', '<default>')})")
                if not poll.get("statusPath") or not poll.get("successValues"):
                    errors.append(f"{f}: async poll missing statusPath/successValues")

    for f in (glob.glob("samples/**/*.yaml", recursive=True)
              + glob.glob("configmaps/*.yaml")
              + glob.glob("restactions/**/*.yaml", recursive=True)):
        try:
            list(yaml.safe_load_all(open(f)))
        except Exception as e:
            errors.append(f"{f}: {e}")

    verify_sample_versions(errors, specs)
    verify_composition_apiversion(errors)
    verify_documented_pin(errors)
    verify_pin_sources_agree(errors)
    verify_pin_restatements(errors)
    verify_no_builtin_shadowing(errors)
    verify_restaction_filter_envelope(errors)
    verify_no_env_assignment_after_command(errors)
    verify_restaction_path_cannot_reach_root(errors)
    verify_restaction_jq_compiles(errors)
    verify_restaction_jq_controls(errors)
    verify_ga_chain_shape(errors)
    verify_no_return_in_finally(errors)
    verify_create_pending_predicate(errors)
    verify_identifiers_resolve_on_both_sides(errors)
    verify_chain_configuration_refs(errors)
    verify_maturity_counts_match(errors)
    verify_parity_page_names_every_kind(errors)
    verify_status_fields_exist_in_response_schema(errors)
    verify_create_absence_is_declared(errors)
    verify_findby_query_params_cannot_exclude_target(errors)
    verify_asserts_have_optimize_guard(errors)
    charts = validate_charts(errors)
    validate_composition_generated(errors)

    print(f"Checked {len(rds)} RestDefinitions, {len(cm_names)} ConfigMaps, {charts} chart(s).")
    if errors:
        print(f"{len(errors)} ERROR(S):")
        for e in errors:
            print("  -", e)
        sys.exit(1)
    print("OK: verb paths/methods exist in their OAS; oasPaths resolve; YAML valid; charts render.")


def verify_oas_unmodified(errors):
    """The vendored specs are Aruba's published documents, byte-for-byte. This repo
    deliberately performs NO OAS rewriting -- KOG adapts to the published contract,
    not the other way round -- so any drift here is a bug, not a patch."""
    manifest = os.path.join("openapi", "CHECKSUMS.txt")
    if not os.path.isfile(manifest):
        errors.append("openapi/CHECKSUMS.txt missing: cannot prove the specs are unmodified")
        return
    expected = {}
    for line in open(manifest):
        digest, _, name = line.strip().partition("  ")
        if name:
            expected[name] = digest
    for fn in sorted(glob.glob("openapi/*.json")):
        name = os.path.basename(fn)
        actual = hashlib.sha256(open(fn, "rb").read()).hexdigest()
        if name not in expected:
            errors.append(f"openapi/{name}: not listed in CHECKSUMS.txt")
        elif actual != expected[name]:
            errors.append(f"openapi/{name}: MODIFIED (sha256 differs from CHECKSUMS.txt)")
    for name in expected:
        if not os.path.isfile(os.path.join("openapi", name)):
            errors.append(f"openapi/{name}: listed in CHECKSUMS.txt but missing")


def verify_sample_versions(errors, specs):
    """Sample apiVersions must match what oasgen actually generates. Learned on a
    live cluster: the RESOURCE CRD's version is derived from the OAS info.version
    (crdgen.NormalizeVersionName: 1.0.0 -> v1-0-0), while the companion
    <Kind>Configuration CRD is always v1alpha1. Samples that hardcoded v1alpha1 for
    the resource were rejected with "no matches for kind ... in version"."""
    group = "arubacloud.ogen.krateo.io"
    for f in sorted(glob.glob("samples/*/*.yaml")):
        prov = f.split(os.sep)[1]
        if prov not in specs:
            continue
        # safe_load_all, not safe_load: a sample may carry a companion document -- a
        # resource whose credential is sourced by the secretRef resolver ships the
        # Secret alongside the CR, since the field has no spec form to fill in.
        for doc in yaml.safe_load_all(open(f)):
            if not isinstance(doc, dict) or "apiVersion" not in doc:
                continue
            if not doc["apiVersion"].startswith(group + "/"):
                continue          # core/v1 companions (Secret) are not group-versioned
            v = (specs[prov].get("info") or {}).get("version") or ""
            want_res = f"{group}/v{v.replace('.', '-')}" if v else f"{group}/v1alpha1"
            want = f"{group}/v1alpha1" if doc.get("kind", "").endswith("Configuration") else want_res
            if doc["apiVersion"] != want:
                errors.append(f"{f}: apiVersion {doc['apiVersion']} but the cluster serves {want}")


def verify_composition_apiversion(errors):
    """No file may hardcode a `composition.krateo.io/<version>` apiVersion.

    Sibling rule to verify_sample_versions, and never checked until now.
    core-provider derives the Composition CRD's version from the chart version with
    `"v" + strings.ReplaceAll(chartVersion, ".", "-")` -- including the PATCH. So
    chart 0.3.8 is served at `v0-3-8`, and a literal is wrong the moment the chart
    gets a patch bump. This repo makes it unconditionally wrong: the chart carries
    `version: CHART_VERSION`, substituted at release, so at no commit does a correct
    literal exist to write.

    Writing one costs more than a stale doc. `no matches for kind` is what the API
    server says both when the apiVersion is wrong and when the CRD was never
    created, so the reader debugs the wrong layer. The addressable form is to read
    what core-provider actually created:

        kubectl wait --for=condition=Ready compositiondefinition/<name> -n <ns> --timeout=5m
        kubectl get compositiondefinition <name> -n <ns> -o jsonpath='{.status.apiVersion}'
        kubectl get compositiondefinition <name> -n <ns> -o jsonpath='{.status.kind}'
        kubectl get compositiondefinition <name> -n <ns> -o jsonpath='{.status.resource}'

    All three are served on the object; confirmed against core-provider's committed
    CRD schema. The plural especially must be READ -- core-provider resolves it
    through plumbing/kubeutil/plurals, not a string rule, and they measured
    `strings.ToLower(kind)+"s"` dropping 32 of 83 rows in a fleet-wide join.

    Reported by the openstack-nova-operator-kog session, which found it shipping in
    its own examples; `examples/network-environment/README.md` had it here.
    """
    pat = re.compile(r"composition\.krateo\.io/v[0-9A-Za-z]")
    # A screen that reports "all clear" without proving it can detect a known-bad
    # case is a function that returns false. Assert on both a real miss and a real
    # hit before trusting the sweep.
    assert pat.search("apiVersion: composition.krateo.io/v1alpha1")
    assert pat.search("composition.krateo.io/v0-3-8")
    assert not pat.search("apiVersion: core.krateo.io/v1alpha1")
    assert not pat.search("kubectl get compositiondefinition x -o json")
    for f in sorted(glob.glob("**/*.md", recursive=True) +
                    glob.glob("**/*.yaml", recursive=True)):
        if f.startswith(".git" + os.sep) or os.sep + "charts" + os.sep in f:
            continue
        for n, line in enumerate(open(f, encoding="utf-8", errors="replace"), 1):
            if pat.search(line):
                errors.append(
                    f"{f}:{n}: hardcoded Composition apiVersion -- core-provider "
                    f"derives it from the FULL chart version, and this chart's "
                    f"version is a release-time placeholder. Read it instead: "
                    f"kubectl wait --for=condition=Ready "
                    f"compositiondefinition/<name> -n <ns> --timeout=5m, then read "
                    f"{{.status.apiVersion}}, {{.status.kind}} and {{.status.resource}} "
                    f"-- all three are served; the plural is NOT derivable from the kind")


# Docs that are DATED EVIDENCE or a changelog: they record what was true at a past
# version on purpose, and rewriting them would destroy the record. Everything else
# is an instruction a reader will follow today.
HISTORICAL_DOCS = ("docs/live-cluster-test.md", "docs/log.md",
                   "docs/oasgen-provider-evolution.md", "docs/release.md")


def verify_pin_sources_agree(errors):
    """The pin is written in THREE places. Nothing checked that they agree.

    verify_documented_pin() treats OASGEN_VERSION in .github/workflows/validate.yaml as
    the source of truth and checks every markdown file against it. Its docstring says
    "The pin lives in one place -- OASGEN_VERSION ... which scripts/pin_verify.sh
    defaults to". That was NOT true: pin_verify.sh carries its own literal default, kept
    in step by hand, and the workflow carries a prose header naming the pin as well.
    Neither is markdown, so neither was ever checked.

    Both had already drifted. On 2026-11-18 the workflow's own header said
    `# THE PIN, 0.52.0:` while OASGEN_VERSION was 0.67.0 -- prose stale by fifteen
    releases, inside the very file the docs are validated against. This is the same
    defect class as the skip list that lived in a comment: a statement nothing evaluates.

    This makes that docstring's claim true by enforcing it.
    """
    wf_path = os.path.join(".github", "workflows", "validate.yaml")
    wf = open(wf_path, encoding="utf-8").read()

    env_re = re.compile(r'^\s*OASGEN_VERSION:\s*"([0-9]+\.[0-9]+\.[0-9]+)"', re.M)
    doc_re = re.compile(r'^\s*#\s*CURRENT PIN:\s*([0-9]+\.[0-9]+\.[0-9]+)', re.M)
    sh_re = re.compile(r'^PIN="\$\{OASGEN_VERSION:-([0-9]+\.[0-9]+\.[0-9]+)\}"', re.M)

    # A screen that cannot detect a known-bad case is a function that returns false.
    assert env_re.search('  OASGEN_VERSION: "0.67.0"\n').group(1) == "0.67.0"
    assert env_re.search('  OASGEN_VERSION: 0.67.0\n') is None          # unquoted is not the form
    assert doc_re.search("  # CURRENT PIN: 0.67.0   <- note\n").group(1) == "0.67.0"
    assert doc_re.search("  # THE PIN, 0.52.0:\n") is None               # the stale form must NOT match
    assert sh_re.search('PIN="${OASGEN_VERSION:-0.67.0}"\n').group(1) == "0.67.0"
    assert sh_re.search('PIN="0.67.0"\n') is None                        # a bare literal is not the form

    m = env_re.search(wf)
    if not m:
        errors.append(f"{wf_path}: no OASGEN_VERSION found, so the pin cannot be checked")
        return
    pin = m.group(1)

    d = doc_re.search(wf)
    if not d:
        errors.append(f"{wf_path}: no `# CURRENT PIN: <version>` line. The workflow's prose "
                      f"must name the pin in a form something can evaluate -- a header that "
                      f"only a human reads is how `THE PIN, 0.52.0` survived to 0.67.0")
    elif d.group(1) != pin:
        errors.append(f"{wf_path}: `# CURRENT PIN: {d.group(1)}` but OASGEN_VERSION is {pin}")

    sh_path = os.path.join("scripts", "pin_verify.sh")
    sh = open(sh_path, encoding="utf-8").read()
    h = sh_re.search(sh)
    if not h:
        errors.append(f"{sh_path}: no `PIN=\"${{OASGEN_VERSION:-<version>}}\"` line to check "
                      f"against the workflow pin")
    elif h.group(1) != pin:
        errors.append(f"{sh_path}: PIN defaults to {h.group(1)} but the workflow pins {pin}. "
                      f"CI would verify one version and pin_verify another, and the run that "
                      f"says 'the pin is good' would not be about the pin CI uses")


def verify_pin_restatements(errors):
    """Every restated version pin must match its authority (scripts/check_pins.py).

    verify_pin_sources_agree/verify_documented_pin above cover the OASGEN pin in the workflow,
    pin_verify.sh and the `--version` install lines. This runs the rest -- prose assertions,
    the kind node image, shell defaults, workflow `uses:`/python refs, chart
    placeholders -- and treats a VOID (the instrument could not see its target) as an ERROR,
    never as clean. Hooked here because validate.py is already a CI step; the standalone
    script has its own --self-test.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "check_pins", os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_pins.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
        findings, _n, _a = mod.run(".")
    except mod.Void as e:
        errors.append(f"scripts/check_pins.py VOID (not clean): {e}")
        return
    errors.extend(f"STALE PIN {f}" for f in findings)


def verify_documented_pin(errors):
    """Every documented install must name the version CI actually pins.

    The pin lives in one place -- OASGEN_VERSION in .github/workflows/validate.yaml,
    which scripts/pin_verify.sh defaults to -- but the docs spell it out in prose, so
    nothing stopped them drifting. They had: 0.9.20 in the README quickstart, 0.21.1
    in the README's own requirements table nine lines later, 0.21.1 in
    getting-started, and a pre-monorepo chart at 0.9.19 in usage -- against a pin of
    0.36.0, which is a parse floor. Following any of them lands you below it, where
    no RestDefinition reaches Ready and nothing in the failure names the parser.

    Also screens the install SOURCE. Three resolve and only one is right:
    `krateo-platformops` (live), `krateoplatformops` (abandoned, disjoint tags), and
    charts.krateo.io (serves appVersion 0.10.0 -- below apiKey support AND below the
    0.26.1 credential-header redaction). Reported by the openstack-nova-operator-kog
    session, which had all five of its install docs pointing at the last one;
    oasgen#278.
    """
    wf = open(os.path.join(".github", "workflows", "validate.yaml")).read()
    m = re.search(r'^\s*OASGEN_VERSION:\s*"([^"]+)"', wf, flags=re.M)
    if not m:
        errors.append(".github/workflows/validate.yaml: no OASGEN_VERSION to check "
                      "the docs against")
        return
    pin = m.group(1)

    chart = re.compile(r"charts/oasgen-provider(-crds)?\b")
    version = re.compile(r'--version\s+"?\$?\{?([0-9]+\.[0-9]+\.[0-9]+)')
    # A screen that cannot detect a known-bad case is a function that returns false.
    assert version.search("  --version 0.9.20 --namespace krateo-system").group(1) == "0.9.20"
    assert version.search('--version "0.36.0" -n x').group(1) == "0.36.0"
    assert version.search('--version "${OASGEN_VERSION}"') is None   # indirection is fine
    assert chart.search("oci://ghcr.io/krateo-platformops/charts/oasgen-provider-crds")
    assert not chart.search("oci://ghcr.io/krateo-blueprints/charts/aruba-network-environment")

    bad_source = re.compile(r"ghcr\.io/krateoplatformops/|"
                            r"https?://charts\.krateo\.io|"
                            r"helm\s+repo\s+add\s+\S*krateo")
    assert bad_source.search("helm install x oci://ghcr.io/krateoplatformops/charts/y")
    assert bad_source.search("helm repo add krateo https://charts.krateo.io")
    assert not bad_source.search("`charts.krateo.io` serves a build below the floor")

    for f in sorted(glob.glob("**/*.md", recursive=True)):
        if f.startswith(".git" + os.sep) or f.replace(os.sep, "/") in HISTORICAL_DOCS:
            continue
        lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
        for n, line in enumerate(lines):
            if bad_source.search(line):
                errors.append(f"{f}:{n+1}: install source is not "
                              f"ghcr.io/krateo-platformops -- that registry serves a "
                              f"version below the {pin} floor (oasgen#278)")
            if not chart.search(line):
                continue
            # The --version may sit on the install line or its continuation. The
            # 3-line window is not a guess: every occurrence in this repo was checked
            # against it. But if a reformat ever moves one further away, a screen that
            # just `continue`s here reports ALL CLEAR on an unchecked install -- the
            # same way an INCOMPLETE pattern fails like a dead one. So an install
            # command whose version cannot be located is itself an error.
            found = False
            for cand in lines[n:n + 3]:
                v = version.search(cand)
                if v:
                    found = True
                    if v.group(1) != pin:
                        errors.append(f"{f}:{n+1}: documents oasgen-provider chart "
                                      f"{v.group(1)} but CI pins {pin} "
                                      f"(OASGEN_VERSION in validate.yaml)")
                    break
            if not found and re.search(r"\bhelm\s+(install|upgrade)\b", line):
                errors.append(f"{f}:{n+1}: installs the oasgen-provider chart but no "
                              f"--version within 3 lines -- this screen could not "
                              f"verify it against the {pin} pin, so treat it as "
                              f"unchecked rather than clean")


# Kinds and plurals a stock Kubernetes API server already serves. Hand-written on
# purpose: this check must run on a PR with no cluster, which is the only place the
# collision is still cheap. It is not exhaustive and does not need to be -- it holds
# every name a cloud-resource kind might plausibly land on. The AUTHORITATIVE screen
# is `kubectl api-resources` minus CRD-backed groups on a FRESH cluster, which is
# what the smoke job has; this one just moves the common cases earlier.
BUILTIN_KINDS = {
    "Binding", "ComponentStatus", "ConfigMap", "Endpoints", "Event", "LimitRange",
    "Namespace", "Node", "PersistentVolume", "PersistentVolumeClaim", "Pod",
    "PodTemplate", "ReplicationController", "ResourceQuota", "Secret", "Service",
    "ServiceAccount", "ControllerRevision", "DaemonSet", "Deployment", "ReplicaSet",
    "StatefulSet", "CronJob", "Job", "Ingress", "IngressClass", "NetworkPolicy",
    "ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding", "Lease",
    "CustomResourceDefinition", "APIService", "StorageClass", "VolumeAttachment",
    "CSIDriver", "CSINode", "PriorityClass", "RuntimeClass", "PodDisruptionBudget",
    "HorizontalPodAutoscaler", "MutatingWebhookConfiguration",
    "ValidatingWebhookConfiguration", "CertificateSigningRequest",
}
BUILTIN_LOWER = {k.lower() for k in BUILTIN_KINDS} | {
    "bindings", "componentstatuses", "configmaps", "endpoints", "events",
    "limitranges", "namespaces", "nodes", "persistentvolumes",
    "persistentvolumeclaims", "pods", "podtemplates", "replicationcontrollers",
    "resourcequotas", "secrets", "services", "serviceaccounts",
    "controllerrevisions", "daemonsets", "deployments", "replicasets",
    "statefulsets", "cronjobs", "jobs", "ingresses", "ingressclasses",
    "networkpolicies", "clusterroles", "clusterrolebindings", "roles",
    "rolebindings", "leases", "customresourcedefinitions", "apiservices",
    "storageclasses", "volumeattachments", "csidrivers", "csinodes",
    "priorityclasses", "runtimeclasses", "poddisruptionbudgets",
    "horizontalpodautoscalers", "certificatesigningrequests",
}


def _collides(kind):
    """The names this kind would occupy, intersected with the built-ins.

    The plural is DERIVED here, which is the weak point: oasgen derives the real one
    and irregular stems do not survive a naive +s (`Kaas` -> `kaas`, not `kaass`).
    So this screens the forms a collision could take and accepts a false positive
    over a miss -- a false positive is one comment to resolve, a miss is a chart that
    installs on an upgraded cluster and refuses on a fresh one.
    """
    low = kind.lower()
    return ({kind} & BUILTIN_KINDS) | ({low, low + "s", low + "es"} & BUILTIN_LOWER)


TIER_NAMES = ("GA", "beta", "experimental", "blocked")


def _tier_counts(path):
    """Tier -> count from a markdown maturity table, whatever the column order.

    coverage.md orders them Tier|Bar|Count; README and index use Tier|Count|Claim.
    Taking the first cell that is a bare integer works for all three, and skips the
    prose and the `[#75](...)` link cells without needing to know the layout.
    """
    counts = {}
    for line in open(path, encoding="utf-8"):
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells:
            continue
        name = cells[0].strip("* ").strip()
        if name not in TIER_NAMES:
            continue
        ints = [c for c in cells[1:] if re.fullmatch(r"\d+", c)]
        if ints:
            counts[name] = int(ints[0])
    return counts



def verify_parity_page_names_every_kind(errors):
    """The Terraform parity page must name every kind on disk, and count them right.

    This page compares us against the official Aruba Terraform provider, so its
    numbers are the ones a reader quotes back. It rotted exactly the way the entry
    docs did, and silently: it claimed "Managed resources | 25 | 34" while 36 were on
    disk, and said "+9 additional resources" when the true figure was 11. It also
    still named `Job`, a kind renamed to `ScheduledJob`, so a count of rows in its
    tables came to the right total out of a stale name and two omissions.

    Counting rows is therefore not enough -- the failure produced a plausible total.
    This asserts the stronger property: every kind present on disk is NAMED on the
    page, and the headline count equals the number of RestDefinitions. A kind added
    without a line here fails the build rather than quietly widening a published gap.
    """
    path = os.path.join("docs", "terraform-parity.md")
    if not os.path.exists(path):
        errors.append(f"{path}: missing -- the parity gate has nothing to check")
        return
    page = open(path, encoding="utf-8").read()
    kinds = {}
    for f in sorted(glob.glob(os.path.join("restdefinitions", "*", "*.yaml"))):
        doc = yaml.safe_load(open(f, encoding="utf-8").read())
        try:
            kinds[doc["spec"]["resource"]["kind"]] = f
        except (KeyError, TypeError):
            continue
    unnamed = sorted(k for k in kinds if f"`{k}`" not in page)
    if unnamed:
        errors.append(
            f"{path}: these kinds exist on disk but are not named on the parity page: "
            + ", ".join(unnamed)
            + " -- add a row, or the page understates the surface it compares")
    m = re.search(r"\|\s*Managed resources\s*\|\s*\d+\s*\|\s*\*\*(\d+)\*\*\s*\|", page)
    if not m:
        errors.append(f"{path}: the 'Managed resources' headline row is gone -- "
                      "the gate cannot check a count that is not stated")
    elif int(m.group(1)) != len(kinds):
        errors.append(f"{path}: headline says {m.group(1)} managed resources, "
                      f"{len(kinds)} RestDefinitions are on disk")


def verify_maturity_counts_match(errors):
    """The entry docs must carry coverage.md's derived tier counts, not their own.

    docs/coverage.md is generated, so its tier table tracks the data. README.md and
    docs/index.md restated the same table in hand-maintained prose, and both stopped
    tracking -- in different directions, so the repo asserted three different
    maturities at once:

        README.md            GA 1   beta 1  experimental 31  blocked 1   (total 34)
        docs/index.md        GA 15  beta 7  experimental 7   blocked 5   (total 34)
        docs/coverage.md     GA 28  beta 1  experimental 4   blocked 3   (total 36)

    Only the third was right. The README understated the work by 27 GA resources on
    the first table a visitor meets, and the repo is public. Both also claimed "34
    resources across 10 providers" while 36 across 11 were on disk -- the `profile`
    provider was missing from the narrative entirely.

    Prose that restates generated data has to be checked against it or it rots, and
    nothing here regenerates these two files. So: the counts must agree, the tiers
    must sum to the RestDefinitions actually present, and the resource/provider
    phrases must match the directory tree.
    """
    truth = _tier_counts(os.path.join("docs", "coverage.md"))
    missing = [x for x in TIER_NAMES if x not in truth]
    if missing:
        errors.append(
            "docs/coverage.md: no tier table row found for " + ", ".join(missing)
            + " -- the generated table is the ground truth for this check, so it "
              "cannot be verified until that table parses")
        return

    resources = len(glob.glob(os.path.join("restdefinitions", "*", "*.yaml")))
    providers = len([d for d in glob.glob(os.path.join("restdefinitions", "*"))
                     if os.path.isdir(d)])

    total = sum(truth.values())
    if total != resources:
        errors.append(
            f"docs/coverage.md tiers sum to {total} but {resources} RestDefinitions "
            f"are on disk -- every resource must be in exactly one tier")

    for doc in ("README.md", os.path.join("docs", "index.md")):
        got = _tier_counts(doc)
        if not got:
            errors.append(f"{doc}: no maturity table found; it must restate "
                          f"docs/coverage.md's tier counts or omit the table entirely")
            continue
        for tier in TIER_NAMES:
            if tier not in got:
                errors.append(f"{doc}: maturity table has no `{tier}` row "
                              f"(docs/coverage.md says {truth[tier]})")
            elif got[tier] != truth[tier]:
                errors.append(f"{doc}: maturity table says {tier}={got[tier]}, "
                              f"docs/coverage.md says {truth[tier]}")

        text = open(doc, encoding="utf-8").read()
        for m in re.finditer(r"(\d+)\s+resources?\s+across\s+(\d+)\s+providers", text):
            if (int(m.group(1)), int(m.group(2))) != (resources, providers):
                errors.append(f"{doc}: claims \"{m.group(0)}\" but the tree has "
                              f"{resources} resources across {providers} providers")
        for m in re.finditer(r"(\d+)\s+providers?,\s+(\d+)\s+resources", text):
            if (int(m.group(1)), int(m.group(2))) != (providers, resources):
                errors.append(f"{doc}: claims \"{m.group(0)}\" but the tree has "
                              f"{providers} providers, {resources} resources")


def verify_no_builtin_shadowing(errors):
    """No generated CRD may shadow a Kubernetes built-in, on EITHER of its two CRDs.

    oasgen refuses such a kind from 0.32.0 (#200) -- but only on a FRESH cluster. Where
    the CRD already exists it downgrades to a BuiltInNameCollisionExisting warning
    event, so a developer who has been upgrading one cluster for weeks sees nothing and
    the chart fails for the first person who installs it clean. `github-provider-kog`
    lost a chart to exactly this with a `Deployment` kind; this repo renamed Aruba's
    `jobs` to `ScheduledJob` for the same reason (see generate_restdefinitions.py).

    Screens BOTH CRDs per RestDefinition: `<Kind>` and the companion
    `<Kind>Configuration`. Reported by the openstack-nova-operator-kog session.
    """
    # A screen that reports "all clear" without proving it can detect a known-bad
    # case is a function that returns false. These must all be caught.
    for probe in ("Node", "Service", "Secret", "Deployment", "Event", "Job"):
        assert _collides(probe), f"screen cannot detect the built-in {probe}"
    for ok in ("Vpc", "CloudServer", "ScheduledJob", "AiKey", "Kaas"):
        assert not _collides(ok), f"screen false-positives on {ok}"

    for f in sorted(glob.glob("restdefinitions/**/*.yaml", recursive=True)):
        kind = ((yaml.safe_load(open(f)) or {}).get("spec", {})
                .get("resource", {}).get("kind"))
        if not kind:
            continue
        for k in (kind, kind + "Configuration"):
            hit = _collides(k)
            if hit:
                errors.append(
                    f"{f}: kind '{k}' shadows a Kubernetes built-in ({', '.join(sorted(hit))}). "
                    f"oasgen refuses it on a fresh cluster (#200) and only warns where the "
                    f"CRD already exists, so this is invisible until a clean install. Rename "
                    f"the kind in scripts/generate_restdefinitions.py's plural->kind map.")


def verify_no_env_assignment_after_command(errors):
    """A shell env assignment must come BEFORE the command, not after it.

    `python3 -c "..." VAR=x` does not set VAR in the environment -- it passes `VAR=x`
    as a positional ARGUMENT. `os.environ["VAR"]` then raises KeyError, the script
    prints nothing, and a caller that reads its stdout sees an empty result.

    That is the shape that matters: it does not look like a crash to the caller, it
    looks like an answer. I made this mistake three times in one session. Twice the
    empty output was consumed as a measurement -- once reported as "0 CRDs present"
    from a cluster that had eight, and once as "0 vpcs at Aruba" from an account that
    had one. Both were caught by a separate assertion rather than by the failure
    itself, and the third time it was caught only because the guard I had just added
    for an unrelated confound happened to refuse.

    The fix in every case is `export VAR=x` first, or a prefix before the command.
    This gate exists because the error is syntactic, cheap to detect, and silent.

    Deliberately narrow: it flags an assignment following an interpreter invocation on
    the same logical command. It does not try to parse shell.
    """
    # python3 ... -c "..." (possibly multi-line) then whitespace then VAR=
    # The assignment must be on the SAME line as the closing quote (or joined to it by
    # a backslash continuation). Allowing a bare newline flagged the CORRECT form: a
    # prefix assignment opening the NEXT command looks identical to a trailing one if
    # the newline is permitted. Caught by testing the negative case, not the positive.
    pat = re.compile(
        r"""(?:python3?|sh|bash)\b[^\n]*?-c[ \t]*(["'])"""  # interpreter + -c + quote
        r"""(?:(?!\1).|\n)*?"""                             # the script body, lazily
        r"""\1[ \t]*(?:\\\n[ \t]*)?"""                      # quote, same line or \-join
        r"""([A-Za-z_][A-Za-z0-9_]*)=""",                    # then VAR=
        re.M)
    # A screen that cannot detect a known-bad case is a function that returns false --
    # and one that fires on the correct case is worse, because it trains people to
    # ignore it. Both directions, both asserted.
    bad = 'python3 -I -c "\nimport os\nprint(1)\n" A=1'
    assert pat.search(bad), "the detector misses its own known-bad example"
    bad_cont = 'python3 -I -c "\nimport os\n" \\\n  A=1'
    assert pat.search(bad_cont), "the detector misses the backslash-continued form"
    good_prefix = 'A=1 python3 -I -c "\nimport os\nprint(1)\n"'
    assert not pat.search(good_prefix), "the detector flags a prefix assignment"
    good_next = 'python3 -I -c "\nimport os\n"\nB=2 python3 -I -c "\nimport os\n"'
    assert not pat.search(good_next), "the detector flags the NEXT command's prefix"

    checked = 0
    for f in sorted(glob.glob("scripts/**/*.sh", recursive=True)
                    + glob.glob("tests/**/*.sh", recursive=True)):
        with open(f) as fh:
            body = fh.read()
        checked += 1
        for m in pat.finditer(body):
            line = body[:m.start()].count("\n") + 1
            errors.append(
                f"{f}:{line}: `{m.group(2)}=` comes AFTER the interpreter's -c script, "
                f"so it is an ARGUMENT, not an environment variable. os.environ"
                f"[{m.group(2)!r}] will raise KeyError and the command will print "
                f"nothing -- which reads as an empty answer, not as a failure. "
                f"Use `export {m.group(2)}=...` before the command."
            )
    if not checked:
        errors.append("verify_no_env_assignment_after_command examined ZERO shell "
                      "scripts, so it cannot have found anything.")
    else:
        print(f"Checked {checked} shell script(s) for an env assignment after `-c`.")


def verify_restaction_path_cannot_reach_root(errors):
    """A stage `path` must begin with a LITERAL segment, so no interpolation can
    render it to the bare endpoint root.

    `https://api.arubacloud.com`, `/` and `/docs` all 301 **cross-origin** to
    `https://arubacloud.github.io/api/`. Every real API path returns 401 with no
    redirect, so nothing we call today redirects at all.

    That mattered because snowplow's bearer round-tripper re-added the endpoint
    credential on each redirect hop, defeating net/http's own stripping of
    `Authorization` across hostnames: a stage that reached the bare endpoint URL would
    have delivered a real Aruba JWT to GitHub Pages infrastructure. snowplow#1106,
    fixed wider than asked in #1120 (released 1.12.65, 2026-11-04) -- every endpoint
    dial now refuses a cross-origin redirect whatever its headers, because snowplow
    cannot tell which headers carry a credential.

    So the leak is closed at the egress, which is the right place, and this gate is no
    longer what stands between us and a leaked token. It is still worth having: with
    #1120 a path that reaches the redirecting root now fails with a 502 naming the
    redirect, and a 502 surfacing inside a reconcile loop is a poor way to discover a
    path template that renders empty.

    The rule is deliberately about the EXPRESSION, not the rendered value, because the
    rendered value depends on CR contents this script cannot see. If the expression
    starts with a literal `"/projects/"`, then no value of `.spec.projectId` can
    produce `/` -- an empty one yields `/projects//providers/...`, which fails
    honestly. If it starts with an interpolation, nothing bounds it.

    This repo had 7 such templates when the hazard was found and has 11 now. The
    growth is the argument for a gate rather than a habit.
    """
    # Leading literal inside a ${ ... } expression: ${ "/projects/" + ... }
    leading_literal = re.compile(r'^\s*\$\{\s*"([^"]*)"')
    checked = []

    def check_path(f, expr, where):
        checked.append(where)
        if "${" in expr:
            m = leading_literal.match(expr)
            if not m:
                errors.append(
                    f"{f}: {where} does not begin with a string literal: "
                    f"{expr[:60]!r}. An interpolation first means the rendered path "
                    f"is unbounded and can reach the endpoint root, which 301s "
                    f"cross-origin (snowplow#1106)."
                )
                return
            lit = m.group(1)
        else:
            lit = expr
        # The literal must pin at least one non-empty segment below the root.
        if not lit.startswith("/") or not [x for x in lit.split("/") if x]:
            errors.append(
                f"{f}: {where} begins with {lit!r}, which does not pin a non-empty "
                f"path segment. It can render to the endpoint root."
            )

    def walk(f, node, where):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "path" and isinstance(v, str):
                    check_path(f, v, f"{where}.path")
                else:
                    walk(f, v, f"{where}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(f, v, f"{where}[{i}]")

    for f in sorted(glob.glob("restactions/**/*.yaml", recursive=True)):
        try:
            with open(f) as fh:
                docs = list(yaml.safe_load_all(fh))
        except Exception as e:                                  # noqa: BLE001
            errors.append(f"{f}: unparseable: {e}")
            continue
        for d in docs:
            if isinstance(d, dict):
                walk(f, d, os.path.basename(f))

    # A gate that passes silently cannot be told apart from one that found no paths to
    # look at -- which is what a renamed key or a changed layout would produce.
    if not checked:
        errors.append(
            "verify_restaction_path_cannot_reach_root examined ZERO path templates. "
            "restactions/ holds 11 of them, so this means the walk stopped finding "
            "them, not that they are all safe."
        )
    else:
        print(f"Checked {len(checked)} RESTAction path template(s) for a literal "
              f"leading segment.")


def verify_restaction_filter_envelope(errors):
    """A stage `filter` must read only `.extras` and its own stage's key.

    snowplow evaluates a filter on an ENVELOPE, not on the response body:

        { "extras": <the request's extras>, "<stage name>": <the response body> }

    (plus `slice` when paginated). Any other root key resolves to null, and jq does
    that SILENTLY -- so the filter returns a well-formed result that is simply always
    empty, the stage reports success, and `X-Snowplow-Stage-Outcomes` comes back `[]`
    because that header lists only stages that did NOT succeed. There is no error
    anywhere.

    This cost a real billable CloudServer. All three of this repo's filters read
    `.spec.metadata.name` and `.values` -- the shapes that `path` and
    `dependsOn.iterator` see, since those run against the resolver dict. In a filter
    both are absent, so `$n` was null on every call, nothing matched, both downstream
    iterators yielded `[]`, and no request was ever sent. The server stayed Active
    through 23 delegated delete attempts while every layer reported success.
    snowplow#997; confirmed live with a probe filter of `{ k: keys, ... }` returning
    `k = ["extras","server"]`.

    The repo-wide shape, worth stating because confusing them is how this happened:
        path                -> resolver dict (a copy of extras):  .spec.projectId
        filter              -> the envelope:                      .extras.* / .<stage>.*
        dependsOn.iterator  -> resolver dict:                     .server.self

    WHAT IS DETECTED -- a root read, in any of these spellings, naming a key that is
    not `extras`, `slice` or this stage's own name:
        .spec   .["spec"]   ."spec"   getpath(["spec"])
    and a whole-root ENUMERATION (`to_entries`, `keys`, `keys_unsorted`, `paths`,
    `leaf_paths`, `..`) in a root position, which reads every key including ones the
    envelope does not have.

    WHAT IS NOT, and is REPORTED rather than faked (a NOTE, never a failure -- a gate
    that is permanently red gets ignored):
      * "reads the root as if it were the resolver dict" is a SEMANTIC property: it
        needs to know what `.` is at each point, which only jq's own evaluator does.
        This is a lexical screen. `map/select/any/all/with_entries/map_values` bodies
        are skipped (there `.` is the item). A `.k` after a `|` is still treated as a
        root read, so `.extras | .spec` is a known FALSE POSITIVE, in the safe
        direction. getpath and the enumerators are only counted in a root position
        (expression start, or after `(` `,` `:` `{` `[` `//` `as $v |`), so
        `.server.values | keys` is NOT flagged -- a known FALSE NEGATIVE for an
        enumerator after a rebinding pipe, and likewise any computed key
        (`.[$k]`, `getpath($p)`), which no lexical rule can resolve.
      * payload, headers, path and dependsOn.iterator are NOT checked for root-key
        misuse at all. Their input is the resolver dict (or the iterated ELEMENT in an
        iterated stage), whose key set is the CR's extras -- open-ended -- so there is
        no allow-list to test against. The count of such expressions is printed.
    """
    ident = r"[A-Za-z_][A-Za-z0-9_]*"
    lead = r"(?<![\w.$\]\)\"])"                     # a `.` that starts a lookup, not `a.b` / `$s.b`
    root = re.compile(
        lead + r"\.(" + ident + r")"                       # .spec
        + r"|" + lead + r'\.\s*\[\s*"(' + ident + r')"\s*\]'  # .["spec"]
        + r"|" + lead + r'\."(' + ident + r')"')              # ."spec"
    getpath = re.compile(r'\bgetpath\s*\(\s*\[\s*"(' + ident + r')"')
    enum = re.compile(r"(?<![\w.$\"])(to_entries|keys_unsorted|keys|leaf_paths|paths)\b"
                      r"|(?<![\w.$\]\)\"])(\.\.)(?![\w.])")
    # What may precede a bare expression for it to be applied to the ROOT.
    root_pos = re.compile(r"(^|[(,:{\[]|//|\bas\s+\$\w+\s*\|)\s*$")

    def at_root(text, pos):
        return bool(root_pos.search(text[:pos]))

    # A screen that cannot detect a known-bad case is a function that returns false.
    def roots(expr):
        """Root-level lookups only, with `.`-rebinding contexts removed first.

        Inside map/select/any/all/with_entries, `.` is the ITEM, not the envelope, so
        `select(.metadata.name == $n)` is correct and must not be flagged. Stripping
        those bodies is the honest fix; allow-listing `metadata` would silence this
        case and hide a genuine root `.metadata` later.
        """
        out, i = [], 0
        opener = re.compile(r"\b(map|map_values|select|any|all|with_entries)\s*\(")
        while i < len(expr):
            m = opener.search(expr, i)
            if not m:
                out.append(expr[i:])
                break
            out.append(expr[i:m.start()])
            depth, j = 0, m.end() - 1          # sitting on the '('
            while j < len(expr):               # skip the BALANCED body
                if expr[j] == "(":
                    depth += 1
                elif expr[j] == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            i = j
        text = "".join(out)
        found = set()
        for m in root.finditer(text):
            found.add(next(g for g in m.groups() if g))
        for m in getpath.finditer(text):
            if at_root(text, m.start()):
                found.add(m.group(1))
        for m in enum.finditer(text):
            if at_root(text, m.start()):
                found.add("<whole root via %s>" % (m.group(1) or m.group(2)))
        return sorted(found)

    # A screen that cannot detect a known-bad case is a function that returns false.
    assert roots(".spec.metadata.name as $n | (.values // [])") == ["spec", "values"]
    assert roots(".extras.spec.x | .server.values") == ["extras", "server"]
    assert roots("$s.metadata.id") == []
    # The FIXED filter must come back clean -- .metadata lives inside select().
    assert roots('.extras.spec.metadata.name as $n | { self: ((.server.values // []) '
                 '| map(select(.metadata.name == $n)) | .[0]) }') == ["extras", "server"]
    # ...and a genuine ROOT .metadata must still be caught.
    assert "metadata" in roots(".metadata.name as $n | (.server.values // [])")
    # The other spellings of a root read, which the `.ident` regex alone never saw.
    assert roots('.["spec"].x') == ["spec"]
    assert roots('."spec".x') == ["spec"]
    assert roots('getpath(["spec","x"])') == ["spec"]
    assert roots('{ k: to_entries }') == ["<whole root via to_entries>"]
    assert roots('{ k: keys, v: 1 }') == ["<whole root via keys>"]
    # ...and none of them is flagged when it is applied to something else.
    assert roots('.extras.spec.x.["a"] | .extras') == ["extras"]
    assert roots('.server.values | keys') == ["server"]
    assert roots('.extras.spec | getpath(["x"])') == ["extras"]
    assert roots('.server.values | map(.["id"])') == ["server"]
    examined = unchecked = 0
    for f in sorted(glob.glob("restactions/**/*.yaml", recursive=True)):
        try:
            doc = yaml.safe_load(open(f))
        except Exception:
            continue
        if not isinstance(doc, dict) or doc.get("kind") != "RESTAction":
            continue
        for st in (doc.get("spec") or {}).get("api") or []:
            exprs, _ = _stage_jq_exprs(st)
            unchecked += sum(1 for k, _e in exprs if k != "filter")
            filt, name = st.get("filter"), st.get("name")
            if not filt or not name:
                continue
            examined += 1
            allowed = {"extras", "slice", name}
            bad = sorted(set(roots(filt)) - allowed)
            if bad:
                errors.append(
                    f"{f}: stage '{name}' filter reads root key(s) {bad}, which are "
                    f"NOT in the filter's input. A filter sees "
                    f"{{extras, {name}}} -- use .extras.* for request data and "
                    f".{name}.* for the response body. jq resolves the absent keys to "
                    f"null silently, so the stage SUCCEEDS over an empty result and "
                    f"nothing is ever sent (snowplow#997).")
    if not examined:
        errors.append("verify_restaction_filter_envelope examined ZERO filters; the "
                      "walk stopped finding them, which is not the same as all safe.")
    else:
        print(f"Checked {examined} RESTAction filter(s) for root reads outside the "
              f"envelope.")
        print(f"NOTE (reported, not failed): {unchecked} other RESTAction jq "
              f"expression(s) (path, payload, headers, dependsOn.iterator) are NOT "
              f"checked for root-key misuse: their input is the open-ended resolver "
              f"dict or the iterated element, so there is no allow-list to test "
              f"against. They ARE compile-checked.")


def _jq_templates(text):
    """Split a snowplow string into its `${ ... }` jq templates.

    Returns (exprs, unterminated): the jq source of each template, and the 0-based
    offsets of any `${` that never closes. snowplow treats the text outside the
    templates as literal, so only the inside of a template is jq.

    The closing brace is found by SCANNING jq, not by `str.find("}")` or a greedy
    regex: `${ { a: "x}" } }` has a `}` inside a jq string and two real ones. The
    scanner understands jq string literals (with backslash escapes and `\\( ... )`
    interpolation), `#` comments, and nested ()/[]/{} -- which is everything that can
    hide or fake a brace in an expression this repo writes. An unterminated template
    is REPORTED to the caller, never skipped: the previous whole-string regex simply
    failed to match it, so a half-written `${ ( ` produced zero errors.
    """
    def skip_string(i):                       # i is just past the opening quote
        while i < len(text):
            c = text[i]
            if c == "\\":
                if text[i + 1:i + 2] == "(":
                    i = scan(i + 2, ")")
                    if i < 0:
                        return -1
                    continue
                i += 2
                continue
            if c == '"':
                return i + 1
            i += 1
        return -1

    def scan(i, closer):                      # index just past the matching closer, or -1
        stack = [closer]
        while i < len(text):
            c = text[i]
            if c == '"':
                i = skip_string(i + 1)
                if i < 0:
                    return -1
                continue
            if c == "#":
                nl = text.find("\n", i)
                if nl < 0:
                    return -1
                i = nl
                continue
            if c in "({[":
                stack.append({"(": ")", "{": "}", "[": "]"}[c])
            elif c in ")}]":
                if c == stack[-1]:
                    stack.pop()
                    if not stack:
                        return i + 1
                else:
                    return -1                 # mismatched closer: not a template body
            i += 1
        return -1

    exprs, bad, i = [], [], 0
    while True:
        k = text.find("${", i)
        if k < 0:
            return exprs, bad
        j = scan(k + 2, "}")
        if j < 0:
            bad.append(k)
            return exprs, bad                 # nothing after an unclosed `${` is reliable
        exprs.append(text[k + 2:j - 1].strip())
        i = j


def _stage_jq_exprs(st):
    """Every jq expression a RESTAction stage carries.

    Returns (exprs, unclosed): (kind, source) pairs, and (kind, offset) for each
    template that never closes.

        path, payload, headers[]   -- strings with embedded `${ jq }` templates
        filter, dependsOn.iterator -- a WHOLE jq expression
    """
    exprs, unclosed = [], []
    templated = [("path", st.get("path")), ("payload", st.get("payload"))]
    hdrs = st.get("headers")
    for n, h in enumerate(hdrs if isinstance(hdrs, list) else [hdrs] if hdrs else []):
        templated.append((f"headers[{n}]", h))
    for kind, val in templated:
        if not isinstance(val, str):
            continue
        found, bad = _jq_templates(val)
        exprs += [(kind, e) for e in found]
        unclosed += [(kind, b) for b in bad]
    if st.get("filter"):
        exprs.append(("filter", st["filter"]))
    it = (st.get("dependsOn") or {}).get("iterator")
    if it:
        exprs.append(("dependsOn.iterator", it))
    return exprs, unclosed


def _stage_key_nodes(stage_node):
    """kind -> [scalar YAML nodes] for the jq-bearing keys of one stage, so a finding
    can be given the source line of the value it came from."""
    out = {}
    if not isinstance(stage_node, yaml.MappingNode):
        return out
    for k, v in stage_node.value:
        key = getattr(k, "value", None)
        if key in ("path", "payload", "filter") and isinstance(v, yaml.ScalarNode):
            out[key] = [v]
        elif key == "headers":
            items = v.value if isinstance(v, yaml.SequenceNode) else [v]
            out["headers"] = [i for i in items if isinstance(i, yaml.ScalarNode)]
        elif key == "dependsOn" and isinstance(v, yaml.MappingNode):
            for k2, v2 in v.value:
                if getattr(k2, "value", None) == "iterator" and isinstance(v2, yaml.ScalarNode):
                    out["dependsOn.iterator"] = [v2]
    return out


def _jq_line(node, pos):
    """1-based source line of offset `pos` inside scalar `node` (`pos` < 0: unknown).
    Exact for literal (`|`) and single-line scalars. For a folded (`>`) scalar the line
    is where the content starts, because folding discards the original line breaks."""
    base = node.start_mark.line + 1
    if node.style == "|":
        return base + 1 + (node.value.count("\n", 0, pos) if pos >= 0 else 0)
    if node.style == ">":
        return base + 1
    return base


def restaction_jq_scan(files, jq):
    """Compile-check every jq expression in the given RESTAction files.

    Returns (records, void_reason). A record is a dict: file, line, stage, kind, expr,
    ok, detail. `void_reason` is a string when the instrument could not run -- jq
    missing, or ZERO expressions found -- and the caller MUST treat that as an error:
    a scan that found nothing or could not compile has not shown the files are clean.
    """
    if not jq:
        return [], "jq not found (brew install jq / apt-get install jq): nothing was compiled"
    records = []
    for f in files:
        try:
            text = open(f).read()
            nodes = list(yaml.compose_all(text))
            docs = list(yaml.safe_load_all(text))
        except Exception:
            continue          # YAML errors are reported by the YAML-validity check
        for node, doc in zip(nodes, docs):
            if not isinstance(doc, dict) or doc.get("kind") != "RESTAction":
                continue
            spec_node = api_node = None
            for k, v in node.value:
                if k.value == "spec":
                    spec_node = v
            for k, v in (spec_node.value if spec_node is not None else []):
                if k.value == "api":
                    api_node = v
            stage_nodes = api_node.value if api_node is not None else []
            for st, sn in zip((doc.get("spec") or {}).get("api") or [], stage_nodes):
                name = st.get("name", "?")
                keyed = _stage_key_nodes(sn)
                exprs, unclosed = _stage_jq_exprs(st)
                for kind, off in unclosed:
                    nd = (keyed.get(kind.split("[")[0]) or [sn])[0]
                    records.append({"file": f, "line": _jq_line(nd, off) if nd is not sn
                                    else sn.start_mark.line + 1, "stage": name,
                                    "kind": kind, "expr": "", "ok": False,
                                    "detail": f"a `${{` at offset {off} is never closed"})
                cursor = {}
                for kind, expr in exprs:
                    base = kind.split("[")[0]
                    cands = keyed.get(base) or [sn]
                    idx = int(kind[8:-1]) if base == "headers" and kind != "headers" else 0
                    nd = cands[idx] if idx < len(cands) else cands[0]
                    r = subprocess.run([jq, "-n", expr], capture_output=True, text=True,
                                       stdin=subprocess.DEVNULL)
                    if r.returncode == 127:      # "command not found" / a refusing stub
                        return records, f"jq could not be executed (exit 127) on {f}"
                    bad = r.returncode == 3 or "syntax error" in (r.stderr or "")
                    # templates inside one string come in order: search past the last
                    src = nd.value if isinstance(nd.value, str) else ""
                    pos = src.find(expr, cursor.get(id(nd), 0))
                    if pos >= 0:
                        cursor[id(nd)] = pos + len(expr)
                    records.append({"file": f, "line": _jq_line(nd, pos), "stage": name,
                                    "kind": kind, "expr": expr, "ok": not bad,
                                    "detail": (r.stderr or "").strip() if bad else ""})
    if not any(r["expr"] for r in records):
        return records, "zero jq expressions were found in the scanned files"
    return records, None


def verify_restaction_jq_compiles(errors):
    """Every jq expression in every RESTAction must COMPILE, and every `${` must close.

    Stronger than any pattern match, and it exists because a pattern match is what I
    reached for first. `$.spec.projectId` appeared in six path templates: `$` in jq
    must be followed by a variable NAME, so the whole expression is a syntax error.
    snowplow rejected it and logged `skipping api call: path jq expression errored` at
    DEBUG -- invisible at its default LOG_LEVEL=warn -- so every delegated write stage
    was silently disabled, delete and update alike. Nothing was ever sent.

    WHERE jq lives (the key names, not the root-read spellings that
    verify_restaction_filter_envelope handles): `path`, `payload`, each `headers[]`
    entry (strings with embedded `${ jq }` templates, every template checked, not only
    a whole-string one), plus `filter` and `dependsOn.iterator` (a WHOLE jq
    expression). An unterminated `${` is a hard error.

    METHOD: a REAL jq parse -- `jq -n <expr>` -- not a regex. The one non-jq step is
    finding where a template ends (`_jq_templates`), because jq cannot be asked where
    an embedded template stops.

    VOID, not pass: if jq is missing, or the scan finds ZERO expressions, that is an
    ERROR everywhere (not only under CI). A gate that prints a warning and skips is how
    a blind spot survives. Errors name file, line, stage, the expression and jq's own
    message, verbatim. The line is exact for literal (`|`) and single-line scalars and
    is the start of the scalar content for folded (`>`) ones.

    jq separates the failures by exit code:
        exit 3  syntax error / undefined function -- can NEVER work, for any input
        otherwise  -- fine, or a runtime type error that depends on the input, which is
                      NOT checked here since these run against live API responses

    LIMIT: this proves the expression PARSES, not that it reads the right keys; see
    verify_restaction_filter_envelope for that, and its stated limits.
    """
    files = sorted(glob.glob("restactions/**/*.yaml", recursive=True))
    records, void = restaction_jq_scan(files, shutil.which("jq"))
    if void:
        errors.append(f"verify_restaction_jq_compiles VOID (not clean): {void}")
        return
    failed = 0
    for r in records:
        if r["ok"]:
            continue
        failed += 1
        if not r["expr"]:
            errors.append(f"{r['file']}:{r['line']}: stage '{r['stage']}' {r['kind']}: "
                          f"{r['detail']} -- an unterminated jq template can never work.")
        else:
            errors.append(f"{r['file']}:{r['line']}: stage '{r['stage']}' {r['kind']} is not "
                          f"valid jq (can never work, for any input). expression: "
                          f"{r['expr']!r}; jq said: {r['detail']}")
    found = sum(1 for r in records if r["expr"])
    print(f"RESTAction jq: {found} expression(s) found, {found - failed} compiled clean, "
          f"{failed} failed.")


def verify_restaction_jq_controls(errors):
    """Positive, negative and VOID controls for restaction_jq_scan, on temp copies.

    One plant per jq location (path, payload, headers[], filter, dependsOn.iterator, and
    an unterminated template), each of which must fail naming the file, the exact line
    and jq's verbatim message; a valid-but-unusual expression in every location that
    must NOT be flagged; and the VOID paths (no jq, zero expressions). Runs on every
    validate run, in a temp dir -- nothing under restactions/ or openapi/ is touched.
    """
    import tempfile
    jq = shutil.which("jq")
    if not jq:
        return                    # verify_restaction_jq_compiles already reports the VOID
    unusual = {
        "path": '${ "/p/" + (.a // "x" | ascii_downcase) + "/\\(.b // 1)" + ($__loc__ | .file) }',
        "payload": '|\n        ${ { a: (.x // [] | map(. + 1) | length), s: "n=\\(.n // 0)" } }',
        "header": '"Content-Type: ${ \\"application/json\\" }"',
        "filter": ">-\n        .extras.spec.name as $n\n"
                  "        | { self: ((.s.values // []) | map(select(.n == $n)) | .[0]) }",
        "iterator": "'(.s.self // {}) as $s | if $s.id != null then [$s.id] else [] end'",
    }

    def doc(path, payload, header, flt, it):
        return ("kind: RESTAction\nspec:\n  api:\n    - name: s\n"
                f"      path: {path}\n      headers:\n        - {header}\n"
                f"      dependsOn:\n        name: x\n        iterator: {it}\n"
                f"      payload: {payload}\n      filter: {flt}\n")
    ok_doc = doc(unusual["path"], unusual["payload"], unusual["header"],
                 unusual["filter"], unusual["iterator"])
    # location -> (broken document, text of the line the failure must be reported at)
    bad = {
        "path": (ok_doc.replace(unusual["path"], "${ $.spec.id }"), "${ $.spec.id }"),
        "header": (ok_doc.replace(unusual["header"], '"X: ${ .a | }"'), "X: ${ .a | }"),
        "iterator": (ok_doc.replace(unusual["iterator"], "'(.a'"), "'(.a'"),
        "payload": (ok_doc.replace("${ { a:", "${ { a: ,"), "${ { a: ,"),
        "filter": (ok_doc.replace(".extras.spec.name as $n", ".extras.spec.name as"),
                   ".extras.spec.name as"),
        "unterminated": (ok_doc.replace(unusual["path"], "${ ( "), "${ ( "),
    }
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "ok.yaml")
        open(p, "w").write(ok_doc)
        recs, void = restaction_jq_scan([p], jq)
        flagged = [r for r in recs if not r["ok"]]
        if void or flagged or sum(1 for r in recs if r["expr"]) != 5:
            errors.append(f"jq controls: the valid-but-unusual RESTAction was flagged or "
                          f"miscounted (void={void}, flagged={flagged})")
        for loc, (text, marker) in bad.items():
            bp = os.path.join(d, f"plant-{loc}.yaml")
            open(bp, "w").write(text)
            want = next(i for i, ln in enumerate(text.splitlines(), 1) if marker in ln)
            recs, void = restaction_jq_scan([bp], jq)
            hits = [r for r in recs if not r["ok"]]
            if void or len(hits) != 1:
                errors.append(f"jq controls: plant '{loc}' produced {len(hits)} failure(s) "
                              f"(void={void}); expected exactly 1")
                continue
            h = hits[0]
            if not (h["file"] == bp and h["line"] == want
                    and (loc == "unterminated" or "syntax error" in h["detail"])):
                errors.append(f"jq controls: plant '{loc}' not reported with file/line "
                              f"{want}/parse error: {h}")
        for label, files, j in (("no jq", [p], ""), ("zero expressions", [], jq)):
            _r, v = restaction_jq_scan(files, j)
            if not v:
                errors.append(f"jq controls: '{label}' did not VOID")


def _returns_in_finally(src, filename):
    """Line numbers of `return` statements lexically inside a `finally` block.

    Reads the TREE rather than relying on an interpreter warning, because the warning
    is version-dependent and the defect is not: `'return' in a 'finally' block` only
    arrived in Python 3.14, and CI runs 3.12. The first version of this gate asserted
    the warning was detectable and CI failed with

        AssertionError: the gate does NOT detect `return` in a `finally`

    which is the self-test doing its job -- refusing to ship a gate that would have
    protected nothing on the only interpreter that matters here. An AST walk works on
    every version.

    Does NOT descend into functions or classes defined inside the finally: a `return`
    there belongs to that inner scope and is perfectly legal, which a naive
    `ast.walk` would flag.
    """
    hits = []
    tree = ast.parse(src, filename)
    try_types = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
    for node in ast.walk(tree):
        if not isinstance(node, try_types):
            continue
        stack = list(node.finalbody)
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                              ast.Lambda)):
                continue
            if isinstance(n, ast.Return):
                hits.append(n.lineno)
            stack.extend(ast.iter_child_nodes(n))
    return sorted(hits)


def _chain_defects(doc, fname="<chain>"):
    """Static defects in one GA chain document, as a list of strings.

    Chains were not statically checked AT ALL, and every defect in one costs a
    BILLABLE RUN to discover -- the run provisions real resources, then fails or
    silently skips its drift verdict partway through. Each check here turns a paid,
    mid-run discovery into a free PR-time error.

    The `${id:NAME}` check is the one that nearly bit: renaming the backup-assignment
    resources to `-c` had to touch a cross-reference inside another resource's `uri`,
    and missing it would have produced an unresolvable template an hour into a run.
    """
    defects = []
    names = {r.get("name") for r in (doc or {}).get("resources") or [] if r.get("name")}
    for r in (doc or {}).get("resources") or []:
        who = f"{r.get('kind','<no kind>')}/{r.get('name','<no name>')}"
        if not r.get("kind"):
            defects.append(f"{fname}: a resource has no `kind`")
        if not r.get("name"):
            defects.append(f"{fname}: {r.get('kind','?')} has no `name`")

        body, assertion = r.get("driftBody"), r.get("driftAssert")
        if body is not None and assertion is None:
            defects.append(f"{fname}: {who} declares driftBody with no driftAssert -- "
                           f"the probe skips it at runtime, so the drift verdict is "
                           f"silently lost mid-run")
        if assertion is not None and body is None:
            defects.append(f"{fname}: {who} declares driftAssert with no driftBody -- "
                           f"nothing would perturb the field it asserts")
        if isinstance(assertion, dict):
            if "path" not in assertion:
                defects.append(f"{fname}: {who} driftAssert has no `path`")
            modes = [k for k in ("equals", "contains") if k in assertion]
            if len(modes) == 0:
                defects.append(f"{fname}: {who} driftAssert needs `equals` (exact, for "
                               f"a scalar) or `contains` (recursive subset, for an "
                               f"object the API decorates)")
            elif len(modes) > 1:
                defects.append(f"{fname}: {who} driftAssert declares BOTH equals and "
                               f"contains -- ambiguous, and rejected at runtime")

    # ScheduledJob steps carry three rules the OAS CANNOT express: `httpVerb` and
    # `actionUri` are bare strings with no enum, exactly like Registry's `size`. All
    # three were measured live and recorded in coverage.md, and then a chain entry
    # violated two of them anyway:
    #
    #   * httpVerb must be POST -- the vendor supports no other verb for a step
    #   * actionUri must be RELATIVE (`poweroff`), never a full path. A full path is
    #     rejected as "not configured for this resource typology"
    #   * the only supported actions are poweron and poweroff
    #
    # tests/ga/chains/schedule-metering.yaml carried `httpVerb: GET` and an actionUri
    # pointing at a full VPC path. tests/ga/derived/payloads.yaml said so in those
    # words, ending "Do not run it as written" -- and nothing enforced it, so a
    # re-verification pass ran it and spent 900s collecting a 400 that was predicted in
    # this repo. A prose warning is not a gate.
    for r in (doc or {}).get("resources") or []:
        if r.get("kind") != "ScheduledJob":
            continue
        who = f"ScheduledJob/{r.get('name','<no name>')}"
        steps = (((r.get("spec") or {}).get("properties") or {}).get("steps")) or []
        for n, st in enumerate(steps):
            if not isinstance(st, dict):
                continue
            verb = st.get("httpVerb")
            if verb != "POST":
                defects.append(f"{fname}: {who} step[{n}] httpVerb={verb!r} -- the "
                               f"vendor supports POST only; the OAS types this as a bare "
                               f"string so nothing else will tell you")
            act = st.get("actionUri") or ""
            if act.startswith("/"):
                defects.append(f"{fname}: {who} step[{n}] actionUri is a FULL PATH "
                               f"({act[:48]}...) -- it must be relative; a full path is "
                               f"rejected as 'not configured for this resource typology'")
            elif act not in ("poweron", "poweroff"):
                defects.append(f"{fname}: {who} step[{n}] actionUri={act!r} -- the only "
                               f"supported step actions are poweron and poweroff")

    # `${id:X}` resolves X as a CR NAME or a KIND -- ga_chain.py's own docstring says
    # so, and an earlier version of this gate rejected the kind form and flagged four
    # working references in storage.yaml. `self` is the reserved word for the resource
    # carrying the template.
    #
    # The sharper hazard is in that same docstring: `${id:Kind}` "resolves to whichever
    # ran last", so a kind reference in a chain holding TWO resources of that kind is
    # ambiguous. It does not fail -- it silently picks one, which is how a chain
    # produces a confident wrong result rather than an error. That is the check worth
    # having, and the comment at ga_chain.py:747 records it happening with ${id:Vpc}.
    kinds = [r.get("kind") for r in (doc or {}).get("resources") or [] if r.get("kind")]
    dup_kinds = {k for k in kinds if kinds.count(k) > 1}
    for ref in sorted(set(re.findall(r"\$\{id:([^}]+)\}", json.dumps(doc or {})))):
        if ref == "self":
            continue
        if ref in names:
            continue                                  # unambiguous: a CR name
        if ref in dup_kinds:
            defects.append(f"{fname}: ${{id:{ref}}} is a KIND and this chain declares "
                           f"{kinds.count(ref)} resources of it, so it resolves to "
                           f"whichever ran last. Name the resource instead.")
        elif ref not in kinds:
            defects.append(f"{fname}: ${{id:{ref}}} matches no resource NAME or KIND in "
                           f"this chain (names: {sorted(names)}; kinds: "
                           f"{sorted(set(kinds))}) -- unresolvable at runtime, after "
                           f"the earlier resources have already been created")
    return defects


def verify_ga_chain_shape(errors):
    """Every GA chain must be statically well-formed before it can cost anything."""
    # A screen that cannot detect a known-bad case is a function that returns false.
    good = {"resources": [
        {"kind": "Vpc", "name": "a"},
        {"kind": "Subnet", "name": "b",
         "spec": {"p": "${id:a}", "q": "${id:Vpc}"},      # kind form is legal
         "drift": "/x/${id:self}"},
        {"kind": "Folder", "name": "c", "driftBody": {"name": "x"},
         "driftAssert": {"path": "name", "equals": "y"}},
        {"kind": "Thing", "name": "d", "driftBody": {"p": {}},
         "driftAssert": {"path": "properties.vpc", "contains": {"uri": "/v"}}},
        {"kind": "ScheduledJob", "name": "j", "spec": {"properties": {
            "steps": [{"httpVerb": "POST", "actionUri": "poweroff"}]}}},   # the good shape
    ]}
    assert _chain_defects(good) == [], _chain_defects(good)
    for bad, why in [
        ({"resources": [{"kind": "K", "name": "a", "driftBody": {}}]}, "body, no assert"),
        ({"resources": [{"kind": "K", "name": "a",
                         "driftAssert": {"path": "x", "equals": 1}}]}, "assert, no body"),
        ({"resources": [{"kind": "K", "name": "a", "driftBody": {},
                         "driftAssert": {"equals": 1}}]}, "no path"),
        ({"resources": [{"kind": "K", "name": "a", "driftBody": {},
                         "driftAssert": {"path": "x"}}]}, "no mode"),
        ({"resources": [{"kind": "K", "name": "a", "driftBody": {},
                         "driftAssert": {"path": "x", "equals": 1,
                                         "contains": {}}}]}, "both modes"),
        ({"resources": [{"kind": "K", "name": "a",
                         "spec": {"p": "${id:nope}"}}]}, "dangling id ref"),
        ({"resources": [{"kind": "Vpc", "name": "a"}, {"kind": "Vpc", "name": "b"},
                        {"kind": "S", "name": "c",
                         "spec": {"p": "${id:Vpc}"}}]}, "ambiguous kind ref"),
        ({"resources": [{"kind": "ScheduledJob", "name": "j", "spec": {"properties": {
            "steps": [{"httpVerb": "GET", "actionUri": "poweroff"}]}}}]}, "step verb GET"),
        ({"resources": [{"kind": "ScheduledJob", "name": "j", "spec": {"properties": {
            "steps": [{"httpVerb": "POST",
                       "actionUri": "/projects/x/providers/y"}]}}}]}, "actionUri full path"),
        ({"resources": [{"kind": "ScheduledJob", "name": "j", "spec": {"properties": {
            "steps": [{"httpVerb": "POST", "actionUri": "reboot"}]}}}]}, "unsupported action"),
        ({"resources": [{"name": "a"}]}, "no kind"),
    ]:
        assert _chain_defects(bad), f"screen misses: {why}"

    n = 0
    for f in sorted(glob.glob("tests/ga/chains/*.yaml")):
        try:
            doc = yaml.safe_load(open(f, encoding="utf-8"))
        except Exception as e:
            errors.append(f"{f}: unparseable -- {e}")
            continue
        n += 1
        errors.extend(_chain_defects(doc, f))
    # Without a floor, a directory rename makes this pass over nothing. oasgen's point.
    if n < 10:
        errors.append(f"only {n} GA chain(s) inspected -- expected at least 10; has "
                      f"tests/ga/chains/ moved?")
    elif n:
        print(f"Checked {n} GA chain(s) for static defects.")


def verify_no_return_in_finally(errors):
    """No .py in this repo may `return` from inside a `finally` block.

    A `return` there swallows an exception that was propagating, turning a failed run
    into a silent pass. `scripts/ga_chain.py` had one, thirty lines below a comment in
    the same block that I had written explaining why not to:

        # Deliberately not `return`: returning from a finally block swallows an
        # exception that was propagating, turning a failed run into a silent pass.

    The rule was documented in the file and then violated in the file, and it was
    caught only because Python 3.14 emitted a warning that happened to land in a log I
    happened to read during a live billable run. This is that rule converted from a
    comment into a check -- a comment enforces nothing.

    Fourth instance of one pattern between this session and openstack-nova-operator-kog
    in a day: a hazard explained in a comment and then not avoided in the function
    beside it. Theirs was a `_collides()` docstring about deliberate over-derivation,
    thirty lines from a grep whose `[a-z.]` class silently truncated
    `status.server_group.id`.
    """
    # A screen that cannot detect a known-bad case is a function that returns false.
    # Both directions, and the two scope cases that a naive walk gets wrong.
    assert _returns_in_finally(
        "def f():\n    try:\n        return 0\n    finally:\n        return 1\n", "<t>") == [5]
    assert _returns_in_finally(
        "def f():\n    try:\n        return 1\n    finally:\n        pass\n", "<t>") == []
    assert _returns_in_finally(
        "def f():\n    try:\n        pass\n    finally:\n        def g():\n"
        "            return 2\n", "<t>") == []          # inner scope: legal
    assert _returns_in_finally(
        "def f():\n    try:\n        pass\n    finally:\n        if 1:\n"
        "            return 3\n", "<t>") == [6]         # nested in a block: still a hit

    checked = 0
    for f in sorted(glob.glob("scripts/**/*.py", recursive=True)
                    + glob.glob("tests/**/*.py", recursive=True)):
        try:
            src = open(f, encoding="utf-8").read()
        except Exception as e:
            errors.append(f"{f}: unreadable ({e})")
            continue
        try:
            hits = _returns_in_finally(src, f)
        except SyntaxError as e:
            errors.append(f"{f}: does not parse -- {e}")
            continue
        checked += 1
        for ln in hits:
            errors.append(
                f"{f}:{ln}: `return` inside a `finally` block. It swallows an "
                f"exception that was propagating and turns a failed run into a silent "
                f"pass. Set a flag in the finally and return after the try/finally.")
    if checked:
        print(f"Checked {checked} Python file(s) for `return` in a `finally`.")


def verify_create_pending_predicate(errors):
    """The #818 detector's predicate must report BOTH outcomes, and must stay different
    from the not-requested-blind predicate it replaced.

    WHY THIS LIVES IN validate.py. scripts/create_pending_latch_check.py has now run
    against three clusters and printed `latched (#818) : 0` every time. That number is the
    entire product of the check, and its positive branch has never once executed -- so
    every "0 latched" has rested on arithmetic nobody ran. Fixtures are the only honest way
    to run it: planting a real `external-create-pending` on a live CR induces the very
    defect a bump measurement exists to observe, so the one cluster where a positive could
    be staged is the one place it must not be.

    WHAT THIS DOES NOT COVER, said plainly: the kubectl walk. That half IS demonstrated
    live -- runs report `CRs examined : 4` and above, so the walk reaches real objects.
    What was missing was the decision made about them, and that is what the fixtures cover.

    THE CONTROL. Case (c) is the LoadBalancer/AiKey shape -- pending cleared by
    `not-requested` alone. A predicate blind to that third clearer calls it LATCHED, which
    is the false positive the detector was written to avoid. The paired assert proves these
    fixtures can still tell the two predicates apart, so a regression to the blind form
    fails here instead of surfacing as 36 phantom latches on a fresh cluster.
    """
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    try:
        import create_pending_latch_check as c818
    except Exception as e:
        errors.append("cannot import scripts/create_pending_latch_check.py: %s" % e)
        return

    P = c818.PENDING
    S = "krateo.io/external-create-succeeded"
    F = "krateo.io/external-create-failed"
    N = "krateo.io/external-create-not-requested"
    # The fixtures name the clearers literally, so a rename upstream must not pass quietly.
    assert c818.CLEARERS == (S, F, N), c818.CLEARERS

    T0 = "2026-11-18T10:00:00Z"
    T1 = "2026-11-18T10:00:01Z"
    T2 = "2026-11-18T10:00:02Z"

    # (a) pending with no clearer at all: the shape a 404 create leaves behind.
    assert c818.latch_state({P: T0}) == c818.LATCHED
    # (b) pending strictly newer than its clearer.
    assert c818.latch_state({P: T1, S: T0}) == c818.LATCHED
    # (c) cleared by `not-requested` ALONE -- a no-create kind, healthy.
    assert c818.latch_state({P: T0, N: T1}) == c818.CLEAN
    # (d) equal stamps: one pass wrote both. The healthy shape measured at the 0.67.0 pin.
    assert c818.latch_state({P: T0, S: T0}) == c818.CLEAN
    # (e) newer than `failed` but older than `succeeded`: the max is over ALL clearers.
    assert c818.latch_state({P: T1, F: T0, S: T2}) == c818.CLEAN
    # (f) no marker. An empty value is not a marker either.
    assert c818.latch_state({}) == c818.NO_MARKER
    assert c818.latch_state({S: T0}) == c818.NO_MARKER
    assert c818.latch_state({P: ""}) == c818.NO_MARKER

    # CONTROL: the predicate that ignores `not-requested` disagrees on (c). If this assert
    # ever fails, these fixtures have stopped being able to catch that regression.
    def blind(ann):
        pend = ann.get(P)
        if not pend:
            return c818.NO_MARKER
        clears = [ann[k] for k in (S, F) if ann.get(k)]
        return c818.LATCHED if pend > (max(clears) if clears else "") else c818.CLEAN
    assert blind({P: T0, N: T1}) == c818.LATCHED, \
        "the fixture no longer distinguishes the not-requested-blind predicate"

    # Offsets -- the reason _ts parses rather than comparing strings. 10:00+01:00 is 09:00Z,
    # OLDER than a 09:30Z pending, so this IS a latch; a string compare reads the clearer as
    # newer and reports CLEAN, hiding it.
    assert c818.latch_state({P: "2026-11-18T09:30:00Z",
                             S: "2026-11-18T10:00:00+01:00"}) == c818.LATCHED
    assert "2026-11-18T09:30:00Z" < "2026-11-18T10:00:00+01:00", \
        "the offset fixture no longer exercises the case a string compare gets wrong"

    # --- RFC3339Nano, which is what provider-runtime writes (unstructured-runtime, the
    # runtime this repo's controllers actually run on, writes second-precision RFC3339 from
    # time.Now() -- measured at v1.17.1, v1.27.1 and v1.28.1). A tool reading "the create
    # annotations" meets both, so both are fixtures.

    # The trailing-zero trap. RFC3339Nano trims zeros, so the LATER instant (.1) sorts
    # BEFORE the earlier one (no fraction), because '.' is 0x2E and 'Z' is 0x5A.
    assert c818.latch_state({P: "2026-11-18T10:00:00.1Z",
                             S: "2026-11-18T10:00:00Z"}) == c818.LATCHED
    assert "2026-11-18T10:00:00.1Z" < "2026-11-18T10:00:00Z", \
        "the trailing-zero fixture no longer exercises the 'Z' > '.' case a string compare " \
        "gets wrong"

    # Nanosecond precision survives. fromisoformat truncates past the microsecond, so these
    # two would parse EQUAL and a strictly-newer test would call a real latch clean.
    assert c818.latch_state({P: "2026-11-18T10:00:00.123456789Z",
                             S: "2026-11-18T10:00:00.123456001Z"}) == c818.LATCHED
    # CONTROL, in two halves: the sub-microsecond digits are carried, and the datetime
    # halves are identical -- so that fixture can ONLY be passing on the carried digits.
    assert c818._ts("2026-11-18T10:00:00.123456789Z", "t")[1] == 789, \
        "digits past the microsecond are no longer carried; sub-microsecond ordering is lost"
    assert c818._ts("2026-11-18T10:00:00.123456789Z", "t")[0] == \
        c818._ts("2026-11-18T10:00:00.123456001Z", "t")[0], \
        "the datetime halves of those two stamps now differ, so the fixture is not testing " \
        "what it claims to test"

    # Nine digits must parse at all. How many fractional digits fromisoformat tolerates has
    # moved across Python versions, and CI pins 3.12 while this is developed on 3.14.
    # pending 09:00:00.000000001Z is OLDER than a clearer at 10:00:00.123456789+01:00,
    # which is 09:00:00.123456789Z -- so this is CLEAN. Written the other way round first,
    # and the fixtures caught the expectation rather than the code.
    assert c818.latch_state({P: "2026-11-18T09:00:00.000000001Z",
                             S: "2026-11-18T10:00:00.123456789+01:00"}) == c818.CLEAN

    # An unorderable stamp must RAISE, so main() reports COULD NOT TELL rather than folding
    # the CR into a clean count.
    for bad in ("not-a-time", "2026-11-18T10:00:00", "2026-11-18T10:00:00.Z"):
        try:
            c818.latch_state({P: bad})
        except ValueError:
            pass
        else:
            errors.append("create_pending_latch_check.latch_state accepted the unorderable "
                          "stamp %r instead of raising, so main() would count that CR as "
                          "clean" % bad)
    print("Checked the #818 latch predicate against fixtures: both outcomes, the "
          "not-requested control, both runtimes' timestamp formats (mixed offset, "
          "trailing-zero trim, nanosecond precision) and three unorderable stamps.")


# Kinds whose declared identifiers are NOT findable at the item root of their observe
# response. Every entry must carry the measured reason and the fix, and the gate below
# errors if an entry stops applying -- a stale allowlist exempts the next kind that breaks
# under a comment about a different one.
#
# IT IS EMPTY, as of 2026-11-22. AlertRule was the only entry and it has been FIXED, in
# `restdefinitions/metering/alertrule.yaml`, by the configuration this entry used to say
# did not exist.
#
# RETRACTED, AND THE REASONING LEFT STANDING SO THE MISTAKE IS LEGIBLE. The entry said:
#
#   "AND NOTHING IN THE CRD CAN EXPRESS IT TODAY -- so do not go looking for the
#    configuration that fixes this, because there isn't one. [...] the response direction
#    NEVER REACHES THE COMPARISON: builder.go:35 applies only request-direction entries,
#    and the client struct carries IdentifierFields, IdentifiersMatchPolicy and Resource
#    with no mapping of any kind, so isItemMatch has nothing to consult."
#
# Every clause about the client struct is true. The CONCLUSION is false, and it was the
# load-bearing one. Measured at tag 0.84.0:
#
#   * builder.go:340 does skip inResponse entries -- with the comment "response-direction
#     (inResponse) entry, handled elsewhere". I read "handled elsewhere" and concluded
#     "nowhere". The comment says the opposite of what I took from it.
#   * normalizeItems (restclient.go:698) is elsewhere. It calls
#     fieldmapping.NormalizeResponseBody on EVERY findby item, and the error it raises
#     settles the ordering: "normalizing findby item %d before matching".
#   * So the comparison never consults a mapping -- and never needs to. The ITEM is
#     rewritten before isItemMatch is called on it.
#   * normalizeItems exists FOR THIS BUG. Its docstring describes GitHub returning
#     head/base as objects where spec.head is a string, and spells out the consequence in
#     our own words: such a findby "does not fail, it re-creates a resource that already
#     exists" (#145).
#
# HOW THE ERROR WAS MADE, because it is the reusable part: I did not read
# rest-dynamic-controller. I took a peer's wiring trace, which was sincere and partly
# right, and published its conclusion as measurement. The correction also did not arrive
# clean -- I was then told the mapping writes into the CR's `status`, which is wrong too:
# bodyRelativePath (fieldmapping.go:269) STRIPS the leading `spec.`/`status.`, the write
# lands on the item, and isInResource reads the live CR. A mapping fixes the RESPONSE side
# only. Three accounts, two of them wrong, and the file that settles it was readable the
# whole time -- see [[written-evidence-goes-unconsulted]].
#
# WHAT IS STILL UNPROVEN: that AlertRule now matches. The relocation is derived from
# source, not observed -- `Aruba.Insight/alertRules` 404s on this account, so findby never
# reaches the matcher. The gate below checks the declaration is coherent (the mapping's
# source exists, both sides name one agreed path); it cannot check the runtime.
IDENTIFIER_NOT_IN_RESPONSE = {}


def verify_chain_configuration_refs(errors):
    """Every `configurationRef` a GA chain names must be provided by a manifest we ship.

    WHAT THIS CATCHES, precisely: a chain naming a Configuration that nothing in samples/
    provides -- a typo, or a manifest renamed without the chains following.

    WHAT IT DOES NOT CATCH, said plainly because the distinction cost a billable run. The
    Registry chain's `registry-config` DOES have a manifest (samples/container/
    registry-configuration.yaml) and so does its ElasticIp dependency's `elasticip-config`.
    They had simply never been APPLIED to the cluster, so `registryconfigurations -A`
    returned "No resources found" while every static check passed. A dangling
    configurationRef does not fail the apply: the CR is admitted and then cannot reconcile,
    with no auth and no api-version, which reads like a broken controller.

    That failure is only observable against a cluster, so it is gated there instead --
    ga_chain.py now refuses before the first create rather than after two billable
    dependencies. This check is the static half and is NOT a substitute for it.

    It also prints what each chain requires, which is the thing an operator needs before
    opening a window.
    """
    by_name = {}
    for f in sorted(glob.glob("samples/**/*.yaml", recursive=True)):
        try:
            docs = list(yaml.safe_load_all(open(f)))
        except Exception as exc:
            errors.append("%s: will not parse (%s), so the Configurations it may provide "
                          "were NOT counted" % (f, exc))
            continue
        for d in docs:
            if not isinstance(d, dict):
                continue
            k = str(d.get("kind") or "")
            n = ((d.get("metadata") or {}).get("name"))
            if k.endswith("Configuration") and n:
                by_name.setdefault(n, []).append((k, f))

    chains, required = 0, {}
    for path in sorted(glob.glob("tests/ga/chains/*.yaml")):
        try:
            chain = yaml.safe_load(open(path))
        except Exception as exc:
            errors.append("%s: will not parse (%s), so its configurationRefs were NOT "
                          "checked" % (path, exc))
            continue
        if not isinstance(chain, dict) or not chain.get("resources"):
            continue
        chains += 1
        for res in chain["resources"]:
            if not isinstance(res, dict):
                continue
            ref = (res.get("spec") or {}).get("configurationRef") or {}
            cname = ref.get("name")
            if not isinstance(cname, str) or not cname or "${" in cname:
                continue          # templated or absent; nothing static to resolve
            want_kind = "%sConfiguration" % res.get("kind", "")
            got = by_name.get(cname)
            if not got:
                errors.append(
                    "%s: %s/%s names configurationRef %r, and NO manifest under samples/ "
                    "provides a Configuration by that name. The CR would be admitted and "
                    "then never reconcile -- no auth, no api-version -- which reads like a "
                    "broken controller rather than a missing object."
                    % (path, res.get("kind"), res.get("name"), cname))
                continue
            kinds = {k for k, _ in got}
            if want_kind not in kinds:
                errors.append(
                    "%s: %s/%s names configurationRef %r, but the manifest(s) providing "
                    "that name are %s -- not %s. A Configuration of the wrong kind cannot "
                    "serve this resource."
                    % (path, res.get("kind"), res.get("name"), cname,
                       ", ".join(sorted(kinds)), want_kind))
                continue
            required.setdefault(os.path.basename(path), set()).add(cname)

    for chain_file in sorted(required):
        print("  %-28s requires Configuration(s): %s"
              % (chain_file, ", ".join(sorted(required[chain_file]))))
    print("Checked configurationRef in %d GA chain(s) against %d Configuration manifest(s) "
          "(static only; in-cluster presence is ga_chain.py's preflight)"
          % (chains, len(by_name)))

def _delegated_write_verbs(res):
    """Write verbs of a RestDefinition resource delegated to a RESTAction via `<verb>ApiRef`.

    A verb is declared one of two ways: an `action:` entry in verbsDescription, or a
    `<verb>ApiRef` that hands it to a Snowplow RESTAction. Checks that read only
    verbsDescription go clean over the second WITHOUT SAYING SO. The delegated body is
    built by the RESTAction's `payload`, which is jq text, not an OAS schema, so its field
    names are NOT recoverable offline (cloudserver-update.restaction.yaml builds its
    bodies from `.add`/`.del` iterator variables inside `${ { ... } }`; recovering names
    would mean evaluating jq against live state). A check that needs a body schema must
    therefore REPORT the delegated verb as outside its reach, never skip it quietly.

    The KEY is looked up and must hold a mapping with a `name`: a `createApiRef: null`, or
    the word appearing in an annotation value, is not a declaration. A verb that is also a
    native `action:` entry is not counted as delegated; the native body is what is checked.
    """
    native = {str(v.get("action", "")).lower() for v in (res.get("verbsDescription") or [])
              if isinstance(v, dict)}
    out = set()
    for verb in ("create", "update"):
        ref = res.get(verb + "ApiRef")
        if isinstance(ref, dict) and ref.get("name") and verb not in native:
            out.add(verb)
    return out


def _jq_object_key_depths(text):
    """Static object-literal keys of a RESTAction `payload` (jq), as ({name: min depth}, n_dynamic).

    Depth 1 is a top-level key of the body, matching how the OAS walk counts properties.
    The jq is NOT evaluated: this reads only the keys a body CAN carry, which is what the
    findby-filter check needs ("can a write change this field"). A key written as `(expr)`
    cannot be named offline and is counted in n_dynamic so the caller can refuse to call
    the body read. Strings are skipped, so a key-looking word inside a string is not a key.
    A leading `${` wrapper is a neutral frame, not an object."""
    t = text.strip()
    stack, names, dynamic = [], {}, 0
    expect_key = False
    i, n = 0, len(t)
    if t.startswith("${"):
        stack.append("(")
        i = 2
    while i < n:
        c = t[i]
        if c == '"':
            j = i + 1
            while j < n and t[j] != '"':
                j += 2 if t[j] == "\\" else 1
            if expect_key:
                names.setdefault(t[i + 1:j], sum(1 for x in stack if x == "{"))
                expect_key = False
            i = j + 1
            continue
        if expect_key and c == "(":
            dynamic += 1                       # `{(expr): v}`: a computed key name
            expect_key = False
            stack.append(c)
        elif c in "{([":
            stack.append(c)
            expect_key = (c == "{")
        elif c in "})]":
            if stack:
                stack.pop()
            expect_key = False
        elif c == "," and stack and stack[-1] == "{":
            expect_key = True
        elif expect_key and not c.isspace():
            m = re.match(r"\$?([A-Za-z_][A-Za-z0-9_-]*)", t[i:])
            if m:
                names.setdefault(m.group(1), sum(1 for x in stack if x == "{"))
                i += m.end()
                expect_key = False
                continue
            expect_key = False
        i += 1
    return names, dynamic


def _restaction_index():
    """{(namespace, name): (path, parsed doc, raw text)} for every RESTAction under restactions/."""
    idx = {}
    for f in sorted(glob.glob("restactions/**/*.yaml", recursive=True)):
        raw = open(f).read()
        for d in yaml.safe_load_all(raw):
            if isinstance(d, dict) and d.get("kind") == "RESTAction":
                m = d.get("metadata") or {}
                idx[(m.get("namespace"), m.get("name"))] = (f, d, raw)
    return idx


def _delegated_bodies(res, idx):
    """Read the write bodies delegated via `<verb>ApiRef`, for every spelling that exists.

    Returns (reads, problems). `reads` is [(verb, restaction path, {key: depth}, raw text, spec as JSON)];
    `problems` is one string per delegated verb whose body could NOT be read, each naming the
    stage that failed -- an unreadable body is never a clean one. Covers create and update
    (the verbs _delegated_write_verbs reports); deleteApiRef is not a body that changes a
    spec field and is out of scope here."""
    reads, problems = [], []
    for verb in sorted(_delegated_write_verbs(res)):
        ref = res.get(verb + "ApiRef") or {}
        hit = idx.get((ref.get("namespace"), ref.get("name")))
        if not hit:
            problems.append("%sApiRef %s/%s names no RESTAction under restactions/"
                            % (verb, ref.get("namespace"), ref.get("name")))
            continue
        f, doc, raw = hit
        code = json.dumps(doc.get("spec") or {})    # parsed values only: comments excluded
        names, dyn, payloads = {}, 0, 0
        for stage in ((doc.get("spec") or {}).get("api") or []):
            pl = stage.get("payload") if isinstance(stage, dict) else None
            if not isinstance(pl, str):
                continue
            payloads += 1
            nm, dn = _jq_object_key_depths(pl)
            dyn += dn
            for k, dep in nm.items():
                names[k] = min(dep, names.get(k, dep))
        if payloads == 0:
            problems.append("%sApiRef -> %s carries no stage `payload`, so no write body "
                            "was read" % (verb, f))
        elif dyn:
            problems.append("%sApiRef -> %s builds %d payload key(s) with a computed name, "
                            "which cannot be read offline" % (verb, f, dyn))
        else:
            reads.append((verb, f, names, raw, code))
    return reads, problems


def _line_of(raw, pattern):
    """1-based line of the first regex match in raw, or 0 when absent."""
    m = re.search(pattern, raw, re.M)
    return raw.count("\n", 0, m.start()) + 1 if m else 0


def verify_identifiers_resolve_on_both_sides(errors):
    """Every declared identifier must resolve on BOTH sides of the match, not just the response.

    THIS GATE CHECKED ONE SIDE UNTIL 2026-11-22, and the half it missed is the half that
    produces the bug. oasgen-provider traced the mechanism: `identifiers` is ONE path applied
    to BOTH sides. `isItemMatch` resolves it against the response item at arbitrary depth;
    `isInResource` (clienttools.go:204) then resolves THE SAME PATH against `spec.<path>` and
    `status.<path>` on the CR. A path that resolves in the response and not on the CR fails to
    match, findby answers "absent" for a resource that is present, and a create follows.

    So the invariant is AGREEMENT, not depth -- which is also why 28 kinds using
    `metadata.name` work: the item has `metadata.name` and the CR has `spec.metadata.name`.
    When this gate only read the response, "35 of 36 clean" verified one side and INFERRED
    the other, and the sentence I wrote about why the 30 others work was an explanation my own
    evidence could not distinguish from a wrong one.

    THE CR SIDE, derived offline: a CR's spec comes from the create/update/dispatch REQUEST
    body, minus `excludedSpecFields`, restricted by `includedSpecFields` when set; its status
    carries `additionalStatusFields`. So an identifier can be unreachable on the CR side four
    ways -- absent from the request body, removed by excludedSpecFields, omitted by
    includedSpecFields, or (for the no-create case below) never derived at all.

    THE NO-CREATE CASE IS NOT A DEFECT, and getting that right needed evidence rather than
    reasoning. A kind declaring only findby+get has no request body, so by the rule above its
    identifier would look unreachable -- LoadBalancer read exactly that way on the first run
    of this check. It is a FALSE POSITIVE: oasgen derives such a kind's spec from the
    identifiers themselves, which is what a findby-only kind needs. Measured, not assumed --
    `tests/compositions/no-create-rollup` sets `spec.metadata.name` on a LoadBalancer and a
    real apiserver ADMITTED it during the composition probe run, reaching
    Ready=False/NoCreateVerbDeclared, which admission is a precondition for. The generated
    sample agrees (`samples/network/loadbalancer.yaml`), but the sample is written by our own
    generator, so it corroborates rather than proves.

    Every declared identifier must also be findable at the item root of the observe response.

    WHY THIS IS A DIFFERENT GATE FROM THE STATUS-FIELD ONE. The sibling check above proves
    additionalStatusFields paths exist in the response. Identifiers were never checked, and
    they carry more weight: an identifier is how `findby` decides whether the resource
    EXISTS. One that cannot be located in the response makes the match fail, the check
    answers "absent" for a resource that is present, and on first contact a CREATE follows.
    That is the same failure shape as narrowing a findby with `offset`/`limit` -- a
    successful 200 that is indistinguishable from absence -- and it is reachable here
    without any Configuration at all, from the definition alone.

    UNRESOLVED IS NOT ABSENT, and this gate counts what it skipped. A document, operation
    or response schema that will not resolve is its own error naming the stage, never a
    missing-identifier report and never silence.

    THE RESPONSE SIDE IS NOT JUST THE RAW SCHEMA, corrected 2026-11-22. A findby verb's
    response-direction `fieldMapping` relocates a path onto each item BEFORE isItemMatch
    runs (normalizeItems, restclient.go:698), so an identifier absent from the document can
    still resolve -- and this check now follows that relocation instead of denying it
    exists. It also verifies the mapping's SOURCE is present, because a mapping whose
    source is absent is a silent no-op that leaves the identifier unresolved while looking
    configured. See the retraction above IDENTIFIER_NOT_IN_RESPONSE.

    Re-measured 2026-12-07 (issue #205 blind spot 1), and the 2026-11-22 sentence below is
    NARROWED, not repeated. Its "36 of 36 on both sides" was true of a weaker check: for
    CloudServer, the one kind with a delegated verb (updateApiRef), the delegated body was
    never read and the summary line did not count it. Now the run prints the response-side
    count, the CR-side count split by route (native write body / findby-only), the number
    of kinds NOT examined, and the delegated verbs read; it VOIDS at zero CR-side kinds.
    A delegated update/create verb is checked by reading its RESTAction for
    `spec.<identifier>`; a kind whose ONLY write verbs are delegated, or a delegated body
    that cannot be read, is an ERROR rather than a NOTE. What a delegated body does NOT
    get is a field-level check against the CR: it is jq, and it reads the spec rather than
    defining it. The 2026-11-22 text follows.

    Measured 2026-11-22: 36 of 36 kinds resolve every identifier on BOTH sides, 0 were
    skipped, and the allowlist is empty. AlertRule was the last entry and is now fixed by
    declaration, not exempted. Four controls, run on a scratch copy: mapping removed,
    caught; mapping source absent, caught by its own error; mapping destination pointed
    elsewhere, caught; the previously shipped `identifiers: ['name']` restored, caught on
    BOTH arms -- which is the pre-fix state, reproduced.
    """
    cm_by_name = {}
    for f in sorted(glob.glob("configmaps/*.yaml")):
        cm = yaml.safe_load(open(f))
        if cm and (cm.get("metadata") or {}).get("name"):
            cm_by_name[cm["metadata"]["name"]] = cm.get("data") or {}

    def deref(doc, node, seen=None):
        seen = seen or set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if ref in seen or not ref.startswith("#/"):
                return None
            seen.add(ref)
            cur = doc
            for seg in ref[2:].split("/"):
                if not isinstance(cur, dict) or seg not in cur:
                    return None
                cur = cur[seg]
            node = cur
        return node

    def props_of(doc, schema):
        schema = deref(doc, schema)
        if not isinstance(schema, dict):
            return {}
        out = dict(schema.get("properties") or {})
        for sub in schema.get("allOf") or []:
            sub = deref(doc, sub)
            if isinstance(sub, dict):
                out.update(sub.get("properties") or {})
        return out

    def walk(doc, schema, prefix="", depth=0, seen=None, out=None):
        out = {} if out is None else out
        seen = seen or set()
        schema = deref(doc, schema)
        if not isinstance(schema, dict) or depth > 12:
            return out
        if id(schema) in seen:
            return out
        seen = seen | {id(schema)}
        for name, sub in props_of(doc, schema).items():
            path = "%s.%s" % (prefix, name) if prefix else name
            out[path] = depth
            sub_d = deref(doc, sub) or {}
            if sub_d.get("type") == "array":
                walk(doc, sub_d.get("items") or {}, path + "[]", depth + 1, seen, out)
            else:
                walk(doc, sub_d, path, depth + 1, seen, out)
        return out

    def response_schema(doc, op):
        for code in ("200", "201", "202"):
            r = deref(doc, (op.get("responses") or {}).get(code)) or {}
            content = r.get("content") or {}
            for ct in ("application/json", "application/json; charset=utf-8", "*/*"):
                if ct in content:
                    return (content[ct] or {}).get("schema") or {}
            if content:
                return (list(content.values())[0] or {}).get("schema") or {}
        return None

    checked, offenders, cr_offenders = 0, {}, {}
    cr_delegated = {}   # kind -> (delegated verbs, whether any native body WAS read)
    cr_native = cr_derived = 0       # CR side read from a native body / derived (findby-only)
    deleg_read = 0                   # delegated verbs whose RESTAction body WAS read
    ra_idx = _restaction_index()
    for path in sorted(glob.glob("restdefinitions/**/*.yaml", recursive=True)):
        d = yaml.safe_load(open(path))
        if not d or d.get("kind") != "RestDefinition":
            continue
        spec = d.get("spec") or {}
        res = spec.get("resource") or {}
        kind = res.get("kind", path)
        ids = res.get("identifiers") or []
        if not ids:
            continue
        verbs = {v.get("action"): v for v in (res.get("verbsDescription") or [])
                 if isinstance(v, dict)}
        obs = verbs.get("findby") or verbs.get("get")
        if not obs:
            errors.append("%s: declares identifiers but neither findby nor get, so they "
                          "were NOT checked" % kind)
            continue
        oas = obs.get("oasPath") or spec.get("oasPath") or ""
        parts = oas[len("configmap://"):].split("/") if oas.startswith("configmap://") else []
        if len(parts) != 3 or parts[1] not in cm_by_name or parts[2] not in cm_by_name[parts[1]]:
            errors.append("%s: cannot resolve oasPath %r, so its identifiers were NOT "
                          "checked" % (kind, oas))
            continue
        try:
            doc = json.loads(cm_by_name[parts[1]][parts[2]])
        except ValueError as exc:
            errors.append("%s: document will not parse (%s), so its identifiers were NOT "
                          "checked" % (kind, exc))
            continue
        op = ((doc.get("paths") or {}).get(obs.get("path")) or {}).get(
            (obs.get("method") or "get").lower())
        if not op:
            errors.append("%s: %s %s is not in its document, so its identifiers were NOT "
                          "checked" % (kind, (obs.get("method") or "?").upper(),
                                       obs.get("path")))
            continue
        sch = response_schema(doc, op)
        if sch is None:
            errors.append("%s: the observe verb declares no 2xx JSON response, so its "
                          "identifiers were NOT checked" % kind)
            continue
        paths = set(walk(doc, sch))
        roots = [""]
        for w in ("values", "items", "value", "data", obs.get("itemsPath") or ""):
            if w and (w in paths or any(p.startswith(w + "[].") for p in paths)):
                roots += [w + "[].", w + "."]
        checked += 1

        # A RESPONSE-DIRECTION fieldMapping RELOCATES a path BEFORE the match, so the raw
        # response schema is not the last word on the response side.
        #
        # THIS CORRECTS A PUBLISHED CLAIM OF MINE. I wrote that the response direction
        # "never reaches the comparison" and told the reader not to look for the
        # configuration that fixes it. Measured at tag 0.84.0, that is wrong:
        #   * builder.go:340 skips inResponse entries with the comment "handled elsewhere"
        #     -- which I read as "dropped". It is not.
        #   * ELSEWHERE IS normalizeItems (restclient.go:698). It runs
        #     fieldmapping.NormalizeResponseBody over EVERY findby item, and its own error
        #     string fixes the ordering beyond doubt: "normalizing findby item %d BEFORE
        #     matching". So isItemMatch sees the moved path, not the original.
        #   * Its docstring names the motivating bug (#145) and it is OUR failure shape:
        #     a findby written against a shape-mismatched key "does not fail, it re-creates
        #     a resource that already exists."
        #   * bodyRelativePath (fieldmapping.go:269) strips a leading `spec.`/`status.` from
        #     inCustomResource, so the destination lands at a BARE path on the item.
        #
        # WHAT IT STILL CANNOT DO -- and this half was also stated wrongly to me: it does
        # NOT write to the CR. The write lands in the item/observed body; isInResource
        # (clienttools.go:204) reads the live CR object, and clienttools.go does not even
        # import fieldmapping. So a mapping can make the RESPONSE agree with the CR; it can
        # never give the CR a path it lacks. Both arms below still have to pass.
        mapped = {}
        for m in (obs.get("fieldMapping") or []):
            if not isinstance(m, dict):
                continue
            src, dst = m.get("inResponse"), m.get("inCustomResource")
            if not src or not dst:
                continue                      # request-direction, or an incomplete pair
            head, _, tail = dst.partition(".")
            mapped[tail if head in ("spec", "status") and tail else dst] = src

        missing = []
        for i in ids:
            if any((r + i) in paths for r in roots):
                continue
            src = mapped.get(i)
            if src is None:
                missing.append(i)
                continue
            # The relocation only fires if its SOURCE is really in the response. A mapping
            # whose source is absent is silently a no-op, which would leave the identifier
            # unresolved while LOOKING configured -- the worst of the three states.
            if not any((r + src) in paths for r in roots):
                errors.append(
                    "%s: identifier %r is mapped from %r by the observe verb's "
                    "fieldMapping, but %r is not in the response schema either, so the "
                    "relocation never fires and the identifier stays unresolved."
                    % (kind, i, src, src))
        if missing:
            offenders[kind] = missing

        # --- THE CR SIDE: the same path, resolved against spec/status instead.
        excluded = set(res.get("excludedSpecFields") or [])
        included = res.get("includedSpecFields")
        asf = set(res.get("additionalStatusFields") or [])
        req_paths, saw_request = set(), False
        for action in ("create", "update", "dispatch"):
            rv = verbs.get(action)
            if not rv:
                continue
            roas = rv.get("oasPath") or spec.get("oasPath") or ""
            rp = roas[len("configmap://"):].split("/") if roas.startswith("configmap://") else []
            if len(rp) != 3 or rp[1] not in cm_by_name or rp[2] not in cm_by_name[rp[1]]:
                errors.append("%s: cannot resolve the %s verb's oasPath %r, so the CR side of "
                              "its identifiers was NOT checked" % (kind, action, roas))
                continue
            try:
                rdoc = json.loads(cm_by_name[rp[1]][rp[2]])
            except ValueError as exc:
                errors.append("%s: the %s verb's document will not parse (%s), so the CR side "
                              "was NOT checked" % (kind, action, exc))
                continue
            rop = ((rdoc.get("paths") or {}).get(rv.get("path")) or {}).get(
                (rv.get("method") or "post").lower())
            if not rop:
                errors.append("%s: the %s verb's %s %s is not in its document, so the CR side "
                              "would have been silently empty"
                              % (kind, action, (rv.get("method") or "?").upper(), rv.get("path")))
                continue
            rb = deref(rdoc, (rop.get("requestBody") or {})) or {}
            content = rb.get("content") or {}
            bs = None
            for ct in ("application/json", "application/json; charset=utf-8", "*/*"):
                if ct in content:
                    bs = (content[ct] or {}).get("schema") or {}
                    break
            if bs is None and content:
                bs = (list(content.values())[0] or {}).get("schema") or {}
            if bs is None:
                errors.append("%s: the %s verb declares no JSON request body, so the CR side "
                              "would have been silently empty" % (kind, action))
                continue
            saw_request = True
            req_paths |= set(walk(rdoc, bs))

        deleg = _delegated_write_verbs(res)
        if deleg:
            cr_delegated[kind] = (sorted(deleg), saw_request)
            # A delegated body is jq that READS the CR; it does not define the CR's spec
            # (that comes from the OAS). So the CR side of a delegated verb is examined by
            # checking the RESTAction really reads each identifier from spec.<identifier>:
            # a RESTAction that looks the server up by `spec.metadata.name` while the
            # declared identifier is something else resolves to null and matches nothing.
            reads, problems = _delegated_bodies(res, ra_idx)
            rd_raw = open(path).read()
            for pr in problems:
                errors.append("%s (%s:%d): %s, so the CR side of this delegated verb was "
                              "NOT examined" % (kind, path, _line_of(
                                  rd_raw, r"^\s+(create|update)ApiRef:"), pr))
            for verb, rpath, _names, raw, code in reads:
                deleg_read += 1
                for i in ids:
                    if not re.search(r"\bspec\." + re.escape(i) + r"(?![\w-])", code):
                        errors.append(
                            "%s (%s:%d): identifier %r is never read as `spec.%s` by the "
                            "delegated %s RESTAction %s, so that verb cannot find the "
                            "resource the CR names. A %sApiRef that matches on a field "
                            "other than the declared identifier resolves to null and sends "
                            "no request."
                            % (kind, path, _line_of(rd_raw, r"^\s+" + verb + r"ApiRef:"),
                               i, i, verb, rpath, verb))

        if saw_request:
            cr_native += 1
        elif not deleg:
            cr_derived += 1
        if saw_request:
            unreachable = []
            for i in ids:
                if i in asf:
                    continue                                   # surfaced into status
                if i not in req_paths:
                    unreachable.append((i, "absent from the request body"))
                elif any(i == e or i.startswith(e + ".") for e in excluded):
                    unreachable.append((i, "removed by excludedSpecFields"))
                elif included is not None and not any(
                        i == x or i.startswith(str(x) + ".") for x in included):
                    unreachable.append((i, "omitted by includedSpecFields"))
            if unreachable:
                cr_offenders[kind] = unreachable
        # saw_request False == a findby-only kind, whose spec oasgen derives from the
        # identifiers themselves. Measured as admissible on a real apiserver; see the
        # docstring. Not reported -- EXCEPT when a write verb is delegated via ApiRef:
        # then the missing body is not "none", it is a RESTAction we cannot read (below).

    for kind, missing in sorted(offenders.items()):
        if kind in IDENTIFIER_NOT_IN_RESPONSE:
            continue
        errors.append(
            "%s: identifier(s) %s are not at the item root of the observe response. A "
            "findby decides whether the resource EXISTS; an identifier it cannot locate "
            "makes the match fail, the check answers 'absent' for a resource that is "
            "present, and a CREATE follows. 30 of 36 definitions use a dotted path "
            "(e.g. metadata.name), so the fix is usually a path rather than a bare key. "
            "If this is genuinely intended, add it to IDENTIFIER_NOT_IN_RESPONSE with the "
            "measured reason." % (kind, missing))
    for kind, items in sorted(cr_offenders.items()):
        if kind in IDENTIFIER_NOT_IN_RESPONSE:
            continue
        errors.append(
            "%s: identifier(s) %s do NOT resolve on the CR side (spec/status). "
            # NOT "resolve in the response but not on the CR side": the two arms are
            # reported independently, and a kind can fail BOTH -- AlertRule does. Asserting
            # the response side resolved would send the reader after the wrong half.
            
            "`identifiers` is one path applied to both sides -- isInResource looks up "
            "`spec.<path>` and `status.<path>` -- so the match fails, findby answers "
            "'absent' for a resource that is present, and a CREATE follows. Put the path in "
            "the request body, stop excluding it, or declare it in additionalStatusFields."
            % (kind, items))

    for kind in sorted(set(IDENTIFIER_NOT_IN_RESPONSE) - set(offenders) - set(cr_offenders)):
        errors.append(
            "%s is listed in IDENTIFIER_NOT_IN_RESPONSE but its identifiers now DO resolve "
            "at the item root (or the kind is gone). Remove the entry -- a stale allowlist "
            "exempts the next kind that breaks, under a comment about a different one."
            % kind)

    cr_unchecked = sum(1 for _, saw in cr_delegated.values() if not saw)
    for kind, (verbs_, saw) in sorted(cr_delegated.items()):
        if not saw:
            errors.append(
                "%s: its only write verb(s) (%s) are delegated via ApiRef and no native "
                "create/update/dispatch body was read, so how its spec is derived is "
                "unmeasured and the CR side of its identifiers was NOT checked. A delegated "
                "body is jq, not an OAS schema; do not read this kind as clean."
                % (kind, "/".join(verbs_)))

    if checked == 0:
        errors.append("verify_identifiers_exist_in_response_schema checked ZERO kinds. "
                      "There were 36 definitions on 2026-11-18, so zero means the walk "
                      "broke rather than that the repository changed.")
    else:
        cr_examined = cr_native + cr_derived
        n_deleg = sum(len(v) for v, _ in cr_delegated.values())
        if cr_examined == 0:
            errors.append("verify_identifiers_resolve_on_both_sides examined the CR side of "
                          "ZERO kinds, so its 'both sides' claim is void.")
        print("Identifiers, response side: %d kind(s) examined. CR side: %d examined "
              "(%d from a native write body, %d findby-only with spec derived from the "
              "identifiers), %d NOT examined (delegated with no native body). Delegated "
              "verbs: %d on %d kind(s), %d RESTAction body(ies) read for the identifier, "
              "%d unreadable (%d kind(s) allowlisted with a measured reason)"
              % (checked, cr_examined, cr_native, cr_derived, cr_unchecked,
                 n_deleg, len(cr_delegated), deleg_read, n_deleg - deleg_read,
                 len(IDENTIFIER_NOT_IN_RESPONSE)))


def find_helm():
    return shutil.which("helm") or next(
        (p for p in ("/root/go/bin/helm", os.path.expanduser("~/go/bin/helm"))
         if os.path.isfile(p)), None)


def validate_composition_generated(errors):
    """The chart's _generated.tpl must match what gen_composition.py would write.

    Everything else generated in this repo is checked for staleness by CI
    regenerating and diffing; the chart's partial was not, which is half of why a
    chart that no cluster would accept shipped twice. The other half -- that the
    chart's own templates may still be wrong -- is only catchable against real CRDs,
    and that gate lives in the smoke job.
    """
    r = subprocess.run([sys.executable, os.path.join("scripts", "gen_composition.py"),
                        "--check"], capture_output=True, text=True)
    if r.returncode != 0:
        errors.append((r.stderr or r.stdout).strip() or
                      "gen_composition.py --check failed")


# REPOSITORY.md R2: the shipped chart is at `chart/`, a config chart would be at
# `config-chart/`, and there is no other shipped chart. So this is an explicit list of
# known paths rather than a glob: a glob answers "what is there", and what this gate
# needs to know is "is what must be there, there".
SHIPPED_CHARTS = ("chart", "config-chart")

# Values `chart` must never default, and must not list in values.yaml either (Krateo drops
# `required` for a listed key, also an empty one): the project, the region billable resources land in, a network range
# that can overlap one the user already has, and the name the resources are found by.
NO_DEFAULT_VALUES = (("projectId",), ("location",), ("name",), ("subnet", "cidr"))


def _check_no_defaults(helm, work, ci_values, errors):
    """Each NO_DEFAULT_VALUES path, left unset on its own, must be refused by the schema.

    One path at a time: with both unset, one refusal would hide the other going missing.
    """
    with open(os.path.join(work, "values.yaml")) as fh:
        defaults = yaml.safe_load(fh) or {}
    given = {}
    for f in ci_values:
        with open(f) as fh:
            given.update(yaml.safe_load(fh) or {})
    for path in NO_DEFAULT_VALUES:
        dotted = ".".join(path)
        node = defaults
        for seg in path[:-1]:
            node = node.get(seg) or {}
        if path[-1] in node:
            errors.append(f"chart/values.yaml lists `{dotted}` ({node[path[-1]]!r}); it must have no default")
            continue
        values = copy.deepcopy(given)
        parent = values
        for seg in path[:-1]:
            parent = parent.get(seg) or {}
        if path[-1] not in parent:
            errors.append(f"chart/ci/*-values.yaml does not set `{dotted}`, which has no default, "
                          "so CI and the release image gate cannot render the chart")
            continue
        del parent[path[-1]]
        partial = os.path.join(os.path.dirname(work), "without-" + dotted + ".yaml")
        with open(partial, "w") as fh:
            yaml.safe_dump(values, fh)
        r = subprocess.run([helm, "template", "validate", work, "-f", partial],
                           capture_output=True, text=True)
        # rc alone is not enough: any other render error would also be non-zero.
        if r.returncode == 0 or path[-1] not in r.stderr:
            errors.append(f"chart renders with `{dotted}` unset, or fails without naming it "
                          f"(rc={r.returncode}): {r.stderr.strip()[:400]}")


def _check_text_fields(chart_dir, errors):
    """Text fields are checked and quoted: every value a template writes is quoted, goes
    through `aruba.yaml`, or is a boolean by its schema, and `name` and `namespace` have a pattern."""
    with open(os.path.join(chart_dir, "values.schema.json")) as fh:
        schema = json.load(fh)
    for field in ("name", "namespace"):
        if not schema["properties"][field].get("pattern"):
            errors.append(f"{chart_dir}/values.schema.json: `{field}` has no pattern")
    seen = 0
    for path in sorted(glob.glob(os.path.join(chart_dir, "templates", "*"))):
        with open(path) as fh:
            text = re.sub(r"\{\{-?/\*.*?\*/-?\}\}", "", fh.read(), flags=re.S)
        for expr in re.findall(r"\{\{-?\s*(.*?)\s*-?\}\}", text, flags=re.S):
            # `include` passes values on; the helper that writes them is checked itself.
            if ".Values" not in expr or re.match(r"(include|range|if|with|else|\$\w+\s*:?=)\b", expr):
                continue
            seen += 1
            if re.search(r'\|\s*quote$|\|\s*include "aruba\.yaml"\s*\|\s*nindent \d+$', expr):
                continue
            node = schema
            for seg in re.sub(r"^\$?\.Values\.", "", expr).split("."):
                node = (node.get("properties") or {}).get(seg) or {}
            if node.get("type") != "boolean":
                errors.append(f"{path}: `{expr}` is written without `| quote` or `aruba.yaml`")
    if not seen:
        errors.append(f"{chart_dir}/templates: no value found, so nothing was checked")


def validate_charts(errors):
    """helm lint + helm template each shipped chart; render must be valid YAML."""
    chart_dirs = [d for d in SHIPPED_CHARTS if os.path.isfile(os.path.join(d, "Chart.yaml"))]
    if not chart_dirs:
        # NOT `return 0`. It used to be, with a `compositions/**/Chart.yaml` glob, and that
        # pairing is how this gate disarms itself: move the chart and the glob matches
        # nothing, so helm lint and helm template stop running AND the validator still
        # exits 0, reporting "0 chart(s)" in a summary line nobody reads on a green build.
        # Measured on this branch's first two commits before it was changed.
        #
        # `chart/Chart.yaml` is not optional here -- it is what R2 requires and what the
        # release packages -- so its absence is a failure, not an empty set.
        errors.append(
            "no shipped chart found: expected chart/Chart.yaml (REPOSITORY.md R2). "
            "If the chart moved, this gate and .github/workflows/validate.yaml's "
            "render-against-the-CRDs loop both need the new path -- neither follows it.")
        return 0
    for chart_dir in chart_dirs + ["tests/compositions/no-create-rollup"]:
        _check_text_fields(chart_dir, errors)
    helm = find_helm()
    if not helm:
        print("WARNING: helm not found (PATH or ~/go/bin) - skipping chart lint/template.")
        print("         install with: go install helm.sh/helm/v3/cmd/helm@latest")
        return 0
    for d in chart_dirs:
        # The chart carries `version: CHART_VERSION` AND `appVersion: CHART_VERSION`,
        # placeholders the release workflow substitutes with the git tag. helm rejects an
        # invalid SemVer in `version`, so lint/template a COPY with a stand-in rather than
        # skipping validation or carrying a throwaway version in git.
        #
        # THE SUBSTITUTION IS GLOBAL, AND THAT IS THE WHOLE POINT. It used to be
        #     re.sub(r"^version:\s*CHART_VERSION\s*$", "version: 0.0.0", txt, flags=re.M)
        # anchored to `version:`, while its comment claimed it did "exactly what the release
        # does". The release does `sed "s/CHART_VERSION/${CHART_VERSION}/g"` -- globally. So
        # the moment `appVersion` became a placeholder too, the anchored form would have left
        # `appVersion: CHART_VERSION` literal in the linted copy, and **helm accepts that
        # without a word**: `version` must be SemVer, `appVersion` is a free string. The lint
        # would pass on a chart no release would ever produce.
        #
        # This is REPOSITORY.md R4's named hazard, quoted because it predicted this exactly:
        # "Every step that stamps the placeholder substitutes it globally: a substitution
        # anchored to `version:` silently leaves `appVersion` as the literal placeholder, and
        # helm accepts that without a word."
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, os.path.basename(d))
            shutil.copytree(d, work)
            cf = os.path.join(work, "Chart.yaml")
            txt = open(cf).read()
            open(cf, "w").write(txt.replace("CHART_VERSION", "0.0.0").replace("SOURCE_REF", "0.0.0"))

            # The chart has no default region or CIDR, so it is rendered with the values it
            # ships for CI -- the same files the release path's image gate passes.
            ci_values = sorted(glob.glob(os.path.join(work, "ci", "*-values.yaml")))
            vals = [a for f in ci_values for a in ("-f", f)]
            if d == "chart":
                _check_no_defaults(helm, work, ci_values, errors)

            lint = subprocess.run([helm, "lint", work, *vals], capture_output=True, text=True)
            if lint.returncode != 0:
                errors.append(f"helm lint failed for {d}:\n{lint.stdout}{lint.stderr}")
                continue
            tmpl = subprocess.run([helm, "template", "validate", work, *vals], capture_output=True, text=True)
            if tmpl.returncode != 0:
                errors.append(f"helm template failed for {d}:\n{tmpl.stderr}")
                continue
            try:
                docs = [x for x in yaml.safe_load_all(tmpl.stdout) if x]
            except Exception as e:
                errors.append(f"{d}: rendered output is not valid YAML: {e}")
                continue
            if not docs:
                errors.append(f"{d}: helm template rendered no resources")
    return len(chart_dirs)



def _deref(doc, node, seen=None):
    seen = seen or set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return None
        seen.add(ref)
        cur = doc
        for seg in ref[2:].split("/"):
            if not isinstance(cur, dict) or seg not in cur:
                return None
            cur = cur[seg]
        node = cur
    return node

def _props_of(doc, schema):
    schema = _deref(doc, schema)
    if not isinstance(schema, dict):
        return {}
    out = dict(schema.get("properties") or {})
    for sub in schema.get("allOf") or []:
        sub = _deref(doc, sub)
        if isinstance(sub, dict):
            out.update(sub.get("properties") or {})
    return out


def _load_configmap_docs():
    """{configmap name: {key: parsed OpenAPI document}} for every JSON document."""
    out = {}
    for f in sorted(glob.glob("configmaps/*.yaml")):
        cm = yaml.safe_load(open(f))
        name = ((cm or {}).get("metadata") or {}).get("name")
        if not name:
            continue
        for key, raw in (cm.get("data") or {}).items():
            try:
                out.setdefault(name, {})[key] = json.loads(raw)
            except Exception:                                     # noqa: BLE001
                pass
    return out


def verify_status_fields_exist_in_response_schema(errors):
    """Every additionalStatusFields path must exist in the verb's RESPONSE schema.

    A status field's type resolves from the get (or findby) response schema, so a path
    absent from that schema can never be populated by any reconcile. It is inert by
    construction, and nothing at runtime says so: the CRD gains the property, the
    resource goes Ready, and the field stays empty forever. A count of Ready resources
    cannot see it. Reported by keycloak-provider-kog on 2026-11-08, from their own
    catalogue, and checked here against ours: 88 declarations across 33 kinds, all
    present. This gate keeps it that way for the next definition.

    UNRESOLVED IS NOT ABSENT. Every failure to find a document, verb, path or response
    schema is its own error naming the stage, never a missing-field report. That pair --
    "I could not look" read as "it is not there" -- is the single error class that cost
    this repository the most during the 0.54.x campaign.
    """
    cm_by_name = {}
    for f in sorted(glob.glob("configmaps/*.yaml")):
        cm = yaml.safe_load(open(f))
        if cm and (cm.get("metadata") or {}).get("name"):
            cm_by_name[cm["metadata"]["name"]] = cm.get("data") or {}

    deref, props_of = _deref, _props_of

    examined = 0
    for path in sorted(glob.glob("restdefinitions/**/*.yaml", recursive=True)):
        d = yaml.safe_load(open(path))
        if not d or d.get("kind") != "RestDefinition":
            continue
        res = (d.get("spec") or {}).get("resource") or {}
        fields = res.get("additionalStatusFields") or []
        if not fields:
            continue
        kind = res.get("kind", path)
        oas = (d.get("spec") or {}).get("oasPath") or ""
        parts = oas[len("configmap://"):].split("/") if oas.startswith("configmap://") else []
        if len(parts) != 3:
            errors.append("%s: cannot parse oasPath %r, so its status fields were NOT "
                          "checked" % (kind, oas))
            continue
        data = cm_by_name.get(parts[1])
        if data is None or parts[2] not in data:
            errors.append("%s: no ConfigMap %r with key %r, so its status fields were "
                          "NOT checked" % (kind, parts[1], parts[2]))
            continue
        try:
            doc = json.loads(data[parts[2]])
        except Exception as exc:                                  # noqa: BLE001
            errors.append("%s: %s is not JSON (%s), so its status fields were NOT "
                          "checked" % (kind, parts[2], exc))
            continue
        verbs = {v.get("action"): v for v in (res.get("verbsDescription") or [])}
        verb = verbs.get("get") or verbs.get("findby")
        if not verb:
            errors.append("%s: declares additionalStatusFields but no get or findby "
                          "verb, so nothing can populate them" % kind)
            continue
        which = "get" if "get" in verbs else "findby"
        op = ((doc.get("paths") or {}).get(verb.get("path")) or {}).get(
            (verb.get("method") or "get").lower())
        if not op:
            errors.append("%s: %s %s is absent from %s, so its status fields were NOT "
                          "checked" % (kind, verb.get("method"), verb.get("path"),
                                       parts[2]))
            continue
        schema = None
        for code in ("200", "201", "default"):
            resp = deref(doc, (op.get("responses") or {}).get(code))
            if not isinstance(resp, dict):
                continue
            for ctype in ("application/json", "text/json", "text/plain"):
                cand = (resp.get("content") or {}).get(ctype, {}).get("schema")
                if cand:
                    schema = cand
                    break
            if schema:
                break
        if schema is None:
            errors.append("%s: the %s verb declares no JSON response schema, so its "
                          "status fields were NOT checked" % (kind, which))
            continue
        for field in fields:
            node, failed = schema, None
            for i, seg in enumerate(field.split(".")):
                available = props_of(doc, node)
                if seg not in available:
                    failed = ".".join(field.split(".")[:i + 1])
                    break
                node = available[seg]
            examined += 1
            if failed:
                errors.append(
                    "%s: additionalStatusFields %r is absent from the %s response "
                    "schema (first missing segment %r). It can never be populated: the "
                    "CRD gains the property, the resource goes Ready, and the field "
                    "stays empty. Declare it on the response schema or drop it."
                    % (kind, field, which, failed))
    if examined == 0:
        errors.append("verify_status_fields_exist_in_response_schema examined ZERO "
                      "field declarations. 33 kinds declared 88 of them on 2026-11-08, "
                      "so zero means the walk broke, not that the repository changed.")
    else:
        print("Checked %d additionalStatusFields declaration(s) against their response "
              "schema" % examined)

def verify_create_absence_is_declared(errors):
    """A definition that cannot create must be an EXPLICIT exception, not a surprise.

    oasgen-provider#624: when the create builder finds no create action, rest-dynamic-
    controller logs `API action create not found` and then `return nil` -- which the
    runtime records as a SUCCESSFUL create. The external resource does not exist and
    never will; there is no condition and no status field saying so, only a log line,
    once per poll. A CR of such a kind reports a healthy reconcile forever.

    Both of ours are legitimate -- Aruba publishes no POST for either -- so this does not
    forbid the shape. It forbids acquiring it by ACCIDENT: a future regeneration that
    drops a create verb, or a new document without a POST, fails here rather than
    shipping a kind that silently cannot converge.

    THE PREDICATE IS NOT "no create verb". The maintainer traced three escapes that each
    return before the create builder is reached, so a kind is exposed only if it has NONE
    of them, and all three are checked here:

        exposed := no verb with action == "create"
               AND no createApiRef
               AND no verb with action == "dispatch"

    `dispatch` is an ordinary value of the action enum (types.go:551), so it needs no
    extra parsing -- it is in the same field as every other verb. A dispatch cannot be
    half-declared either: a CEL rule at admission requires correlation, because a
    dispatch that cannot be correlated would re-fire every reconcile while reporting
    Ready, and `createDispatch` refuses to fire without one regardless.

    Measured on this corpus: no `createApiRef` at all, no `dispatch` at all, and one
    `updateApiRef` plus one `deleteApiRef` on a single kind that declares a real create
    (CloudServer, whose update and delete go to Snowplow RESTActions). So all three
    escapes are inert here today -- which is exactly why the check must encode them
    anyway, since the first kind to use one would otherwise be reported as exposed when
    the code path never reaches it.

    The allowlist is self-checking in both directions. An unlisted kind that cannot create
    is an error, AND a listed kind that CAN create is an error -- a stale exemption is how
    a guard quietly stops guarding, and it would exempt the next kind to lose its create
    verb under a comment about a different resource.
    """
    # kind -> why it legitimately cannot create
    NO_CREATE_BY_DESIGN = {
        "LoadBalancer": "network-provider.json publishes no POST for loadBalancers; the "
                        "kind is observe-only (findby + get) with no write verb at all",
        "AiKey":        "profile-provider.json publishes no POST for aiKeys; keys are "
                        "created out of band and this kind adopts, updates and deletes",
    }

    lacking, having = {}, set()
    parsed = 0
    for f in sorted(glob.glob("restdefinitions/*/*.yaml")):
        try:
            d = yaml.safe_load(open(f)) or {}
        except Exception as e:
            errors.append("%s: cannot parse, so its verbs were NOT checked (%s)" % (f, e))
            continue
        if d.get("kind") != "RestDefinition":
            continue
        parsed += 1
        res = (d.get("spec") or {}).get("resource") or {}
        kind = res.get("kind") or f
        acts = {str(v.get("action", "")).lower()
                for v in (res.get("verbsDescription") or [])}
        # Either escape means the create builder is never reached, so the silent-success
        # path cannot fire: createApiRef delegates creation, and a dispatch verb returns
        # earlier still. Both count as having a create.
        # The KEY is looked up (not a substring of the dump): the word in an annotation
        # value, or `createApiRef: null`, is not a declaration.
        if acts & {"create", "dispatch"} or "create" in _delegated_write_verbs(res):
            having.add(kind)
        else:
            lacking[kind] = (f, sorted(acts))

    for kind, (f, acts) in sorted(lacking.items()):
        if kind not in NO_CREATE_BY_DESIGN:
            errors.append(
                "%s (%s) cannot create -- no create verb, no createApiRef and no "
                "dispatch verb -- and is not in NO_CREATE_BY_DESIGN. Per "
                "oasgen-provider#624 a CR of this kind reports a SUCCESSFUL create "
                "forever while nothing is created, with no condition saying so. Verbs "
                "found: %s. If the vendor genuinely publishes no POST, add it to the "
                "allowlist with the reason." % (kind, f, acts))

    for kind in sorted(set(NO_CREATE_BY_DESIGN) - set(lacking)):
        if kind in having:
            errors.append(
                "%s is listed in NO_CREATE_BY_DESIGN but CAN now create (a create verb "
                "or a createApiRef). Remove the exemption -- a stale entry exempts the "
                "next kind that loses its create verb under a comment about a different "
                "resource." % kind)
        else:
            errors.append(
                "%s is listed in NO_CREATE_BY_DESIGN but no definition of that kind was "
                "found at all. Remove the entry or fix the name; an allowlist is a guard "
                "only while every entry still applies." % kind)

    if parsed == 0:
        errors.append("verify_create_absence_is_declared parsed ZERO RestDefinitions. "
                      "There were 36 on 2026-11-12, so zero means the walk broke rather "
                      "than that the repository changed.")
    else:
        print("Checked `create` reachability across %d RestDefinitions "
              "(%d exempt by design; createApiRef and dispatch count as create)"
              % (parsed, len(lacking)))


def verify_findby_query_params_cannot_exclude_target(errors):
    """A findby query parameter must not name a field a write body can change.

    oasgen-provider#1090: a findby query parameter whose name matches a spec field is
    sent as a list FILTER carrying that field's value. If the field is also user-mutable
    the filter can disagree with the target's CURRENT state and exclude the very
    resource being looked for. findby then reports not-found, the controller takes the
    create path, and a DUPLICATE BILLABLE resource appears. The upstream test: a findby
    query parameter is safe to declare only when its value cannot disagree with the
    target's current state.

    A shared name alone is NOT a defect. The static signal for "can change" used here is
    that the name is a property of the `create` or `update` verb's request body, at ANY
    depth (properties and array items, allOf flattened, $ref cycles guarded by a seen
    set). A shared name on a field in no write body is safe and is not reported. The walk
    is unbounded on purpose: the one known instance sits at depth 2
    (alertInfo.serviceTypology), and a one-level walk over the same corpus returns a
    tidy, well-denominated, wrong zero (410 spec fields / 0 hits at depth 1, 536 / 1 at
    depth 2, 569 / 1 from depth 3 on). Top-level names in excludedSpecFields are not
    spec fields and are skipped.

    The OpenAPI document for each verb is found by WHICH configmap document contains
    that path+method, asserting exactly one: file names under openapi/ do not match the
    configmap keys, and compute has two candidate documents.

    UNRESOLVED IS NOT ABSENT. A missing document, an ambiguous document, a missing verb
    or a body schema that does not resolve is its own error naming the stage, never a
    "no defect" result.

    THE LOCAL REMEDY is to hold the parameter out of both places a user can set it: list
    it in excludedSpecFields AND leave it out of configurationFields. Then nothing can give
    it a value. Such a parameter is counted as held out, not as a hit; one half alone is
    still a hit. AlertRule's serviceTypology was the one instance (#203).

    An instance with no remedy would go into KNOWN_FINDBY_FILTER_HAZARD, which is REPORTED,
    not failed. A kind NOT in the list fails the build, and a listed kind that no longer
    hits is an error (a stale exemption stops guarding).

    What it cannot see: a write that changes the field through a path other than the
    create/update body (e.g. a dedicated sub-resource verb); oneOf/anyOf body branches
    (only properties and allOf are flattened, as in the status-field check); and whether
    oasgen actually maps the shared name at runtime. It is a static over-approximation of
    "can disagree", not a proof that the filter is sent.
    """
    KNOWN_FINDBY_FILTER_HAZARD = {}
    docs = _load_configmap_docs()
    all_docs = [(n, k, d) for n, kd in sorted(docs.items()) for k, d in sorted(kd.items())]
    if not all_docs:
        errors.append("verify_findby_query_params_cannot_exclude_target loaded ZERO "
                      "OpenAPI documents from configmaps/, so nothing was checked.")
        return

    def find_doc(kind, verb):
        path, method = verb.get("path"), (verb.get("method") or "get").lower()
        hits = [(n, k, d) for n, k, d in all_docs
                if method in ((d.get("paths") or {}).get(path) or {})]
        if len(hits) != 1:
            errors.append("%s: %s %s matches %d configmap documents (%s), expected "
                          "exactly 1, so its findby hazard was NOT checked"
                          % (kind, method.upper(), path, len(hits),
                             ", ".join("%s/%s" % (n, k) for n, k, _ in hits) or "none"))
            return None
        d = hits[0][2]
        return d, d["paths"][path], d["paths"][path][method]

    def query_params(doc, item, op):
        out = {}
        for p in (item.get("parameters") or []) + (op.get("parameters") or []):
            p = _deref(doc, p)
            if isinstance(p, dict) and p.get("in") == "query" and p.get("name"):
                out[p["name"]] = p
        return out

    def body_names(doc, schema, seen, depth=0, acc=None):
        """All property names reachable from schema, at any depth, with the depth."""
        acc = {} if acc is None else acc
        node = _deref(doc, schema)
        if not isinstance(node, dict):
            return acc
        key = id(node)
        if key in seen:
            return acc
        seen = seen | {key}
        for name, sub in _props_of(doc, node).items():
            acc.setdefault(name, depth + 1)
            body_names(doc, sub, seen, depth + 1, acc)
        body_names(doc, node.get("items"), seen, depth, acc)
        for sub in node.get("allOf") or []:
            body_names(doc, sub, seen, depth, acc)
        return acc

    def write_body_names(kind, verb):
        found = find_doc(kind, verb)
        if not found:
            return None
        doc, _, op = found
        rb = _deref(doc, op.get("requestBody"))
        if not isinstance(rb, dict):
            return {}                      # a write verb with no body is a real "none"
        schema = None
        for ctype, c in (rb.get("content") or {}).items():
            if (c or {}).get("schema"):
                schema = c["schema"]
                break
        if schema is None:
            errors.append("%s: %s %s declares a requestBody with no schema, so its "
                          "write fields were NOT checked"
                          % (kind, verb.get("method"), verb.get("path")))
            return None
        return body_names(doc, schema, frozenset())

    examined_params, held_total, kinds, hits = 0, 0, 0, {}
    delegated_unread = []  # (kind, path, problem): a delegated body that could not be read
    native_read = delegated_read = 0   # write bodies examined, by route
    no_findby = 0
    ra_idx = _restaction_index()
    for path in sorted(glob.glob("restdefinitions/**/*.yaml", recursive=True)):
        d = yaml.safe_load(open(path))
        if not d or d.get("kind") != "RestDefinition":
            continue
        res = (d.get("spec") or {}).get("resource") or {}
        kind = res.get("kind", path)
        verbs = {v.get("action"): v for v in (res.get("verbsDescription") or [])}
        fb = verbs.get("findby")
        if not fb:
            no_findby += 1
            continue
        found = find_doc(kind, fb)
        if not found:
            continue
        kinds += 1
        qp = query_params(found[0], found[1], found[2])
        examined_params += len(qp)
        excluded = set(res.get("excludedSpecFields") or [])
        # Settable on findby through the Configuration. Held out = in neither place.
        settable = {(f.get("fromOpenAPI") or {}).get("name")
                    for f in res.get("configurationFields") or []
                    if {"*", "findby"} & set((f.get("fromRestDefinition") or {}).get("actions") or [])}
        held_out = {q for q in qp if q in excluded and q not in settable}
        held_total += len(held_out)
        for action in ("create", "update"):
            if action not in verbs:
                continue
            names = write_body_names(kind, verbs[action])
            if names is None:
                continue
            native_read += 1
            for q in sorted(set(qp) - held_out):
                if q in names and not (names[q] == 1 and q in excluded):
                    hits.setdefault(kind, []).append((q, action, names[q], path))
        # The delegated bodies: static keys of each RESTAction stage payload. A top-level
        # key that is also in excludedSpecFields is not a spec field, as for native bodies.
        reads, problems = _delegated_bodies(res, ra_idx)
        delegated_unread.extend((kind, path, pr) for pr in problems)
        for verb, rpath, names, raw, _code in reads:
            delegated_read += 1
            for q in sorted(set(qp) - held_out):
                if q in names and not (names[q] == 1 and q in excluded):
                    line = _line_of(raw, r"[{,]\s*\"?" + re.escape(q) + r"\"?\s*:")
                    hits.setdefault(kind, []).append(
                        (q, verb + " (delegated, %s:%d)" % (rpath, line), names[q], path))

    for kind, items in sorted(hits.items()):
        detail = "; ".join("query parameter %r is a depth-%d property of the %s body"
                           % (q, dep, act) for q, act, dep, _ in items)
        if kind in KNOWN_FINDBY_FILTER_HAZARD:
            print("WARNING (known, reported not failed): %s: %s. %s"
                  % (kind, detail, KNOWN_FINDBY_FILTER_HAZARD[kind]))
        else:
            errors.append(
                "%s (%s): the findby query parameter(s) share a name with a field a write "
                "body can change -- %s. oasgen-provider#1090: that parameter is sent as a "
                "list filter, can exclude the resource being looked for, findby reports "
                "not-found and the controller CREATES A DUPLICATE billable resource. "
                "Hold it out: list it in excludedSpecFields and leave it out of "
                "configurationFields (VIEW_NARROWING_FINDBY_QUERY in "
                "generate_restdefinitions.py does both)."
                % (kind, items[0][3], detail))
    for kind, kpath, pr in delegated_unread:
        errors.append("%s (%s): %s, so a findby query parameter colliding with that write "
                      "body would NOT be seen." % (kind, kpath, pr))
    for kind in sorted(set(KNOWN_FINDBY_FILTER_HAZARD) - set(hits)):
        errors.append("%s is listed in KNOWN_FINDBY_FILTER_HAZARD but no longer hits (or "
                      "was not examined). Remove the entry; a stale exemption exempts the "
                      "next defect under a comment about a different resource." % kind)

    if examined_params == 0 or kinds == 0:
        errors.append("verify_findby_query_params_cannot_exclude_target examined ZERO "
                      "findby query parameters. There were 36 kinds on 2026-12-06, so "
                      "zero means the walk broke, not that the repository changed.")
    else:
        print("Examined %d findby query parameter(s) (%d held out) across %d kind(s) (%d definition(s) "
              "have no findby): %d write body(ies) read from the OAS, %d delegated body(ies) "
              "read from a RESTAction payload, %d delegated body(ies) unreadable; %d kind(s) "
              "with a write-body collision (%d known)"
              % (examined_params, held_total, kinds, no_findby, native_read, delegated_read,
                 len(delegated_unread), len(hits),
                 len(set(hits) & set(KNOWN_FINDBY_FILTER_HAZARD))))


def _assert_guard_findings(src, fname):
    """Classify one Python source by AST. Returns (assert_linenos, guard_call_linenos).

    A guard is a CALL (bare name or attribute, e.g. `ac._refuse_under_optimize(..)`) whose
    callable is named `_refuse_under_optimize`. A `def` alone is not a guard. Comments,
    docstrings and strings that mention assert are not ast.Assert nodes, so they never count.

    LIMIT, stated rather than hidden: this is a FILE-level rule. It proves a guard call exists
    somewhere in the file; it does not prove the call is reachable on the path an assert sits
    on. An assert in function B guarded only by a call inside function A passes. Telling the
    two apart needs call-graph reachability, which is deliberately not attempted here."""
    tree = ast.parse(src, filename=fname)
    asserts, guards = [], []
    for n in ast.walk(tree):
        if isinstance(n, ast.Assert):
            asserts.append(n.lineno)
        elif isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if name == "_refuse_under_optimize":
                guards.append(n.lineno)
    return sorted(asserts), sorted(guards)


_ASSERT_GUARD_CANARIES = (
    # (label, source, expect_flagged)
    ("assert, no guard", "def f():\n    assert 1\n", True),
    ("assert, guard defined but never called",
     "def _refuse_under_optimize():\n    pass\n\ndef f():\n    assert 1\n", True),
    ("assert, guard called", "def _refuse_under_optimize():\n    pass\n"
     "_refuse_under_optimize()\nassert 1\n", False),
    ("assert, guard called via attribute", "ac._refuse_under_optimize('x')\nassert 1\n", False),
    ("commented-out assert", "# assert x\nx = 1\n", False),
    ("assert in docstring", '"""assert x is the control"""\nx = 1\n', False),
    ("assert in string literal", "s = 'assert x'\n", False),
)


def verify_asserts_have_optimize_guard(errors):
    """`python -O` strips every `assert`, so a check whose verdict rests on one passes
    vacuously under -O. Every Python file in the repository that contains an ast.Assert must
    also CALL `_refuse_under_optimize` (#205 blind spot 7). Classification is by AST."""
    for label, src, want in _ASSERT_GUARD_CANARIES:
        a, g = _assert_guard_findings(src, "<canary>")
        got = bool(a) and not g
        if got != want:
            errors.append("verify_asserts_have_optimize_guard canary %r: flagged=%s, expected "
                          "%s -- the classifier is broken, its verdicts below mean nothing"
                          % (label, got, want))
            return
    scanned = with_asserts = guarded = 0
    for dirpath, dirnames, filenames in os.walk("."):
        dirnames[:] = sorted(d for d in dirnames
                             if not d.startswith(".") and d not in ("node_modules", "__pycache__"))
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            path = os.path.normpath(os.path.join(dirpath, fn))
            try:
                a, g = _assert_guard_findings(open(path, encoding="utf-8").read(), path)
            except (SyntaxError, UnicodeDecodeError) as e:
                errors.append("%s: cannot be parsed for the assert/-O check: %s" % (path, e))
                continue
            scanned += 1
            if a:
                with_asserts += 1
                if g:
                    guarded += 1
                else:
                    errors.append(
                        "%s:%d: `assert` with no `_refuse_under_optimize()` call in the file. "
                        "python -O strips asserts, so this check would pass having verified "
                        "nothing (%d assert(s), first at line %d). Define the guard as in "
                        "scripts/validate.py and call it before the asserts run."
                        % (path, a[0], len(a), a[0]))
    if scanned == 0:
        errors.append("verify_asserts_have_optimize_guard scanned ZERO Python files; the walk "
                      "broke, the repository did not become empty.")
    else:
        print("Assert/-O guard: scanned %d Python file(s); %d contain assert; %d of those "
              "call _refuse_under_optimize" % (scanned, with_asserts, guarded))


if __name__ == "__main__":
    main()