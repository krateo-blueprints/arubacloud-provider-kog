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

**Use one continuous shell for the whole window, or re-source.** `run_chain`, `run_probe`, `sweep_residue` and the other helpers (0.5) are shell functions, and `KUBE_CONTEXT`, `ARUBA_PROJECT` and the rest come from `~/.aruba-window.env`. A new terminal has none of them. Run `source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh` at the start of every new shell, and W6 and W7 begin with it for that reason: in a fresh shell the variables are empty, and checks that read them would otherwise inspect nothing and still look green. The helpers use **repo-relative paths** (`scripts/ga_chain.py`, `tests/ga/chains/`), so the shell must also be in the `kog-window` worktree from 0.1; `tracked_changes` and `sweep_residue` refuse, rather than read nothing, when it is not.

**A STOP flag outlives the shell.** Any failure inside the window records a STOP in `~/aruba-window-logs/STOP` (and in `$WINDOW_STOP`); `run_chain` refuses to start any chain while it exists. It is a file for the same reason the ids in 1.2 are: a dead shell loses a variable. An interrupt of a chain (Ctrl-C) sets it too, after the chain's own teardown has finished (W2A). It is cleared only by hand, with `window_clear`, after W6.

Steps marked **HUMAN ONLY** supply the credential. `scripts/eso-bootstrap.sh` reads the client secret from `/dev/tty`, so an agent cannot run it.

---

## Part 0: Before the window (no credentials; 0.1 needs the network)

"No credentials" and "no network" are different claims. Everything in Part 0 needs **no Aruba credential**, and everything but 0.1 (`git fetch`) needs **no network** either. Nothing in Part 0 reads a cluster except 0.4's `kubectl config get-contexts`, which reads the local kubeconfig only. The two `cloudserver` prerequisites need a cluster, so they cannot be checked here; see 0.6.

Everything here must be green before Part 1. If any item fails, fix it now; do not open the window.

### 0.1 Get the right code (needs the network, no credentials)

`scripts/ga_chain.py` is not on `main`; the tip of its stack is `origin/ga-chain-teardown-verify` (it carries the teardown and delete-path preflight work, #171 included). `scripts/path_b_probe.py` lives on a separate branch, `origin/scripts-path-b-probe`, and is **not** on the stack tip. Build one throwaway worktree holding both.

**Both are pinned to a SHA, not to a branch name.** Every count in Part 0 (19 chain files / 18 empty `PROJECT`, 31/31 chain arms, 37/37 probe arms) was measured against exactly these two commits, which were the branch tips when this was written:

| file | branch | pinned SHA |
|---|---|---|
| `scripts/ga_chain.py` (and the chain files) | `ga-chain-teardown-verify` | `cf8019b856fb6967efd0535d93ff1cd2e17b9b8a` |
| `scripts/path_b_probe.py` | `scripts-path-b-probe` | `985007a4db42035b263a3a6f7b543cd3341c177b` |

**If you build from any other SHA, the counts in Part 0 describe different code and must be re-measured**; a "mismatch" in 0.2 or 0.3 is then not evidence of a fault. If either branch has since merged to `main`, you may branch from `origin/main` instead and skip the `git show`, on the same terms: re-measure.

```bash
GA_CHAIN_SHA=cf8019b856fb6967efd0535d93ff1cd2e17b9b8a   # ga-chain-teardown-verify
PROBE_SHA=985007a4db42035b263a3a6f7b543cd3341c177b      # scripts-path-b-probe
git fetch origin
git worktree add --detach ../kog-window "$GA_CHAIN_SHA"
cd ../kog-window
test "$(git rev-parse HEAD)" = "$GA_CHAIN_SHA" && echo GA-CHAIN-PINNED
git show "$PROBE_SHA:scripts/path_b_probe.py" > scripts/path_b_probe.py && test -s scripts/path_b_probe.py && echo PROBE-PINNED
git status --short    # expect exactly: ?? scripts/path_b_probe.py
# informational: has either branch moved since the pins were written? (a moved tip is NOT an error)
for b in ga-chain-teardown-verify scripts-path-b-probe; do printf '%s tip: %s\n' "$b" "$(git rev-parse --short "origin/$b")"; done
```

Expect `GA-CHAIN-PINNED`, `PROBE-PINNED`, one untracked file and nothing modified. **Stop** if either marker is missing or anything else is dirty. A tip other than `cf8019b` / `985007a` means newer commits exist that this runbook was not measured against; run the pinned SHAs anyway and say so in the record, or re-measure Part 0 on the new tip.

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
grep -c '^# REQUIRES' tests/ga/chains/cloudserver.yaml    # expect 2: the two prerequisites W2B checks
```

Expect `chain files: 19 | empty vars.PROJECT: 18`, the registry line reads `        size: Small`, and the last command prints `2`. If it prints anything else, the `cloudserver` fixture's stated prerequisites changed since this runbook was written: read its header before running it. `project-folder.yaml` is the 19th: it creates its own project and has no `PROJECT` var.

The "other empty vars" line matters. `PROJECT` is **not** the only input the chains need:

| Chain | Also needs (from the environment) |
|---|---|
| `container.yaml` | `VPC_ID`, `SUBNET_ID` (existing resources in the account) |
| `database.yaml` | `VPC_ID`, `SUBNET_ID`, `SG_ID`, `DB_USER_PASSWORD_B64` (base64 password) |
| `vpn.yaml` | `PSK_SECRET` |
| `job.yaml` | `CS_ID` (an existing CloudServer id) |

These four chains need things that exist only in the live account, so they cannot be prepared offline, and three of them need billable resources you would create by hand (see 1.2 and Step W6A). **They are out of the main window sequence** (see "Optional chains"). The other 15 chains run with the project id alone.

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

### 0.5 Install and self-test the log helpers (no credentials, no cluster)

Logs are **redacted on the way out**, so the project id and the token never reach a file. Detecting a leak after the fact does not work here: `ga_chain.py` prints project-id-bearing URLs in normal operation (11 print statements interpolate a `{url}`, 4 of them to stderr, and 18 of 19 chain files build those URLs from `/projects/${PROJECT}/`), so a plain `grep` for the id fires on every clean run and teaches the reader to ignore it.

The helpers go in a file **outside the repo**. The file holds no secret; the values are read from the environment at run time and reach `sed` and `grep` through `printf` into a process substitution, never as an argument, so `ps` cannot show them.

```bash
umask 077
cat > ~/.aruba-window-helpers.sh <<'EOF'
# Sourced by bash. Holds no secret.
_tok () {      # the token on stdout. Use ONLY inside $(...) or <(...). Never run it bare.
  kubectl --context "$KUBE_CONTEXT" get secret "$ARUBA_TOKEN_SECRET" -n "$ARUBA_TOKEN_SECRET_NS" \
    -o jsonpath='{.data.token}' | base64 -d
}
_sed_esc () { sed 's/[][\.*^$#]/\\&/g'; }   # make a literal safe inside a sed s#...#...# pattern

redact () {    # stdin -> stdout, project id and token replaced
  local p="$ARUBA_PROJECT" t flag
  t=$(_tok 2>/dev/null)
  if [ -z "$p" ] || [ -z "$t" ]; then
    echo "redact: REFUSING (project id or token is empty). Input is DISCARDED, not written." >&2
    ( trap '' INT; cat >/dev/null ); return 2   # drain, so the writer is not killed by SIGPIPE mid-chain
  fi
  if sed --version >/dev/null 2>&1; then flag=-u; else flag=-l; fi   # GNU -u, BSD -l: line-buffered
  ( trap '' INT   # Ctrl-C reaches every process in the pipeline; this one must outlive it (see W2A)
    exec sed "$flag" -f <(
      printf 's#%s#<PROJECT>#g\n' "$(printf '%s' "$p" | _sed_esc)"
      printf 's#%s#<TOKEN>#g\n'   "$(printf '%s' "$t" | _sed_esc)"
    ) )
}

leaks_in () {  # leaks_in VARNAME < input : prints how many lines contain that variable's value.
               # Refuses on an empty value (grep -f with an empty pattern matches EVERY line).
  local v="${!1}"
  [ -n "$v" ] || { echo "leaks_in: REFUSING, \$$1 is empty" >&2; return 2; }
  grep -cF -f <(printf '%s\n' "$v") || [ $? -eq 1 ]   # grep exits 1 on a count of 0: not an error
}

window_guard () {   # proves the instruments can fire before anything relies on them
  local TOK n v
  TOK=$(_tok 2>/dev/null)
  [ -n "$ARUBA_PROJECT" ] || { echo "GUARD FAILED: ARUBA_PROJECT is empty (source ~/.aruba-window.env)"; return 1; }
  [ -n "$TOK" ]           || { echo "GUARD FAILED: token unreadable or empty (step W1)"; return 1; }
  for v in ARUBA_PROJECT TOK; do
    n=$(printf 'control line %s\n' "${!v}" | leaks_in "$v") || { echo "GUARD FAILED: scan of $v errored"; return 1; }
    [ "$n" = 1 ] || { echo "GUARD FAILED: scan for $v did not fire on a line that contains it"; return 1; }
    n=$(printf 'control line, no secret\n' | leaks_in "$v") || { echo "GUARD FAILED: scan of $v errored"; return 1; }
    [ "$n" = 0 ] || { echo "GUARD FAILED: scan for $v fired on a line without it"; return 1; }
    n=$(printf 'control line %s\n' "${!v}" | redact | leaks_in "$v") || { echo "GUARD FAILED: redact of $v errored"; return 1; }
    [ "$n" = 0 ] || { echo "GUARD FAILED: redact left $v in the output"; return 1; }
  done
  echo "GUARD OK: redaction and both scans fire and clear on controls"
}

# ---- added for the window sequence (W2B, W4, W5, 6.3, 1.3, W7) --------------------------

# Words that mark a chain run as failed. NOT the bare words: a clean run prints
# "attempt N: leftovers = 0" and may print "leftover: ..." on an early attempt that later resolves.
BAD_RE='run FAILED|DELETE\(S\) UNATTRIBUTED|^ +(unconfirmed|unattributed) |UNVERIFIED|INSTRUMENT DISAGREEMENT|WARNING: resources may remain'

window_stop_file () { echo "$HOME/aruba-window-logs/STOP"; }
window_stop () {   # window_stop <reason>: set the flag in the shell AND on disk (a dead shell loses a variable)
  WINDOW_STOP=1
  mkdir -p "$HOME/aruba-window-logs" && printf '%s\n' "$*" >> "$(window_stop_file)"
  echo "== WINDOW STOP: $*. No further chain will start. Go to Step W6."
}
window_ok () {     # true only when no STOP is recorded, in this shell or on disk
  [ "${WINDOW_STOP:-0}" = 0 ] && [ ! -e "$(window_stop_file)" ]
}
window_clear () {  # deliberate: after W6 is done and you know why it stopped
  rm -f "$(window_stop_file)"; WINDOW_STOP=0; echo "STOP flag cleared"
}

eso_fresh () {     # the ExternalSecret must be Ready AND refreshed recently. Cluster read, no Aruba credential.
  local es="${ARUBA_ES:-$ARUBA_TOKEN_SECRET}" ns="$ARUBA_TOKEN_SECRET_NS" ready rt
  ready=$(kubectl --context "$KUBE_CONTEXT" get externalsecret "$es" -n "$ns" \
            -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)
  rt=$(kubectl --context "$KUBE_CONTEXT" get externalsecret "$es" -n "$ns" \
            -o jsonpath='{.status.refreshTime}' 2>/dev/null)
  [ "$ready" = True ] || { echo "ESO NOT READY: ExternalSecret $ns/$es Ready='${ready:-<unreadable>}'"; return 1; }
  python3 -I -c '
import sys, datetime as d
try:
    t = d.datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=d.timezone.utc)
except ValueError:
    print("ESO STALE?: refreshTime unreadable"); sys.exit(1)
age = (d.datetime.now(d.timezone.utc) - t).total_seconds()
if age > int(sys.argv[2]):
    print("ESO STALE: last refresh %ds ago (limit %s; refreshInterval is 20m)" % (age, sys.argv[2])); sys.exit(1)
print("ESO OK: Ready, refreshed %ds ago" % age)' "$rt" "${ESO_MAX_AGE:-1800}"
}

