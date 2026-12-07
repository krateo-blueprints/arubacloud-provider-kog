#!/usr/bin/env python3
"""Stage 1: kind + oasgen at the CI-pinned version + the AlertRule ConfigMap and RestDefinition."""
import subprocess, sys, re
REPO = sys.argv[1]
CL = "kog-stub-harness"
wf = open(f"{REPO}/.github/workflows/validate.yaml").read()
def pin(k):
    return re.search(rf'^\s*{k}:\s*"?([^"\n]+)"?\s*$', wf, re.M).group(1)
OASGEN = pin("OASGEN_VERSION"); NODE = pin("KIND_NODE_IMAGE")
def run(*a):
    print("+", " ".join(a), flush=True); subprocess.run(a, check=True)
run("kind", "create", "cluster", "--name", CL, "--image", NODE, "--wait", "120s")
ctx = f"kind-{CL}"
K = ["kubectl", "--context", ctx]
run("helm", "--kube-context", ctx, "install", "oasgen-provider-crds", "oci://ghcr.io/krateo-platformops/charts/oasgen-provider-crds", "--version", OASGEN, "--namespace", "krateo-system", "--create-namespace", "--wait")
run("helm", "--kube-context", ctx, "install", "oasgen-provider", "oci://ghcr.io/krateo-platformops/charts/oasgen-provider", "--version", OASGEN, "--namespace", "krateo-system", "--wait", "--timeout", "5m")
run(*K, "apply", "-n", "krateo-system", "-f", f"{REPO}/configmaps/metering-openapi.yaml")
run(*K, "apply", "-n", "krateo-system", "-f", f"{REPO}/restdefinitions/metering/alertrule.yaml")
