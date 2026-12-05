---
type: Runbook
title: Credential window runbook
description: One ordered sequence for a single Aruba credential window, so the probe, the Registry chain and the hardened GA chains all land in it.
tags: [aruba, kog, ga, runbook, credential]
timestamp: 2026-12-05T00:00:00Z
---

# Credential window runbook

Three things need the same Aruba credential, and the window is the scarce resource:

1. **The path-B probe** (`scripts/path_b_probe.py`): one raw GET body per runnable kind, diffed against the declared shape. This is the open question blocking the pin move to 1.8.2. The census measured the OAS *declaration*; 1.8.2 decides coverage by what the vendor actually *sends* (Aruba returns `nodecidr` for a declared `nodeCidr`). It needs a short window, not a full chain.
2. **Registry**: fix-complete. `tests/ga/chains/registry.yaml` line 116 sends the legal `size: Small`. One live chain run makes it the 29th GA kind.
3. **The GA chains** (`scripts/ga_chain.py`): never yet run with the hardening from PRs #169, #170, #171 and #173.

**Governing principle: every check that needs no credential is green BEFORE the window opens.** Anything verifiable offline that is discovered inside the window is waste. Inside the window, steps are ordered cheapest-failure-first: seconds, then minutes, then tens of minutes.

> [!IMPORTANT]
> **Never write the project id, a token or any secret into this file, a commit, a kept log, or a command line.** This runbook uses `${ARUBA_PROJECT}` throughout. Keep the value in a file **outside the repo** (for example `~/.aruba-window.env`, mode 600) and `source` it. The repo's `.gitignore` covers only `__pycache__/` and `*.pyc`, so a file inside the worktree is not protected.

Run every block below in **bash** (`bash -l`), not zsh: the loops rely on bash word splitting and `PIPESTATUS`.

Steps marked **HUMAN ONLY** supply the credential. `scripts/eso-bootstrap.sh` reads the client secret from `/dev/tty`, so an agent cannot run it.

---

## Part 0: Before the window (no credentials, no cluster, no network)

Everything here must be green before Part 1. If any item fails, fix it now; do not open the window.

### 0.1 Get the right code