run_chain () {     # run_chain <name> [flags...]
  local name="$1" log rc sigs=0 oldtraps; shift
  log="$HOME/aruba-window-logs/${name}.log"
  window_ok || { echo "REFUSING ${name}: a STOP is recorded ($(window_stop_file)). Finish W6, then window_clear."; return 5; }
  window_guard || { window_stop "window_guard failed before ${name}"; return 3; }
  eso_fresh    || { window_stop "ExternalSecret not fresh before ${name}"; return 4; }
  # Interrupt trap, scoped to this one pipeline. Its job is to keep THIS function alive: without a trap an
  # interactive bash 5.x ABORTS run_chain when the chain dies of SIGINT, and the lines below never run.
  # It only counts; ga_chain.py's own handler and finally-teardown finish first, the STOP is recorded last.
  # The traps are restored below, so none outlives the chain in your shell.
  oldtraps=$(trap -p INT TERM HUP)
  trap 'sigs=$((sigs+1))' INT TERM HUP
  python3 scripts/ga_chain.py "tests/ga/chains/${name}.yaml" "$@" 2>&1 | redact | tee -i "$log"
  rc=${PIPESTATUS[0]}
  trap - INT TERM HUP; [ -z "$oldtraps" ] || eval "$oldtraps"
  echo "== ${name} rc=${rc}"
  # An interactive shell often never sees the signal itself (the chain runs in its own process group), so
  # the exit status is the second witness: 129/130/143 = died of HUP/INT/TERM.
  case "$rc" in 129|130|143) [ "$sigs" -gt 0 ] || sigs=1 ;; esac
  if [ "$sigs" -gt 0 ]; then
    window_stop "INTERRUPTED ${name} (rc=${rc}; the chain's own teardown had finished, or been cut short by a second Ctrl-C, before this was written: treat every resource of this chain as alive until W6 shows 404); an interrupt, not a chain failure"
    [ "$rc" != 0 ] || rc=130
  fi
  [ "$rc" = 0 ] || [ "$sigs" -gt 0 ] || window_stop "${name} rc=${rc}"
  if grep -Eq "$BAD_RE" "$log"; then
    window_stop "${name} log matches a failure marker"
    [ "$rc" != 0 ] || rc=6
  fi
  return "$rc"
}

tracked_changes () {   # number of changed lines under the three tracked paths. Refuses if a path is missing.
  local p miss=0
  for p in tests/ga/chains openapi restdefinitions; do
    [ -e "$p" ] || { echo "tracked_changes: MISSING PATH $p (wrong directory? run it from the kog-window worktree)" >&2; miss=1; }
  done
  [ "$miss" = 0 ] || return 2
  git status --short -- tests/ga/chains openapi restdefinitions | wc -l | tr -d ' '
}

