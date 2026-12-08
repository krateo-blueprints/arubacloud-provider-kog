#!/usr/bin/env python3
"""Stage 1: kind + oasgen at the CI-pinned version + the AlertRule ConfigMap and RestDefinition.

usage: up.py <repo> [--cluster NAME]      (default cluster: kog-stub-harness)
A failure after the cluster exists deletes it again (harness.teardown_guard); a SUCCESSFUL up
leaves it for run.py, which is why `kind delete cluster --name NAME` is still yours to run.
"""
import os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
CL, argv = harness.take_cluster(sys.argv[1:], "kog-stub-harness")
if len(argv) != 1:
    sys.exit(__doc__)
REPO = argv[0]
OASGEN, NODE = harness.read_pins_from_repo(REPO)     # VOIDs on a pin it cannot read
print(f"pins: OASGEN_VERSION={OASGEN} KIND_NODE_IMAGE={NODE} cluster={CL}", flush=True)
def run(*a):
    print("+", " ".join(a), flush=True); subprocess.run(a, check=True)
ctx = f"kind-{CL}"
K = ["kubectl", "--context", ctx]
harness.create_cluster(CL, NODE)           # refuses a name that is taken
with harness.teardown_guard(CL):           # from here the cluster is ours: any failure deletes it
    run("helm", "--kube-context", ctx, "install", "oasgen-provider-crds", "oci://ghcr.io/krateo-platformops/charts/oasgen-provider-crds", "--version", OASGEN, "--namespace", "krateo-system", "--create-namespace", "--wait")
    run("helm", "--kube-context", ctx, "install", "oasgen-provider", "oci://ghcr.io/krateo-platformops/charts/oasgen-provider", "--version", OASGEN, "--namespace", "krateo-system", "--wait", "--timeout", "5m")
    run(*K, "apply", "-n", "krateo-system", "-f", f"{REPO}/configmaps/metering-openapi.yaml")
    run(*K, "apply", "-n", "krateo-system", "-f", f"{REPO}/restdefinitions/metering/alertrule.yaml")