`scripts/ga_chain.py` is not on `main`; the tip of its stack is `origin/ga-chain-teardown-verify` (it carries the teardown and delete-path preflight work, #171 included). `scripts/path_b_probe.py` lives on a separate branch, `origin/scripts-path-b-probe`, and is **not** on the stack tip. Build one throwaway worktree holding both. If either branch has since merged to `main`, branch from `origin/main` instead and skip the `git show`.

```bash
git fetch origin
git worktree add --detach ../kog-window origin/ga-chain-teardown-verify
cd ../kog-window
git show origin/scripts-path-b-probe:scripts/path_b_probe.py > scripts/path_b_probe.py
git status --short    # expect exactly: ?? scripts/path_b_probe.py
```

Expect: one untracked file, nothing modified. **Stop** if anything else is dirty.

### 0.2 Compile and self-test both scripts

```bash
python3 -c "import yaml" && echo YAML-OK
python3 -m py_compile scripts/ga_chain.py scripts/path_b_probe.py && echo COMPILE-OK
python3 scripts/ga_chain.py --self-test      | tail -3
python3 scripts/path_b_probe.py --self-test  | tail -4
```

Expect:

- `YAML-OK` and `COMPILE-OK`
- ga_chain: `self-test: 31/31 arms passed -> ...`
- probe: `arms executed: 37 (expected 37)` and `self-test: PASS`

**Stop** on any other count, on any FAIL, or on a missing PyYAML. A different arm count means the script on disk is not the one this runbook was written against.

*What we learn:* the instruments work before they are asked to measure anything.

### 0.3 Confirm the chain files are as expected

```bash
python3 - <<'PY'
import glob, yaml
files = sorted(glob.glob("tests/ga/chains/*.yaml"))
vars_of = lambda f: (yaml.safe_load(open(f)).get("vars") or {})
empty_project = [f for f in files if vars_of(f).get("PROJECT") == ""]
print("chain files:", len(files), "| empty vars.PROJECT:", len(empty_project))
assert len(files) == 19 and len(empty_project) == 18, "unexpected chain-file census"
other = {f.split("/")[-1]: [k for k, v in vars_of(f).items() if v in ("", None) and k != "PROJECT"]
         for f in files}
print("other empty vars:", {k: v for k, v in other.items() if v})
PY
sed -n 116p tests/ga/chains/registry.yaml
```

Expect `chain files: 19 | empty vars.PROJECT: 18`, and the registry line reads `        size: Small`. `project-folder.yaml` is the 19th: it creates its own project and has no `PROJECT` var.

The "other empty vars" line matters. `PROJECT` is **not** the only input the chains need:

| Chain | Also needs (from the environment) |
|---|---|
| `container.yaml` | `VPC_ID`, `SUBNET_ID` (existing resources in the account) |
| `database.yaml` | `VPC_ID`, `SUBNET_ID`, `SG_ID`, `DB_USER_PASSWORD_B64` (base64 password) |
| `vpn.yaml` | `PSK_SECRET` |
| `job.yaml` | `CS_ID` (an existing CloudServer id) |

These four chains need things that exist only in the live account, so they cannot be prepared offline. **They are out of the main window sequence** (see "Optional chains"). The other 15 chains run with the project id alone.

### 0.4 Put the project id in a local file outside the repo

The two scripts default to **different** kube contexts (`ga_chain.py` to `kind-aruba-ga`, `path_b_probe.py` to `kind-aruba-110`), and a plain `kubectl` can read whichever cluster another session selected. Name the context explicitly so both scripts read the same Secret.

```bash
umask 077
cat > ~/.aruba-window.env <<'EOF'
export ARUBA_PROJECT='<paste the project id here>'   # read by path_b_probe.py
export GA_PROJECT='<paste the same project id here>'  # read by ga_chain.py as vars.PROJECT
export KUBE_CONTEXT='<the kube context holding the token Secret>'
export ARUBA_TOKEN_SECRET=arubacloud-token
export ARUBA_TOKEN_SECRET_NS=default
export NS=default
EOF
${EDITOR:-vi} ~/.aruba-window.env
source ~/.aruba-window.env
test -n "$ARUBA_PROJECT" && test "$ARUBA_PROJECT" != '<paste the project id here>' && echo PROJECT-SET
test "$ARUBA_PROJECT" = "$GA_PROJECT" && echo BOTH-VARS-AGREE
kubectl config get-contexts -o name | grep -Fx "$KUBE_CONTEXT" && echo CONTEXT-EXISTS
```

Expect `PROJECT-SET`, `BOTH-VARS-AGREE` and `CONTEXT-EXISTS`. Never `echo "$ARUBA_PROJECT"` into a shared log or a PR comment.

**Part 0 is green when:** 0.2 passes with both counts, 0.3 prints 19 / 18, and `PROJECT-SET`, `BOTH-VARS-AGREE` and `CONTEXT-EXISTS` printed. Only then open the window.

---

## Part 1: Supply the vars from the environment — no file is edited

**Nothing in this runbook modifies a tracked file.** An earlier draft of this document substituted
the project id into the 18 chain files and then undid it. That was wrong, and it worked against the
design: `ga_chain.py` resolves **any** chain var from the environment, and its own comment says why
the fixtures ship empty.

> *"Any var may be overridden from the environment, and a var declared with an empty value MUST be.
> That is how a secret reaches a run without being committed: a VPN pre-shared key belongs in the
> operator's shell, not in a fixture in git."*
> — `scripts/ga_chain.py`, the var-resolution block

So the empty values are the mechanism, not an obstacle. Writing a real id into tracked files is
precisely what they exist to prevent. For each var it accepts either `<NAME>` or `GA_<NAME>`, and it
exits before any network call, naming every var still missing.

### 1.1 Export what the 15 sequenced chains need

`GA_PROJECT` and `ARUBA_PROJECT` are already in `~/.aruba-window.env` from step 0.4. That is
everything the 15 sequenced chains require.

```bash
source ~/.aruba-window.env
env | grep -c '^GA_PROJECT=\|^ARUBA_PROJECT='        # expect 2
```

### 1.2 Only if you run an optional chain

Four chains need values that exist only in the live account, so they cannot be prepared in advance
and are sequenced last (see Optional chains):

| chain | extra vars |
|---|---|
| `container` | `GA_VPC_ID`, `GA_SUBNET_ID` |
| `database` | `GA_VPC_ID`, `GA_SUBNET_ID`, `GA_SG_ID`, `GA_DB_USER_PASSWORD_B64` |
| `vpn` | `GA_PSK_SECRET` |
| `job` | `GA_CS_ID` (needs a CloudServer that already exists) |

Export these only when you reach that chain, reading the ids from the output of the runs that
created them. **`GA_PSK_SECRET` and `GA_DB_USER_PASSWORD_B64` are secrets:** set them with a leading
space so the shell keeps them out of history, and never echo them.

### 1.3 The safety property: `git status` stays clean the whole way through

There is no undo step, because nothing is changed. That is the point — verify it rather than trust it:

```bash
git status --short -- tests/ga/chains/ openapi restdefinitions | wc -l   # expect 0, at any time
```

**Expect `0` before, during and after the window.** If it is ever non-zero, something wrote to
tracked content and the run should stop until you know what. A real project id must never reach a
commit, and the surest way to guarantee that is for no file to contain one.

---

## Part 2: The window, in order

Open the window. Keep logs **outside the repo**:

```bash
mkdir -p ~/aruba-window-logs && chmod 700 ~/aruba-window-logs
```

### Step W1: credential present (HUMAN ONLY if it must be supplied)

Check key names and byte lengths, never contents. Skip the human step if the token is already there.

```bash
kubectl --context "$KUBE_CONTEXT" get secret "$ARUBA_TOKEN_SECRET" -n "$ARUBA_TOKEN_SECRET_NS" \
  -o go-template='{{range $k,$v := .data}}{{$k}} {{len $v}}{{"\n"}}{{end}}'
```

Expect a key named `token` with a length above 0 (the length is of the base64 form). Both scripts read exactly `.data.token`.

If it is absent or empty: **HUMAN ONLY**, in an interactive terminal (the script prompts on `/dev/tty`, so it cannot run from an agent or a pipe):

```bash
KUBE_CONTEXT="$KUBE_CONTEXT" scripts/eso-bootstrap.sh
kubectl --context "$KUBE_CONTEXT" apply -f eso/clustersecretstore.yaml -f eso/externalsecret.yaml
```

Then re-run the check above and wait for External Secrets to populate `token` (it refreshes every 20 minutes against a ~1 hour token lifetime).

**Stop** if there is still no `token` key. Nothing else can work.

### Step W2: one trivial authenticated GET (seconds)

The cheapest failure. It proves the token is accepted at all. The token goes to curl on stdin, not argv, and only the status code is printed:

```bash
TOKEN=$(kubectl --context "$KUBE_CONTEXT" get secret "$ARUBA_TOKEN_SECRET" -n "$ARUBA_TOKEN_SECRET_NS" \
  -o jsonpath='{.data.token}' | base64 -d)
printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | \
  curl -sS -o /dev/null -w 'HTTP %{http_code}\n' -K - \
  "${ARUBA_API:-https://api.arubacloud.com}/projects?api-version=1.0"
unset TOKEN
```

Expect `HTTP 200` (`ga_chain.py` makes the same `GET /projects` and refuses anything but 200).

**Stop** on 401 or 403 (credential wrong or expired: back to W1), on a connection error, or on any redirect. Do not proceed to W3.

*What we learn:* the credential works and the API is reachable. Nothing else.

### Step W3: the path-B probe (read-only, cannot bill)

```bash
python3 scripts/path_b_probe.py --out ~/aruba-window-logs/path-b.json 2>&1 | tee ~/aruba-window-logs/path-b.log
echo "probe rc=${PIPESTATUS[0]}"
```

The probe runs its own self-test first and refuses to probe if it fails. Every request is a GET on a collection path; nothing is created, modified or deleted, so it is safe to re-run.

Expect:

- `token source: secret default/arubacloud-token (N bytes, value never printed)`
- `probeable with a project id alone : N`, plus a `SKIPPED` list for kinds that need a parent resource
- an outcome tally whose total equals the probed count, and no `WARNING:` line
- `probe rc=0`

**Stop** if `rc` is not 0, if any `WARNING:` line prints, if the tally is dominated by `UNREAD_*` rows (a 401 or 5xx is not body-shape evidence), or if the token source is not the Secret you expect. Do not start chains on a window where the read-only probe could not read.

*What we learn:* the answer to the 1.8.2 question, and only if the key check produced answers. A kind with no live resource reports `KEYS_UNANSWERED`, which is not agreement, because zero items is not evidence. Read the per-kind `case_mismatch`, `sent_not_declared` and `declared_not_sent` fields. A run that completes with every kind `KEYS_UNANSWERED` has answered nothing about `nodecidr` versus `nodeCidr`; record that explicitly rather than writing "clear". Keep `~/aruba-window-logs/path-b.json` (it records `project_redacted: true`).

### Step W4: Registry chain (first billable run, the 29th GA kind)

Run the chain whose result matters most first, so a window that dies early still got it. `registry.yaml` builds its own prerequisites (ElasticIp, a 20 GB BlockStorage, VPC and subnet) and is billable, so it needs `--with-billable`. Before anything is created, the preflight checks that every `configurationRef` exists and that every kind has a delete path.

```bash
python3 scripts/ga_chain.py tests/ga/chains/registry.yaml --with-billable \
  2>&1 | tee ~/aruba-window-logs/registry.log
echo "registry rc=${PIPESTATUS[0]}"
```

Expect, in order: `token OK`, `preflight OK`, per-resource create and Ready lines, `drift summary: ...`, `=== teardown (reverse dependency order) ===`, `=== residue check ... ===`, `=== transport census: ... ===`, and `registry rc=0`.

**Stop (run no further chain)** if:

- `PREFLIGHT FAILED`: nothing was created, nothing was billed. Fix what it names and re-run W4 only.
- `registry rc` is not 0. Go straight to **Step W6**.
- the log contains `unconfirmed` or `unattributed` (see W6).
- the Registry did not reach Ready. The `size: Small` fix is the claim under test; a failure here is the finding, not a reason to retry blindly.

*What we learn:* whether Registry creates, observes, corrects drift and deletes through the controller, which is the GA bar. A run whose drift summary says `0 corrected` or `skipped` proves create and delete only; do not record the drift bar as met.

### Step W5: remaining chains, cheapest first

Only if W4 returned 0. Billable resources are skipped unless `--with-billable` is passed, so the non-billable tier is the cheap way to exercise the hardening before paying for anything.

- **Tier A, no billable resources:** `compute-keypair`, `network-adoption`, `network-security`, `schedule-metering`, `project-folder`. `project-folder` creates a project and a folder at account level; its residue check matches the names it created, so the real project is not touched, but it is the one chain that acts above `${ARUBA_PROJECT}`.
- **Tier B, billable (add `--with-billable`):** `backup-assignment`, `cloudserver-prereqs`, `cloudserver`, `network-extra`, `peering-route`, `security-key`, `security`, `storage-image`, `storage`.

```bash
run_chain () {   # run_chain <name> [flags...]
  local name="$1"; shift
  python3 scripts/ga_chain.py "tests/ga/chains/${name}.yaml" "$@" 2>&1 | tee "$HOME/aruba-window-logs/${name}.log"
  local rc=${PIPESTATUS[0]}
  echo "== ${name} rc=${rc}"
  return "$rc"
}

for c in compute-keypair network-adoption network-security schedule-metering project-folder; do
  run_chain "$c" || { echo "STOP at $c: go to Step W6"; break; }
done
```

Then, only if that loop finished without a STOP:

```bash
for c in backup-assignment cloudserver-prereqs cloudserver network-extra peering-route \
         security-key security storage-image storage; do
  run_chain "$c" --with-billable || { echo "STOP at $c: go to Step W6"; break; }
done
```

The `break` is the stop-point: one failing chain must not start the next chain's billable creates. Each chain's teardown runs from a `finally`, so a failure still removes what that chain created; that does not make starting the next chain safe.

*What we learn:* per chain, the drift line. The hardening is evidenced only where you can see it act: the delete-path preflight ran, drift is reported as `corrected` / `failed` / `skipped` rather than a bare pass, and teardown printed explicit `unconfirmed` / `unattributed` counts. A chain that exits 0 with drift `skipped` completed; it did not meet the GA bar.

### Optional chains: need account-specific inputs

`container`, `database`, `vpn` and `job` need the extra variables in 0.3. Run them only if you hold those values, after W5, and export the values in the shell (never in files). `container`, `database` and `vpn` are billable and need `--with-billable`:

```bash
GA_VPC_ID=... GA_SUBNET_ID=... run_chain container --with-billable
GA_CS_ID=... run_chain job
```

`ga_chain.py` refuses to start, before any network call and before any create, with `needs these vars supplied from the environment: ...` if one is missing. That refusal is cheap and safe.

### Step W6: teardown and verify (NOT OPTIONAL, even if everything printed rc=0)

Money depends on this step. Each chain verifies its own teardown, but you must independently confirm that nothing this window created is still alive, using ground truth (the API and the cluster), not the scripts' own summaries.

**6.1 Scan the logs for the bad words:**

```bash
grep -nE 'unconfirmed|unattributed|run FAILED|leftover|UNVERIFIED' ~/aruba-window-logs/*.log
```

Expect no hits other than explanatory text in a clean run. Read every hit.

**6.2 No fixture CRs left in the cluster:**

```bash
for crd in $(kubectl --context "$KUBE_CONTEXT" get crd -o name | grep 'arubacloud.ogen.krateo.io'); do
  kubectl --context "$KUBE_CONTEXT" get "$crd" -A --no-headers 2>/dev/null | sed "s|^|${crd#*/}: |"
done | grep -E ' ga-' || echo "NO ga-* CRs REMAIN"
```

Expect `NO ga-* CRs REMAIN`. Every fixture is named `ga-*`. A CR stuck in `Deleting` may still be holding an upstream resource.

**6.3 No resources left upstream.** Re-run the read-only probe as a sweep and compare with W3:

```bash
python3 scripts/path_b_probe.py --out ~/aruba-window-logs/path-b-after.json | tail -20
```

Then list, for each billable collection the chains used (block storage, elastic IPs, VPCs, cloud servers, registries, key pairs), whether any `ga-*` entry remains. The paths are in each chain file's `residue:` block; those are the ones `ga_chain.py` checked.

**If anything is reported unconfirmed or unattributed, or a `ga-*` object remains:**

- `unconfirmed  Kind/name: <url>`: the DELETE was not proven. **Treat it as billing.** GET that URL yourself; if it still answers 200, delete it by hand in the console or API, and record that the controller did **not** do it.
- `unattributed`: the resource is gone but this controller is not proven to have removed it (removed by hand, or by a parent cascade). Nothing is billing; this is an *evidence* failure. Do not record that kind's delete as proven.
- A CR stuck in `Deleting`: the vendor's `Deleting` state can strand a CR for days, and the error in its condition can be a stale cache rather than a live reading. Do not trust the condition; GET the upstream URL.
- A token that expired mid-run makes every delete and the whole residue check answer 401, leaving fates unknown. Refresh the token (W1) and re-check by hand.
- **Do not close the window until every billable resource's fate is a positive observation (404, or absent from the list), not an absence of error.**

### Step W7: close out

```bash
git status --short -- tests/ga/chains/  # Part 1.3 — expect 0, nothing was edited
git status --short                      # expect only: ?? scripts/path_b_probe.py
grep -c "$ARUBA_PROJECT" ~/aruba-window-logs/* | grep -v ':0$'   # expect no output
```

A non-zero count on the last line means the project id reached a log: do not attach that log anywhere. Then record the probe's key-check outcome per kind, the Registry result, and the per-chain drift tallies. Where a measurement was skipped or unanswered, say so; do not record it as clear.

---

## Step order at a glance

| # | Step | Fails in | Credential | Stop if |
|---|---|---|---|---|
| 0.2 | compile and both self-tests | seconds | no | any arm count other than 31 and 37 |
| 0.3 | chain census (19 files / 18 empty) | seconds | no | any other count |
| 1.1-1.3 | export `GA_PROJECT` + `ARUBA_PROJECT`; confirm no tracked file changed | seconds | no | `git status` on tracked content is not empty |
| W1 | token key present | seconds | yes (HUMAN ONLY if absent) | no `token` key |
| W2 | one authenticated GET | seconds | yes | not HTTP 200 |
| W3 | path-B probe (read-only) | about a minute | yes | rc not 0, `WARNING:`, mostly `UNREAD_*` |
| W4 | Registry chain `--with-billable` | tens of minutes | yes, bills | rc not 0, `unconfirmed`, not Ready |
| W5 | other chains, non-billable first | tens of minutes each | yes, bills | first failing chain |
| W6 | teardown and verify | minutes | yes | any unconfirmed object: act before anything else |
| W7 | close out: confirm nothing tracked changed, record results | seconds | no | `git status` on tracked content is not empty |