run_probe () {     # run_probe <name>: the path-B probe. <name>.json is REDACTED here, not trusted to the probe's own claim.
  local d="$HOME/aruba-window-logs" n="$1" rc
  window_guard || return 3
  python3 scripts/path_b_probe.py --out "$d/$n.raw.json" 2>&1 | redact | tee -i "$d/$n.log"
  rc=${PIPESTATUS[0]}
  if [ -f "$d/$n.raw.json" ]; then
    { redact < "$d/$n.raw.json" > "$d/$n.json" \
      && python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' "$d/$n.json" \
      && [ "$(leaks_in ARUBA_PROJECT < "$d/$n.json")" = 0 ] \
      && [ "$(TOK=$(_tok); leaks_in TOK < "$d/$n.json")" = 0 ]; } \
      || { echo "run_probe: $n.json failed redaction or parse; the RAW file is kept, inspect and delete it: $d/$n.raw.json" >&2; return 4; }
    rm -f "$d/$n.raw.json"
  else
    echo "run_probe: the probe wrote no output file"; [ "$rc" != 0 ] || rc=7
  fi
  echo "probe ${n} rc=${rc}"
  return "$rc"
}

sweep_residue () {   # GET every chain's own residue: collection, list ga-* entries. Needs the token. Never prints the project id.
  python3 -I - 3< <(printf '%s\n' "$ARUBA_PROJECT"; _tok) <<'PY'
import glob, os, sys, json, urllib.request, urllib.error, yaml
fd = os.fdopen(3); project = fd.readline().strip(); token = fd.readline().strip()
if not project or not token:
    print("CANNOT LOOK: project id or token empty"); sys.exit(2)
api = os.environ.get("ARUBA_API", "https://api.arubacloud.com")
class NoRedirect(urllib.request.HTTPRedirectHandler):     # the API root redirects cross-origin; never forward the token
    def redirect_request(self, *a, **k): return None
op = urllib.request.build_opener(NoRedirect)
paths = {}
for f in sorted(glob.glob("tests/ga/chains/*.yaml")):
    for ep in (yaml.safe_load(open(f)).get("residue") or []):
        paths.setdefault(ep, []).append(os.path.basename(f))
read = unread = skipped = hits = 0
for ep in sorted(paths):
    shown = ep.replace("${PROJECT}", "<PROJECT>")
    if "${" in ep.replace("${PROJECT}", ""):
        skipped += 1; print("SKIPPED  %s  (child collection, or needs another var)" % shown); continue
    url = api + ep.replace("${PROJECT}", project) + ("&" if "?" in ep else "?") + "api-version=1.0"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    try:
        with op.open(req, timeout=30) as r:
            code, body = r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        code, body = e.code, None
    except Exception:
        code, body = 0, None
    vals = body.get("values") if isinstance(body, dict) else None
    if code != 200 or vals is None:
        unread += 1; print("UNREAD   %s  HTTP %s" % (shown, code)); continue
    total = body.get("total")
    if isinstance(total, int) and total > len(vals):
        unread += 1; print("UNREAD   %s  PAGED: saw %d of %d" % (shown, len(vals), total)); continue
    read += 1
    ga = [((v.get("metadata") or {}).get("name") or v.get("name") or "") for v in vals]
    ga = [n for n in ga if n.startswith("ga-")]
    hits += len(ga)
    print("%s  %s  HTTP 200  items=%d  ga-*=%d" % ("LEFT    " if ga else "ok      ", shown, len(vals), len(ga)))
    for n in ga: print("           ga-* entry: %s" % n)
print("collections read: %d | unread: %d | skipped: %d | ga-* entries: %d" % (read, unread, skipped, hits))
if read == 0 or unread: print("CANNOT LOOK: this is NOT a clean result"); sys.exit(2)
if hits: print("ga-* ENTRIES REMAIN: treat each as billing until a GET by id reads 404"); sys.exit(1)
print("NO ga-* ENTRIES in the %d collections read (skipped ones were not looked at)" % read)
PY
}

cloudserver_preflight () {   # cloudserver's two hard prerequisites. Cluster reads only; rc 0 only if EVERY item was positively observed.
  local ns="${KOG_NS:-krateo-system}" rel="${OASGEN_RELEASE:-oasgen-provider}" bad=0 n vals ver k
  n=$(kubectl --context "$KUBE_CONTEXT" get pods -n "$ns" -l app.kubernetes.io/name=snowplow \
        --field-selector=status.phase=Running --no-headers 2>/dev/null | grep -c .)
  if [ "$n" -ge 1 ]; then echo "snowplow: $n Running pod(s)"; else echo "snowplow: NO Running pod found (absent, or kubectl could not look)"; bad=1; fi
  vals=$(helm --kube-context "$KUBE_CONTEXT" get values "$rel" -n "$ns" -o json 2>/dev/null)
  for k in URL_SNOWPLOW URL_AUTHN; do
    if printf '%s' "$vals" | python3 -I -c 'import json,sys; sys.exit(0 if (((json.load(sys.stdin) or {}).get("rdc") or {}).get("env") or {}).get(sys.argv[1]) else 1)' "$k" 2>/dev/null
    then echo "rdc.env.$k: set"; else echo "rdc.env.$k: EMPTY, or the release values were unreadable"; bad=1; fi
  done
  ver=$(helm --kube-context "$KUBE_CONTEXT" list -n "$ns" -f "^${rel}\$" -o json 2>/dev/null \
        | python3 -I -c 'import json,sys; print(json.load(sys.stdin)[0]["chart"].rsplit("-",1)[1])' 2>/dev/null)
  if python3 -I -c 'import sys; v=tuple(int(x) for x in sys.argv[1].split(".")); sys.exit(0 if v>=(0,34,0) else 1)' "$ver" 2>/dev/null
  then echo "oasgen-provider chart: $ver (>= 0.34.0)"; else echo "oasgen-provider chart: '${ver:-<unreadable>}' is not provably >= 0.34.0"; bad=1; fi
  if [ "$bad" = 0 ]; then echo "CLOUDSERVER PREFLIGHT OK"; else echo "CLOUDSERVER PREFLIGHT FAILED: do NOT run the cloudserver chain"; fi
  [ "$bad" = 0 ]
}
EOF
```

What the added helpers are for, so the later steps can be short: `run_chain` (W4, W5) runs one chain behind `window_guard` and `eso_fresh` and records a STOP on any failure; `run_probe` (W3, 6.3) redacts the probe's JSON on the way out; `sweep_residue` (6.3) lists every chain's own `residue:` collections and any `ga-*` entry in them; `tracked_changes` (1.3, W7) is the "nothing tracked changed" check, refusing when a path is missing; `cloudserver_preflight` (W2B) checks `cloudserver`'s two prerequisites. `BAD_RE` is the one failure pattern W4, W5 and 6.1 share. It deliberately omits the bare words `unconfirmed`, `unattributed` and `leftover`: a clean run prints `attempt N: leftovers = 0`, and an early residue attempt can print `leftover: ...` and then resolve.

Self-test with **dummy** values; `_tok` is overridden, so no cluster is read and nothing real is used:

```bash
( source ~/.aruba-window-helpers.sh
  _tok () { printf 'dum.my_tok-en+/a=='; }
  ARUBA_PROJECT='dummy.proj[1]*#x'          # metacharacters on purpose
  window_guard                              # expect: GUARD OK: ...
  printf 'GET /projects/%s/vpcs\n' "$ARUBA_PROJECT" | redact   # expect: GET /projects/<PROJECT>/vpcs
  ARUBA_PROJECT=''
  window_guard; echo "empty-var rc=$?"      # expect: GUARD FAILED: ARUBA_PROJECT is empty ... then rc=1
  # the added helpers' own controls (no cluster, no credential):
  ( cd "$(mktemp -d)" && tracked_changes; echo "wrong-dir rc=$?" )   # expect: three MISSING PATH lines, then rc=2
  printf '    attempt 1: leftovers = 0\n    clean\n'  | grep -Ec "$BAD_RE"   # expect 0: a clean run must not match
  printf '=== run FAILED: 1 unconfirmed, 0 unattributed ===\n' | grep -Ec "$BAD_RE"   # expect 1: a failure must match
)
```

Expect exactly those three outcomes from the first block, then the four extra lines above (`rc=2`, `0`, `1`). **Stop** on any other result.

*Status of this step:* the block was run offline with dummy values under bash on macOS (BSD `sed`), including a value with `[ ] * #`, and a pipeline test showed the redactor keeps running and still redacts after a SIGINT to the process group. The GNU `sed -u` branch has **not** been run. The real-token path (`_tok` reading the live Secret) cannot be exercised offline; it is first exercised by `window_guard` in W2A.

The added helpers were exercised offline under bash on macOS against **stubs**: a stub `ga_chain.py` (clean, failing, and printing a failure marker with rc 0), stub `kubectl` and `helm` functions (Ready / not Ready / stale refresh; snowplow absent; empty URL; chart 0.33.9; unreadable values), and a local HTTP server standing in for the API (ga-* entry present, paged collection, a 302, clean). They behaved as described: the STOP flag was set on rc 1, on a marker with rc 0 and on a stale ESO, was seen from a fresh shell through the file, and made the next `run_chain` refuse. `sweep_residue` never printed the project id, and refused to follow the 302. **Not exercised:** any real cluster, any real ESO status field (the `Ready` condition and `status.refreshTime` are the standard ExternalSecret fields, but I did not read them from a live object), any real Aruba response shape beyond the `{total, values[]}` envelope `ga_chain.py` itself parses, and `ga_chain.py` itself under a real Ctrl-C (see the interrupt test below for what was run instead).

**The interrupt trap, tested offline with a control.** A stub `ga_chain.py` (the same handlers as the real one: SIGINT, SIGTERM and SIGHUP raise `KeyboardInterrupt`; a `finally:` printing three teardown lines one second apart, then `teardown COMPLETE`) ran under `run_chain` in a real pseudo-terminal, an **interactive** bash, with Ctrl-C sent mid-chain; `window_guard`, `eso_fresh` and `redact` were stubbed, everything else in `run_chain` was the real text above. Then `run_chain beta` was typed.

| arm | shell | flag after the interrupt | `run_chain beta` | teardown lines |
|---|---|---|---|---|
| unfixed (no trap) | bash 5.3 | **absent**: `run_chain` was aborted, no `== alpha rc=` line | **started** (`chain start ... beta`) | all 3 + COMPLETE |
| unfixed (no trap) | macOS `/bin/bash` 3.2 | present, `alpha rc=130` (3.2 continues the function) | refused | all 3 + COMPLETE |
| fixed (trap) | bash 5.3 and 3.2 | present: `INTERRUPTED alpha (rc=130; ...)` | **refused** (rc 5) | all 3 + COMPLETE |
| fixed, Ctrl-C twice | bash 5.3 and 3.2 | present, `INTERRUPTED` | refused | **line 3 and COMPLETE missing** |

So the unfixed arm **does fail** on the shell this runbook assumes you may have (bash 5.x): that is the control, and it shows the old text "an interrupt does not set the flag" was true there and false on 3.2, which is why the fix does not depend on the version. After the chain `trap -p` printed nothing: no trap lingers. A second, non-interactive run (the signal sent to the whole process group) with a stub that **catches** the interrupt and exits 2, so the exit status carries no hint, confirmed the trap itself counts the signal: INT, TERM and HUP each produced `INTERRUPTED` and a refusal; in that run TERM and HUP also killed the log pipe, so the teardown lines were lost (only INT is shielded by `-i`). Not verified: `ga_chain.py` itself, a real teardown, a closed terminal emulator, and zsh (the helpers are bash).

### 0.6 What Part 0 cannot check: `cloudserver`'s two hard prerequisites

`tests/ga/chains/cloudserver.yaml` opens with two `REQUIRES` lines, quoted in full in W2B. Both are facts about the **cluster** (snowplow present with `URL_SNOWPLOW` set; oasgen-provider >= 0.34.0), so they cannot be checked offline. They are checked in **Step W2B**, before any chain, and the Tier B script in W5 will not start `cloudserver` unless that check passes. Part 0 can only confirm, as 0.3 does, that the fixture still states them.

**Part 0 is green when:** 0.1 printed `GA-CHAIN-PINNED` and `PROBE-PINNED`, 0.2 passes with both counts, 0.3 prints 19 / 18 and `2`, `PROJECT-SET`, `BOTH-VARS-AGREE` and `CONTEXT-EXISTS` printed, and 0.5 gave its expected outcomes. Only then open the window.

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

**The ids cannot come from an earlier chain run.** Every chain tears down everything it creates, in the same run (checked on `cloudserver.yaml`, `network-security.yaml` and `vpn.yaml`, which create a Vpc and Subnet and carry no keep marker; the other chains were not re-checked for this document), and the fixtures say the inputs are external: `container.yaml` and `database.yaml` "name EXISTING resources in whoever's account runs the chain", and `job.yaml` says "the server is created out of band". So `GA_VPC_ID`, `GA_SUBNET_ID`, `GA_SG_ID` and `GA_CS_ID` are **resources you create by hand**, and they are billable, above all the CloudServer.

**The default is to skip all four optional chains.** Run one only if you already hold the resource it needs, or accept the procedure below. `vpn` needs no hand-made resource (its `GA_PSK_SECRET` is just a string you choose), so it can run without the procedure.

| optional chain | hand-made resources it needs |
|---|---|
| `container` | VPC, subnet |
| `database` | VPC, subnet, security group |
| `job` | CloudServer, and so VPC, subnet, security group and the server's boot volume |
| `vpn` | none |

**Hand-made prerequisites: create late, record at once, delete in Step W6A.**

1. Create them in the Aruba console or API **after W5 finished**, not before, because they bill from the moment they exist. Name them with a prefix that is **not** `ga-` (for example `window-prereq-`): W6's sweeps look for `ga-*`, and a name that looks like a fixture must not be mistaken for one. I give no create commands: the create paths and bodies were not verified offline for this document.
2. **Record each id the moment you create it**, before doing anything else, so a dead shell cannot lose it. Ids are not secrets. Replace `PASTE-ID`:

   ```bash
   printf 'export GA_VPC_ID=%s\n'        'PASTE-ID' >> ~/.aruba-window.env
   printf 'export GA_SUBNET_ID=%s\n'     'PASTE-ID' >> ~/.aruba-window.env
   printf 'export GA_SG_ID=%s\n'         'PASTE-ID' >> ~/.aruba-window.env
   printf 'export GA_CS_ID=%s\n'         'PASTE-ID' >> ~/.aruba-window.env
   printf 'export GA_PREREQ_BS_ID=%s\n'  'PASTE-ID' >> ~/.aruba-window.env   # the CloudServer's boot volume, if it is a separate resource
   ```

   Record only the ones you actually create.
3. **Step W6A is mandatory if any of those lines exists, and W6 cannot see these resources.** Before creating anything, confirm that no earlier window left some behind:

   ```bash
   grep -Ec '^export GA_(VPC|SUBNET|SG|CS|PREREQ_BS)_ID=' ~/.aruba-window.env   # expect 0 before you create anything
   ```

   A non-zero count here means a previous window's prerequisites may still be running and billing: resolve them with W6A first.

**`GA_PSK_SECRET` and `GA_DB_USER_PASSWORD_B64` are secrets.** They go into `~/.aruba-window.env`, the mode-600 file outside the repo from 0.4, through a silent `read` prompt, so the value is never on a command line, never echoed and never in shell history (the commands are in "Optional chains"). Do **not** type them as `export NAME=value`: a leading space does not keep a line out of history on the operator's machine, as measured (`HISTCONTROL` is unset in `bash -l` and zsh's `HIST_IGNORE_SPACE` is off), so the value would land in plain text in the history file. The same optional-chains step removes them from the file after the chain has run.

### 1.3 The safety property: `git status` stays clean the whole way through

There is no undo step, because nothing is changed. That is the point — verify it rather than trust it:

```bash
source ~/.aruba-window-helpers.sh
tracked_changes     # expect: 0, at any time
```

`tracked_changes` first checks that `tests/ga/chains`, `openapi` and `restdefinitions` all exist, and **refuses (rc 2, a `MISSING PATH` line, no number) if any does not**. The bare `git status --short -- <paths> | wc -l` it replaces printed `0` for a pathspec that matches nothing, so run from the wrong directory it reported success forever: a check that could not fail.

**Expect `0` before, during and after the window.** If it is ever non-zero, or the check refuses, something wrote to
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

### Step W2A: arm the log redaction and prove it can fire (seconds)

Every log below is written through `redact`, so the project id and the token never reach a file. This is the reverse of detecting after the fact: `ga_chain.py` prints project-id URLs in normal operation, so a detector would alarm on every clean run.

```bash
source ~/.aruba-window-helpers.sh
window_guard
```

Expect `GUARD OK: ...`. `window_guard` runs the controls against the live values (a line containing the value must be counted, a line without it must not, and the redactor must remove it), and it **refuses and prints `GUARD FAILED` rather than reporting a leak** if the project id or token is empty. **Stop** on `GUARD FAILED`. `run_chain` calls it again before every chain, and also `eso_fresh` (see W5). Never run `_tok` on its own: it prints the token.

**Why every log pipe below is `| redact | tee -i`.** Ctrl-C goes to every process in the foreground pipeline, not only to Python. A plain `tee` dies at once while `ga_chain.py` is still running its teardown in a `finally` block, and the teardown's next `print` then writes to a closed pipe. Measured on a minimal reproduction carrying `ga_chain.py`'s signal handlers and its print-after-delete ordering (not on `ga_chain.py` itself): with plain `tee` the log kept only the line printed before the interrupt and the teardown output was lost; with `tee -i` the log was complete. `redact` ignores SIGINT for the same reason (checked offline with a pipeline test). **Do not "clean up" the `-i`.**

**Residual risk, stated plainly.** `tee -i` keeps the pipe open; it does not make the teardown interrupt-proof. `scripts/ga_chain.py` at the stack tip contains no `BrokenPipeError` or `except OSError` handler (a `grep` count of 0 for each), and it prints `delete verified: ...` after each delete. If a print ever raises, the teardown stops after the delete in progress and the remaining resources of that chain would not be deleted. That is inferred from the code and the reproduction; no real run was observed stranding anything, so which resources would be left is not stated here. A comment in the script mentions an `atexit` net, but `atexit` is imported and never used, so **do not rely on any such net**. The script fix is separate from this document.

**An interrupt of `run_chain` sets the STOP flag by itself, after the teardown.** `run_chain` (0.5) installs a trap on INT, TERM and HUP for the one pipeline it runs and removes it when the pipeline ends, so nothing lingers in your login shell and `window_clear` has no trap to remove. The order is fixed by how bash treats traps: the trap runs only **after** the foreground pipeline has finished, so `ga_chain.py`'s own handler raises `KeyboardInterrupt`, its `finally:` teardown runs (to the end, if you pressed Ctrl-C once) with `tee -i` still holding the log open, and only then does `run_chain` record `INTERRUPTED <chain> (rc=...)` in the flag. The shell never kills or outruns the script. The trap does one more job that matters as much: without any trap, an **interactive bash 5.x aborts `run_chain` at once** when the chain dies of SIGINT, so the lines that record the flag never run (measured, see 0.5); with the trap the function survives and records it. Because an interactive shell often never receives the signal itself (the chain runs in its own process group), `run_chain` also treats an exit status of 129, 130 or 143 as an interrupt. Step W6 and W7 tell an interrupt from a failure by the word `INTERRUPTED` at the start of the flag line, versus `<chain> rc=N` or `... failure marker`.

**A second Ctrl-C is not absorbed, on purpose.** It reaches `ga_chain.py` directly and raises `KeyboardInterrupt` again inside the `finally:`, which **cuts the teardown short** (measured on the stub: after the second Ctrl-C the remaining teardown lines never printed). The shell could only intercept it by running the chain in its own process group and forwarding the first signal by hand; that is an untested process-group arrangement standing between you and a billable teardown, and I did not build it. So: **press Ctrl-C once and wait** for `== <chain> rc=...` and the `WINDOW STOP: INTERRUPTED` line. If you pressed it twice, the flag is still set, and the rule below applies with full force.

**2026-12-05: this paragraph is correct for `main` today, and PR #185 changes it. Read both.**
The measurement above stands: on the code this runbook was written against, a second Ctrl-C raises
`KeyboardInterrupt` inside the `finally:` and the remaining teardown lines never print. **#185 makes
the first statement of that `finally:` swap the raising handler for one that only records the signal**,
so a second Ctrl-C is counted and the teardown runs to completion, with `main()` reporting how many
signals were ignored. SIGQUIT (Ctrl-\) and SIGKILL are deliberately untouched, so an operator who
truly needs out still has a way.

**The operator rule does not change: press Ctrl-C once and wait.** It is unchanged because the reason
for it never was the raise -- it is that a teardown you interrupted leaves resources whose state you
have not read. **Nothing about the shell half changed, and no signal forwarding was built**, so the
paragraph above this one still describes the only arrangement in play.

**Why this is written as an addition rather than a correction:** until #185 merges, deleting the
measured behaviour would leave this runbook describing code nobody is running. The `(file, ref,
value)` rule applies to prose as much as to line numbers -- a sentence is only true against a ref.

**Limits of the trap, stated plainly.** (1) An interrupt **before** the chain starts (during `window_guard` or `eso_fresh`) is not covered, but nothing billable has been created then. (2) A terminal closing (HUP) or a `kill` (TERM) of the whole group also kills `redact` and `tee`, which ignore only INT, so the log and the teardown output can be lost; the flag is still set in the non-interactive test, but whether a **closed terminal** leaves a shell alive to write it was not tested. (3) A `kill` aimed only at the shell is deferred until the chain ends. (4) A script that catches the interrupt and exits 1 is recorded as an ordinary `rc=1` failure with a flag: still stopped, only not labelled. (5) The trap was tested against a stub of `ga_chain.py`, not against `ga_chain.py` or a real teardown.

**After any interrupted run (Ctrl-C, a closed terminal, a killed shell), do not start the next chain.** For a Ctrl-C through `run_chain` the flag is already set; check with `cat ~/aruba-window-logs/STOP`. If the shell itself died, or the interrupt was outside `run_chain` (a hand-run script), set it yourself: `window_stop "interrupted <chain>"`. Then go to Step W6 and run all of 6.1 to 6.3 by hand, and treat every resource that chain creates as possibly still alive until you have seen a 404 or an absent list entry for it. The saved log may be incomplete; the API is the record.

### Step W2B: `cloudserver`'s two hard prerequisites (seconds; reads the cluster, no Aruba credential)

This is the check Part 0 cannot do (0.6). It is here, before any chain, because the failure it prevents is not "the chain failed". The fixture header says:

> *"REQUIRES a cluster built with WITH_SNOWPLOW=1. CloudServer's update and delete are delegated to Snowplow RESTActions via \*ApiRef; without snowplow and URL_SNOWPLOW the controller hard-errors with "no snowplow client is configured" and the CR wedges on its finalizer with a live billable server behind it."*
>
> *"REQUIRES oasgen-provider >= 0.34.0. The create verb carries a per-verb `oasPath` onto compute-provider_v1.1.json, because the POST exists in NO other document. Below 0.34.0 that field parses and is silently ignored (oasgen#220/#227), and the create resolves against the 1.0 document, which has no POST for this path."*
> — `tests/ga/chains/cloudserver.yaml`, header

So a missed prerequisite leaves **a CR wedged on its finalizer and an hourly server still charging**, which is the worst outcome in this window. The check:

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh
cloudserver_preflight
```

Expect `CLOUDSERVER PREFLIGHT OK`, after four positive lines: a Running snowplow pod, `rdc.env.URL_SNOWPLOW` set, `rdc.env.URL_AUTHN` set, and the oasgen-provider chart version >= 0.34.0. It returns 0 only if **every** item was positively observed; a kubectl or helm that cannot look is a failure, never a pass. `URL_AUTHN` is checked as well because `scripts/pin_verify.sh` documents that setting `URL_SNOWPLOW` alone gets as far as a 401 from snowplow.

**If it fails, do not run `cloudserver`.** Nothing else in the window depends on it: skip that one chain and continue (the Tier B script in W5 runs the same function again and skips `cloudserver` on a failure, so you do not have to remember).

What this does **not** establish, stated plainly. It was run offline against stubbed `kubectl` and `helm` only, never a real cluster. It assumes the stack was installed the way `scripts/pin_verify.sh` installs it: the Helm release is named `oasgen-provider` in `krateo-system` (override with `OASGEN_RELEASE` / `KOG_NS`), snowplow carries the label `app.kubernetes.io/name=snowplow`, and the URLs were set through the chart's `rdc.env` values. A stack built another way fails the check even if it is fine; that fails safe, and is not evidence the server would wedge. It also assumes the chart version equals the oasgen-provider version, which is how `pin_verify.sh` pins it. It does not prove snowplow *answers*, only that a pod is Running.

### Step W3: the path-B probe (read-only, cannot bill)

```bash
run_probe path-b      # window_guard, the probe through redact | tee -i, then path-b.json redacted by us
```

`run_probe` writes the probe's JSON to `path-b.raw.json`, passes it through `redact` into `path-b.json`, checks that the result parses and contains neither the project id nor the token, and only then deletes the raw file. The probe also writes `project_redacted: true` into its own output; that is **the probe's claim, and this runbook does not rely on it**. If the redaction or the parse fails, the raw file is kept (and W7 will flag it); inspect and delete it by hand, and do not attach it anywhere.

The probe runs its own self-test first and refuses to probe if it fails. Every request is a GET on a collection path; nothing is created, modified or deleted, so it is safe to re-run.

Expect:

- `token source: secret default/arubacloud-token (N bytes, value never printed)`
- `probeable with a project id alone : N`, plus a `SKIPPED` list for kinds that need a parent resource
- an outcome tally whose total equals the probed count, and no `WARNING:` line
- `probe path-b rc=0`

**Stop** if `rc` is not 0, if `run_probe` reports a redaction or parse failure, if any `WARNING:` line prints, if the tally is dominated by `UNREAD_*` rows (a 401 or 5xx is not body-shape evidence), or if the token source is not the Secret you expect. Do not start chains on a window where the read-only probe could not read.

*What we learn:* the answer to the 1.8.2 question, and only if the key check produced answers. A kind with no live resource reports `KEYS_UNANSWERED`, which is not agreement, because zero items is not evidence. Read the per-kind `case_mismatch`, `sent_not_declared` and `declared_not_sent` fields. A run that completes with every kind `KEYS_UNANSWERED` has answered nothing about `nodecidr` versus `nodeCidr`; record that explicitly rather than writing "clear". Keep `~/aruba-window-logs/path-b.json` (the copy this runbook redacted and re-scanned; the probe's own `project_redacted: true` is not what makes it safe).

### Step W4: Registry chain (first billable run, the 29th GA kind)

Run the chain whose result matters most first, so a window that dies early still got it. `registry.yaml` builds its own prerequisites (ElasticIp, a 20 GB BlockStorage, VPC and subnet) and is billable, so it needs `--with-billable`. Before anything is created, the preflight checks that every `configurationRef` exists and that every kind has a delete path.

```bash
run_chain registry --with-billable
```

`run_chain` is defined in 0.5; it runs `window_guard`, then `eso_fresh`, then the chain through `redact | tee -i`, and records a STOP if the rc is not 0 **or** the log matches `BAD_RE`.

Expect, in order: `token OK`, `preflight OK`, per-resource create and Ready lines, `drift summary: ...`, `=== teardown (reverse dependency order) ===`, `=== residue check ... ===`, `=== transport census: ... ===`, and `== registry rc=0` with no `WINDOW STOP` line.

**Stop (run no further chain)** if a `WINDOW STOP` line printed, which means any of:

- `PREFLIGHT FAILED`: nothing was created, nothing was billed. Fix what it names, then `window_clear` and re-run W4 only.
- `registry rc` is not 0. Go straight to **Step W6**.
- the log contains a **failure marker** (`BAD_RE`: `run FAILED`, `DELETE(S) UNATTRIBUTED`, an indented `unconfirmed ` or `unattributed ` line, `UNVERIFIED`, `INSTRUMENT DISAGREEMENT`, `WARNING: resources may remain`). The earlier stop condition, "the log contains `unconfirmed` or `unattributed`", could fire on a clean run if any summary line carries those words. In `ga_chain.py` at `cf8019b` (read, not run) they are printed only inside the failure branches, so a clean run is not expected to contain them; I cannot prove that without a run, so the stop condition is now the specific failure markers instead. A false stop costs minutes; a false pass costs money, so the pattern errs toward stopping. Read the hit in W6 before deciding it was false.
- the Registry did not reach Ready. The `size: Small` fix is the claim under test; a failure here is the finding, not a reason to retry blindly.

*What we learn:* whether Registry creates, observes, corrects drift and deletes through the controller, which is the GA bar. A run whose drift summary says `0 corrected` or `skipped` proves create and delete only; do not record the drift bar as met.

### Step W5: remaining chains, cheapest first

Only if W4 returned 0. Billable resources are skipped unless `--with-billable` is passed, so the non-billable tier is the cheap way to exercise the hardening before paying for anything.

- **Tier A, no billable resources:** `compute-keypair`, `network-adoption`, `network-security`, `schedule-metering`, `project-folder`. **Free is not harmless for `project-folder`:** it acts at **account level**, above `${ARUBA_PROJECT}`. It creates a Folder `ga-pf-folder` (`/folders`) and a Project `ga-pf-project` (`/projects`), and during its drift probe renames the folder to `ga-pf-folder-drifted` and expects the controller to put it back (it never touches the folder's account-wide `default` flag, per the fixture). Its residue endpoints are the account-wide collections `/projects` and `/folders`, and the check matches on the names it created, so the real project is not touched. An interrupted run could leave `ga-pf-folder-drifted` or `ga-pf-project` in the **account**, not in the project; both match `ga-*` in 6.2 and 6.3, but a project or folder you create by hand must not be named `ga-*`.
- **Tier B, billable (add `--with-billable`):** `backup-assignment`, `cloudserver-prereqs`, `network-extra`, `peering-route`, `security-key`, `security`, `storage-image`, `storage`, **then `cloudserver` last, and only if W2B passed.** `cloudserver` runs last because its failure mode is the worst one (a wedged finalizer with a billable server behind it, W2B), so a wedge must not strand the chains that would have run after it.

**One script, one flag.** The two tiers used to be two pasted blocks separated by a sentence ("only if that loop finished without a STOP"); a reader who missed the sentence would start billable creates after a failure. Now there is a flag. `run_chain` records a STOP, in the shell and in `~/aruba-window-logs/STOP`, on any non-zero rc, on a failure marker in the log, on a failed `window_guard`, and on a stale ExternalSecret; **and it refuses to start any chain while a STOP exists**, so even a re-pasted block cannot start a billable create. Paste the whole script or none of it:

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh

for c in compute-keypair network-adoption network-security schedule-metering project-folder; do
  run_chain "$c" || break
done

if window_ok; then
  for c in backup-assignment cloudserver-prereqs network-extra peering-route \
           security-key security storage-image storage; do
    run_chain "$c" --with-billable || break
  done
else
  echo "STOP recorded: Tier B NOT started. Go to Step W6."
fi

# cloudserver is last, and has its own gate (W2B). Skipping it is not a failure of the window.
if window_ok && cloudserver_preflight; then
  run_chain cloudserver --with-billable
else
  echo "cloudserver NOT started (a STOP is recorded, or its preflight failed)."
fi

if window_ok; then echo "W5 finished with no STOP."; else echo "W5 STOPPED: $(cat "$(window_stop_file)")"; fi
```

Each `break` still ends its loop, but it is no longer the only thing between a failure and the next billable create: `run_chain` itself refuses. Each chain's teardown runs from a `finally`, so a failure still removes what that chain created; that does not make starting the next chain safe. A Ctrl-C through `run_chain` sets the flag by itself, after the teardown (see W2A, including why a second Ctrl-C is not absorbed); follow the "after any interrupted run" rule there, because the `finally` teardown is not guaranteed to complete (see the residual risk).

**ExternalSecret health, between chains.** The token lasts about an hour and the ExternalSecret refreshes it every 20 minutes (`eso/externalsecret.yaml`), while this window is up to 15 chains of tens of minutes each. `ga_chain.py`'s `api()` re-reads the Secret once on a 401 and replays the call, which **assumes ESO is still running**; with a stalled ESO, teardown DELETEs and the residue check answer 401 and leave fates unknown mid-window. So `run_chain` calls `eso_fresh` before every chain: the `ExternalSecret` named by `$ARUBA_ES` (default: the Secret's name, `arubacloud-token`, which is what `eso/externalsecret.yaml` calls it) must have `Ready=True` **and** a `status.refreshTime` no older than `ESO_MAX_AGE` seconds (default 1800, so it fails if two refreshes were missed). A stalled controller can leave `Ready=True` for a long time, which is why the age is checked as well. If it fails, a STOP is recorded **before** the next chain starts anything. **Limits, stated plainly:** this checks *between* chains, not during one, so a single chain that runs past the token's life is still exposed (the 401 re-read in `api()` is then the only protection); it reads the standard `Ready` condition and `refreshTime` fields, which I did not verify against a live object; and a green check does not prove the Secret's token is accepted by Aruba, which only W2's GET does.

*What we learn:* per chain, the drift line. The hardening is evidenced only where you can see it act: the delete-path preflight ran, drift is reported as `corrected` / `failed` / `skipped` rather than a bare pass, and teardown reported its `unconfirmed` / `unattributed` outcome (in the code at `cf8019b` those two are printed only when non-empty, as a `run FAILED` banner; a clean run is not shown to print `0 unconfirmed`). A chain that exits 0 with drift `skipped` completed; it did not meet the GA bar.

### Optional chains: need account-specific inputs

`container`, `database`, `vpn` and `job` need the extra variables in 0.3. **The default is to skip them.** Run them only after W5 and only if you hold the values; the ids are resources you made by hand (see 1.2), which makes **Step W6A mandatory** afterwards. `container`, `database` and `vpn` are billable and need `--with-billable`.

The ids are in `~/.aruba-window.env` (recorded per 1.2), so sourcing it supplies them. The two secrets also go into that file (mode 600, outside the repo, created under `umask 077` in 0.4), written by a silent `read` prompt so the value is not echoed, not on a command line and not in history. They are removed from the file again right after the chain.

```bash
source ~/.aruba-window.env
run_chain container --with-billable     # needs GA_VPC_ID, GA_SUBNET_ID
run_chain job                            # needs GA_CS_ID

# database: needs GA_VPC_ID, GA_SUBNET_ID, GA_SG_ID and the password, base64-encoded.
read -rsp 'database user password: ' v; echo
printf 'export GA_DB_USER_PASSWORD_B64=%q\n' "$(printf '%s' "$v" | base64 | tr -d '\n')" >> ~/.aruba-window.env; unset v
source ~/.aruba-window.env
run_chain database --with-billable

# vpn: needs only the pre-shared key, and no hand-made resource.
read -rsp 'vpn pre-shared key: ' v; echo
printf 'export GA_PSK_SECRET=%q\n' "$v" >> ~/.aruba-window.env; unset v
source ~/.aruba-window.env
run_chain vpn --with-billable

# remove both secrets from the file and the shell, whatever the chains returned
grep -Ev '^export GA_(DB_USER_PASSWORD_B64|PSK_SECRET)=' ~/.aruba-window.env > ~/.aruba-window.env.new && mv ~/.aruba-window.env.new ~/.aruba-window.env
unset GA_DB_USER_PASSWORD_B64 GA_PSK_SECRET
grep -Ec '^export GA_(DB_USER_PASSWORD_B64|PSK_SECRET)=' ~/.aruba-window.env   # expect 0
```

The file is created under `umask 077` in 0.4, and `mv` keeps the new file's own mode, so run `umask 077` in this shell first. The chains in this block were not run (they need the live account). The `read -s`, `%q`, `base64`, `source` and `grep -Ev` mechanics were run offline under bash on macOS with dummy strings containing spaces, `$` and `'`, and the values round-tripped; that test fed `read` from a pipe, not a terminal, so the interactive prompt itself was not exercised. Whether a chain accepts a given password or key is not checked here. A secret is also **not** in `redact`'s pattern set (only the project id and the token are), so it is **not** scrubbed from a log if a chain were to print it: do not assume it is. If you stop between the `printf` and the removal line, remove the lines by hand before you close the window; W7 counts them.

These use `run_chain`, so they too refuse while a STOP is recorded and run the ExternalSecret check first. `ga_chain.py` refuses to start, before any network call and before any create, with `needs these vars supplied from the environment: ...` if one is missing. That refusal is cheap and safe.

### Step W6: teardown and verify (NOT OPTIONAL, even if everything printed rc=0)

Money depends on this step. Each chain verifies its own teardown, but you must independently confirm that nothing this window created is still alive, using ground truth (the API and the cluster), not the scripts' own summaries.

**First, make sure this shell has its variables.** A new terminal has none, and the checks below would then look at nothing:

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh
test -n "$KUBE_CONTEXT" && test -n "$ARUBA_PROJECT" && echo VARS-SET
test -f ~/aruba-window-logs/STOP && { echo "STOP recorded:"; cat ~/aruba-window-logs/STOP; }   # why the window stopped, if it did
```

Expect `VARS-SET`. **Stop** if it does not print.

> [!WARNING]
> **A green W6 does not mean nothing is left running.** The sweeps below match `ga-*` names (6.2) and read each chain's own `residue:` block (6.3). A resource you created by hand as an optional-chain prerequisite (1.2) is named outside `ga-*` and is in no chain's `residue:` block, so **W6 cannot see it**. Those are deleted and verified in **Step W6A**, which is mandatory whenever `~/.aruba-window.env` holds any recorded prerequisite id. Do not close the window on W6 alone.

**6.1 Scan the logs for the bad words:**

```bash
window_guard && {
  grep -nE "$BAD_RE" ~/aruba-window-logs/*.log | redact          # failure markers: any hit is a stop
  echo "--- informational: residue attempts that saw a leftover (may have resolved on a later attempt)"
  grep -nE 'leftover:|leftover \(id|leftovers = [1-9]' ~/aruba-window-logs/*.log | redact
}
```

The logs were redacted when written, and the output is passed through `redact` again, so a hit cannot print the project id or the token (a log that predates W2A, or a line from outside a chain, is covered by the second pass). **Expect the first list to be empty on a clean run.** That is a claim from reading `ga_chain.py` at `cf8019b`, not from a run: `unconfirmed` and `unattributed` are printed only in the failure branches, there as indented `unconfirmed  Kind/name: url` lines and a `run FAILED` banner. The earlier version of this step said a clean run prints those words as zero counts and told you to read every hit; the first half was not supported by the code, and the bare word `leftover` is not a failure marker either (a clean run prints `attempt N: leftovers = 0`), which is why `BAD_RE` omits it. Any hit in the first list is a real failure to read in full; the second list is context, since an early attempt can see a leftover that a later one does not.

**6.2 No fixture CRs left in the cluster:**

```bash
all=$(kubectl --context "$KUBE_CONTEXT" get crd -o name 2>/dev/null) || echo "CANNOT LOOK: kubectl get crd failed"
crds=$(printf '%s\n' "$all" | grep 'arubacloud.ogen.krateo.io')
ncrd=$(printf '%s\n' "$crds" | grep -c .)
seen=0; fail=0; nhit=0
for crd in $crds; do
  out=$(kubectl --context "$KUBE_CONTEXT" get "$crd" -A --no-headers 2>/dev/null) || { fail=$((fail+1)); continue; }
  seen=$((seen + $(printf '%s\n' "$out" | grep -c .)))
  hits=$(printf '%s\n' "$out" | grep -E ' ga-' | sed "s|^|${crd#*/}: |")
  if [ -n "$hits" ]; then printf '%s\n' "$hits"; nhit=$((nhit + $(printf '%s\n' "$hits" | grep -c .))); fi
done
echo "CRDs scanned: $ncrd | CRDs that failed to list: $fail | CRs seen: $seen | ga-* CRs: $nhit"
if [ "$ncrd" -eq 0 ] || [ "$fail" -gt 0 ]; then echo "CANNOT LOOK: this is NOT a clean result"
elif [ "$nhit" -eq 0 ]; then echo "NO ga-* CRs REMAIN"
else echo "ga-* CRs REMAIN: delete or investigate each"; fi
```

Expect a non-zero `CRDs scanned` (compare it with the number of kinds you expect), `failed to list: 0`, and then `NO ga-* CRs REMAIN`. A wrong context, an expired credential or an RBAC denial now ends in `CANNOT LOOK`, never in the all-clear: a CRD count of 0 or any CRD that fails to list is a failure, not a pass. `CRs seen` may legitimately be 0 on a clean cluster. The verdict logic was exercised offline against a stubbed `kubectl` (broken, clean, a `ga-*` hit, one failing list); the real command was not run. Every fixture is named `ga-*` (all 56 resources across the 19 chain files, as measured by the reviewer), so the filter is sound. A CR stuck in `Deleting` may still be holding an upstream resource.

**6.3 No resources left upstream.** Two reads, and neither is independent of the scripts.

First, list every collection the chains themselves checked and report any `ga-*` entry in it. `sweep_residue` takes each chain file's `residue:` paths, substitutes the project id **inside the process** (it never prints it; paths are shown as `<PROJECT>`), sends a GET with the token read from a file descriptor rather than an argument, and refuses to follow a redirect (the API root redirects cross-origin, and a followed redirect would forward the token):

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh   # a new shell has neither
window_guard && sweep_residue
echo "sweep rc=$?"
```

Expect `NO ga-* ENTRIES in the N collections read` and `sweep rc=0`. rc 1 means a `ga-*` entry remains (listed by name); **rc 2 is `CANNOT LOOK`**: an unreadable collection (401, 5xx, a redirect, or more entries than one page returned) is never counted as clean, and neither is zero collections read. `SKIPPED` lines are child collections such as `.../kaas/${id:...}/backups` (their parent id is gone with the parent) and are **not looked at**.

**This is not independent ground truth, and I will not pretend it is.** It reads the same `residue:` lists that `ga_chain.py` checked, with the same token source and the same `api-version=1.0`, so a collection no chain lists is invisible to both, and a bug in how a path is written would be shared. What it does differ in: it is separate code run after the fact, it keys on the **name** prefix `ga-` rather than on the ids the chain recorded (so it catches a leftover whose id was never captured, and cannot tell a leftover from a pre-existing `ga-*` resource), and it reads the **final** state rather than retrying. A resource created by hand in the console is outside every one of these. It was run offline only against a local stub server, never the real API.

Second, the probe again as a plain read-only sweep, kept for the record and compared with W3:

```bash
run_probe path-b-after
```

This answers "did the API still answer on every collection the probe covers", which `sweep_residue` does not. I did not verify that the probe's output names `ga-*` entries, so **do not read a clean probe as evidence that nothing is left**; only `sweep_residue` and the by-id GETs below speak to that. (The earlier version piped this through `| tail -20`, which discarded the rc and printed unredacted output; `run_probe` keeps the rc and redacts.)

**If anything is reported unconfirmed or unattributed, or a `ga-*` object remains:**

- `unconfirmed  Kind/name: <url>`: the DELETE was not proven. **Treat it as billing.** GET that URL yourself; if it still answers 200, delete it by hand in the console or API, and record that the controller did **not** do it.
- `unattributed`: the resource is gone but this controller is not proven to have removed it (removed by hand, or by a parent cascade). Nothing is billing; this is an *evidence* failure. Do not record that kind's delete as proven.
- A CR stuck in `Deleting`: the vendor's `Deleting` state can strand a CR for days, and the error in its condition can be a stale cache rather than a live reading. Do not trust the condition; GET the upstream URL.
- A token that expired mid-run makes every delete and the whole residue check answer 401, leaving fates unknown. Refresh the token (W1) and re-check by hand.
- **Do not close the window until every billable resource's fate is a positive observation (404, or absent from the list), not an absence of error.**

### Step W6A: delete the hand-made prerequisites (MANDATORY if you recorded any)

Separate from W6 because W6 cannot see these resources. Run it after the last optional chain, whether or not any chain passed.

First list what is recorded (ids are not secrets):

```bash
grep -E '^export GA_(VPC|SUBNET|SG|CS|PREREQ_BS)_ID=' ~/.aruba-window.env
```

If this prints nothing, you recorded no prerequisite and W6A is done. Anything printed **must** be deleted below. Also open the console and look for anything named `window-prereq-*` (or whatever prefix you used) that is **not** in this list: an id you created but never recorded is invisible to every check in this document.

Delete in reverse dependency order (server, its boot volume, security group, subnet, VPC), by id. This helper sends the token to curl on stdin, prints only the status code, and never prints the project id. It is **not tested**: it was written without credentials, and whether each kind's DELETE answers at `api-version=1.0` (the version `ga_chain.py` uses for its own requests) or needs `1.1` is unverified; the CloudServer is the likeliest to differ. A `4xx` is a reason to delete in the console, not to retry blindly.

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh   # a new shell has neither
test -n "$ARUBA_PROJECT" && test -n "$KUBE_CONTEXT" && echo VARS-SET   # expect VARS-SET
api () {   # api METHOD PATH-AFTER-PROJECT  ->  prints "HTTP <code>" only
  local t; t=$(_tok) || return 1
  printf 'header = "Authorization: Bearer %s"\n' "$t" | \
    curl -sS -o /dev/null -w 'HTTP %{http_code}\n' -K - -X "$1" \
    "${ARUBA_API:-https://api.arubacloud.com}/projects/${ARUBA_PROJECT}/${2}?api-version=${API_VERSION:-1.0}"
}
gone () { api GET "$1"; }   # expect HTTP 404 after deletion
```

For each id that is set, delete, then poll until it reads `HTTP 404`. A delete is accepted before it is finished, and a parent refuses to go while a child remains:

```bash
[ -n "$GA_CS_ID" ]         && { echo "CloudServer $GA_CS_ID";      api DELETE "providers/Aruba.Compute/cloudServers/$GA_CS_ID"; }
[ -n "$GA_PREREQ_BS_ID" ]  && { echo "BlockStorage $GA_PREREQ_BS_ID"; api DELETE "providers/Aruba.Storage/blockStorages/$GA_PREREQ_BS_ID"; }
# wait for the server and volume to read 404 before the next lines
[ -n "$GA_SG_ID" ]         && { echo "SecurityGroup $GA_SG_ID";    api DELETE "providers/Aruba.Network/vpcs/$GA_VPC_ID/securityGroups/$GA_SG_ID"; }
[ -n "$GA_SUBNET_ID" ]     && { echo "Subnet $GA_SUBNET_ID";       api DELETE "providers/Aruba.Network/vpcs/$GA_VPC_ID/subnets/$GA_SUBNET_ID"; }
# wait for the security group and subnet to read 404 before the next line
[ -n "$GA_VPC_ID" ]        && { echo "Vpc $GA_VPC_ID";             api DELETE "providers/Aruba.Network/vpcs/$GA_VPC_ID"; }
```

The paths are copied from the URL shapes in `tests/ga/chains/cloudserver.yaml` (`/projects/${PROJECT}/providers/Aruba.Compute/cloudServers`, `.../Aruba.Storage/blockStorages`, `.../Aruba.Network/vpcs/.../subnets` and `.../securityGroups`). Then verify each one, repeating until all read 404:

```bash
[ -n "$GA_CS_ID" ]        && { echo -n "CloudServer:   "; gone "providers/Aruba.Compute/cloudServers/$GA_CS_ID"; }
[ -n "$GA_PREREQ_BS_ID" ] && { echo -n "BlockStorage:  "; gone "providers/Aruba.Storage/blockStorages/$GA_PREREQ_BS_ID"; }
[ -n "$GA_SG_ID" ]        && { echo -n "SecurityGroup: "; gone "providers/Aruba.Network/vpcs/$GA_VPC_ID/securityGroups/$GA_SG_ID"; }
[ -n "$GA_SUBNET_ID" ]    && { echo -n "Subnet:        "; gone "providers/Aruba.Network/vpcs/$GA_VPC_ID/subnets/$GA_SUBNET_ID"; }
[ -n "$GA_VPC_ID" ]       && { echo -n "Vpc:           "; gone "providers/Aruba.Network/vpcs/$GA_VPC_ID"; }
```

Every line must read `HTTP 404`. A `200` is a live, billing resource; a `401` or `403` is an expired token (W1) and **proves nothing**; a `000` or connection error is no observation. Treat anything but `404` as still alive. An optional hand-made resource that has a child outside this list (for example a VPC with a subnet you added by other means) will refuse its delete: find the child in the console.

Only when every line reads `HTTP 404`, remove the recorded ids so the next window starts at 0 (1.2):

```bash
umask 077
grep -Ev '^export GA_(VPC|SUBNET|SG|CS|PREREQ_BS)_ID=' ~/.aruba-window.env > ~/.aruba-window.env.new && mv ~/.aruba-window.env.new ~/.aruba-window.env
grep -Ec '^export GA_(VPC|SUBNET|SG|CS|PREREQ_BS)_ID=' ~/.aruba-window.env   # expect 0
```

### Step W7: close out

```bash
source ~/.aruba-window.env; source ~/.aruba-window-helpers.sh   # a new shell has neither
test -n "$ARUBA_PROJECT" && test -n "$KUBE_CONTEXT" && echo VARS-SET   # expect VARS-SET
tracked_changes                         # Part 1.3 — expect 0, nothing was edited; refuses if a path is missing
git status --short                      # expect only: ?? scripts/path_b_probe.py
grep -cF -e 'export GA_VPC_ID=' -e 'export GA_SUBNET_ID=' -e 'export GA_SG_ID=' -e 'export GA_CS_ID=' -e 'export GA_PREREQ_BS_ID=' ~/.aruba-window.env   # expect 0: W6A done
grep -cF -e 'export GA_DB_USER_PASSWORD_B64=' -e 'export GA_PSK_SECRET=' ~/.aruba-window.env   # expect 0: no secret left in the file
ls ~/aruba-window-logs/*.raw.json 2>/dev/null   # expect nothing: a kept raw probe file means a redaction failed
```

(`grep -cF` with several `-e` patterns is a fixed-string match: no pattern is read as a regex. The earlier `^export` anchor is gone, so a comment line that merely contains one of those strings would also count; the file holds none.)

**Stop** if `VARS-SET` did not print: the scan below would be running on empty values (it refuses, but fix the shell first). Then scan every kept log for the project id **and** the token. The scan refuses to run on an empty value and proves it can fire first, so a count of 0 means something:

```bash
window_guard && {
  n=0; bad=0
  for f in ~/aruba-window-logs/*; do
    [ -f "$f" ] || continue
    n=$((n+1))
    TOK=$(_tok); p=$(leaks_in ARUBA_PROJECT < "$f"); t=$(leaks_in TOK < "$f"); unset TOK
    [ "$p" = 0 ] && [ "$t" = 0 ] || { bad=$((bad+1)); echo "LEAK  $f  project-lines=$p token-lines=$t"; }
  done
  echo "scanned $n file(s), $bad with a leak"
  [ "$n" -gt 0 ]
}
```

Expect `scanned N file(s), 0 with a leak` with N above 0 (the last test fails if the directory was empty, so an empty scan cannot read as clean). A `LEAK` line prints only the file name and counts, never the value. This scan covers the token **as it is now**: the token rotates about hourly, so a value that was current earlier in a long window and has since been replaced is not matched. A chain that prints the token is not expected, and this was not checked in the scripts. A leak means: do not attach that log anywhere. Then record the probe's key-check outcome per kind, the Registry result, and the per-chain drift tallies. Where a measurement was skipped or unanswered, say so; do not record it as clear.

---

## Step order at a glance

| # | Step | Fails in | Credential | Stop if |
|---|---|---|---|---|
| 0.2 | compile and both self-tests | seconds | no | any arm count other than 31 and 37 |
| 0.1 | pinned worktree (`cf8019b`, `985007a`; needs network) | seconds | no | a missing `*-PINNED` marker or a dirty tree |
| 0.3 | chain census (19 files / 18 empty); `cloudserver` header still has 2 `REQUIRES` | seconds | no | any other count |
| 1.1-1.3 | export `GA_PROJECT` + `ARUBA_PROJECT`; confirm no tracked file changed | seconds | no | `git status` on tracked content is not empty |
| W1 | token key present | seconds | yes (HUMAN ONLY if absent) | no `token` key |
| W2 | one authenticated GET | seconds | yes | not HTTP 200 |
| 0.5 | install and self-test the log helpers (dummy values) | seconds | no | any outcome other than the three expected |
| W2A | arm redaction, prove the scans can fire | seconds | yes (reads the token) | `GUARD FAILED` |
| W2B | `cloudserver` prerequisites: snowplow + `URL_SNOWPLOW`, oasgen-provider >= 0.34.0 | seconds | no (cluster read) | `CLOUDSERVER PREFLIGHT FAILED`: skip `cloudserver` only |
| W3 | path-B probe (read-only), JSON redacted on the way out | about a minute | yes | rc not 0, `WARNING:`, mostly `UNREAD_*`, a redaction failure |
| W4 | Registry chain `--with-billable` | tens of minutes | yes, bills | a `WINDOW STOP` line: rc not 0, a `BAD_RE` marker, a stale ExternalSecret; or not Ready |
| W5 | other chains, non-billable first, `cloudserver` last; one flag, `run_chain` refuses after a STOP | tens of minutes each | yes, bills | the first `WINDOW STOP` |
| W6 | teardown and verify (6.3 is not independent of the scripts) | minutes | yes | any failure marker, `sweep_residue` rc 1 or 2: act before anything else |
| W6A | delete hand-made optional-chain prerequisites by id, verify 404 | minutes | yes | any id not reading `HTTP 404`; mandatory if any id is recorded |
| W7 | close out: nothing tracked changed, no recorded ids, project-id and token scan of logs, record results | seconds | yes (reads the token) | `git status` not empty, a `LEAK` line, or `scanned 0 file(s)` |
