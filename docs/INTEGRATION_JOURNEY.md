# Customer journey evidence (opt-in)

`integration-journey` is a router-selectable skill for tier1 PR/internal merge and
tier2 shipping/production/exposed work. tier0 scratch/local/for-now adds no
required integration work. Scoped prose-only docs changes may skip with a reason.
Useful unit tests and existing verification commands remain required.

The existing verification shim practice carries tier-qualified guidance; the
`integration_delivery` intent suggests the skill for delivery/proof requests.
This is observe mode: normal skill routing still decides what to load. No global
router thresholds, CLAUDE.md rules, CI requirements or installed skills change.
Stage/risk is assessed from task intent and the diff by the skill; the shim's
patterns are hints, not an authoritative classifier. Explicit deployment intent
outranks local-prototype wording. Other musketeers can reuse the same receipt.

## A runnable local example

Run from a disposable clone/worktree with an initial commit, Python available,
and `.evidence/` ignored. These commands use this repository's real disk fixture.
They are a refactor sensitivity demonstration, not proof of external integrations.
Save this as `contract.json` before running; inputs must stay stable across runs:

```json
{
  "tier": "tier1",
  "stage": "PR/internal merge",
  "reason": "record survives a fresh CLI process",
  "mode": "refactor",
  "env_names": [],
  "config_files": [],
  "journeys": [{
    "id": "record",
    "requirements": ["R1"],
    "actor": "CLI user",
    "initial_state": "empty store",
    "entrypoint": "python fixtures/integration_journey/cli_app.py",
    "actions": ["write", "restart and read", "reject missing record"],
    "boundaries": ["CLI subprocess", "real filesystem"],
    "test": "fixtures/integration_journey/cli_app.py",
    "mocks": [],
    "gaps": [],
    "assertions": [
      {"id": "persist", "outcome": "happy", "expect": "exact record read after restart"},
      {"id": "reject", "outcome": "negative", "expect": "missing record exits 3"}
    ]
  }]
}
```

```bash
wsl-t3 journey run --contract contract.json --receipt .evidence/demo.json \
  --phase base --base HEAD -- python3 fixtures/integration_journey/cli_app.py
# exit 0, status pass: runs in a disposable detached checkout of HEAD
BROKEN_JOURNEY=1 wsl-t3 journey run --contract contract.json \
  --receipt .evidence/demo.json --phase sensitivity -- python3 fixtures/integration_journey/cli_app.py
# expected exit 1, status fail: deliberately broken persistence is detected
wsl-t3 journey run --contract contract.json --receipt .evidence/demo.json \
  --phase green -- python3 fixtures/integration_journey/cli_app.py
wsl-t3 journey check --receipt .evidence/demo.json --tier tier1
# both exit 0, status pass; the check never executes commands
```

Use an absolute interpreter from the existing environment if the command needs
packages; the baseline checkout does not install dependencies or copy a `.venv`.
Baseline Python imports prefer its `src/` and root over editable installations.
An absolute script path can accidentally target the changed checkout: use relative
repo entrypoints for baseline/red, and review the recorded execution cwd/argv.

## Test output and contract

The command receives `WSL_T3_JOURNEY_RESULTS`, a unique **output** path in the run's
owned evidence directory. Write JSON there after actual assertions and cleanup:

```json
{"assertions":[{"id":"persist","status":"pass"},{"id":"reject","status":"pass"}],"cleanup":"pass"}
```

All assertion IDs must match the contract exactly, once each. Assertions are
business outcomes, not checks that a mock was called. Successful runs require
exit 0 plus all assertions passing; failed behavioral probes require nonzero exit
and at least one named failed assertion. Empty/missing results, zero tests, hidden
skips, gaps, required mocks and failed cleanup cannot establish a journey pass.
The tester remains responsible for writing honest and meaningful assertions.

- `mode: change`: `--phase red --base <commit>` runs on that actual commit, then
  `--phase green` runs on the current tree. Explicit `test_files: ["tests/probe.py"]`
  copies only the selected test files into the baseline before running. The first
  run pins `--base`; later runs inherit it unless explicitly overridden. Do not
  list production code; review that list. Run commands relative to the checkout.
- `mode: refactor`: passing `base`, failing `sensitivity`, passing final `green`.
  Baseline and red worktrees are removed even after ordinary command failure.
- `tier2` additionally requires a nonempty `release_build` identity in the
  contract. Describe the representative environment and cover each changed
  critical journey; the helper cannot discover missing customer requirements.
- `env_names` declares environment inputs whose values affect correctness;
  `config_files` declares ignored config inputs. Only a combined SHA256 fingerprint
  is recorded, never their values. The caller must declare relevant ignored or
  external configuration; no generic tool can infer it reliably. Do not publish
  receipts containing hashes of sensitive low-entropy configuration.
- Receipt schema version 1 contains tier/stage/reason in `contract`, actual repo
  root/head/input hash, resolved base SHA, contract hash and every run's argv,
  timestamps, execution cwd/head, exit code, artifact hashes and truncation flags.
  The current checkout's tracked+untracked nonignored contents/modes/symlink targets
  must remain unchanged across capture and check. Submodules require a separate
  explicit gate and are blocked by this helper. A fresh committed head needs new
  proof. Runtime environment/build changes need new proof too.

One writer per receipt is enforced with an exclusive `.lock` file. A crashed
writer may leave that lock: inspect its PID before explicitly removing it.

The helper refuses to overwrite evidence for changed inputs, base or contract;
choose a new receipt path and disclose prior failures. Unexpected failed green
runs remain incomplete even if a retry passes. A receipt records test execution,
not semantic correctness, trustworthiness of the agent, or tamper-proof provenance.
An independent reviewer must inspect assertions, carried test files and coverage.

## Budgets and cleanup

No new runtime dependencies. Default command deadline 300 seconds, maximum 900.
Each stream is drained with at most 1 MiB retained, and truncation is recorded.
The owned run tree has a 20 MiB admission budget; archive it explicitly rather
than deleting existing evidence automatically. Do not log credentials, environment
values or private customer data: raw output is captured, not magically redacted.
Use a disk-backed evidence directory; the helper does not install services or
browsers. Results must be ≤1 MiB. Receipt and logs stay local unless you publish.

On POSIX, commands run in a new process group; the helper kills only that owned
group at normal exit/timeout so background descendants cannot retain pipes or
leak a server. Tests must clean their own database/accounts. On Windows only the
immediate process is terminated: run tests that manage their own child cleanup or
use CI with suitable isolation. Hard process termination/power loss can leave a
baseline worktree: inspect the recorded evidence directory and `git worktree list`
before explicitly removing that owned worktree. No automatic broad cleanup.

Exit codes: run 0 pass, 1 failure/incomplete, 2 blocked (missing executable,
timeout, invalid environment/contract). Check 0 complete current proof, 1
stale/invalid/incomplete, 2 most recent execution blocked. An invalid contract is
rejected before spawning. Failed/blocked spawned runs still write receipts.

## Opt-in Stop hook

Set `WSL_T3_JOURNEY_RECEIPT` to a receipt path (relative paths resolve from hook
cwd), optionally `WSL_T3_JOURNEY_TIER=tier1|tier2`. It checks even clean committed
work and untracked changes. `tier0` skips this additional check. The hook never
runs commands from evidence, and keeps the existing recursion protection,
three-block cap and explicit `WSL_T3_STOP_VERIFY_CMD=off` bypass. Unsupported host
Stop hooks do not provide enforcement. A passing journey receipt does not run the
repo's broader verify command; run that separately before completion.

Defaults remain unchanged without the receipt variable. Hook internal errors
stay fail-open; CI must rerun proof for any future mandatory merge gate. Mandatory
CI is deliberately deferred until 10 tier1 and 5 tier2 changes establish useful
coverage, ≥95% routing precision and ≤5min median tier1 overhead. Disable the hint
or unset the receipt variable for immediate rollback; revert/sync the PR normally.

## Acceptance

```bash
bash scripts/verify.sh
uv run pytest -q tests/test_journey.py tests/test_integration_journey_routing.py
uv run wsl-t3 shim review --candidate harness/prompt_practices.yaml
uv run wsl-t3 shim verify
WSL_T3_JOURNEY_LIVE_ROUTE=1 SKILLROUTE_CACHE_TTL=0 \
  uv run pytest -q -s tests/test_integration_journey_routing.py -k live_skill_route
```

Offline verification uses a local ranker stub only for real gateway protocol
coverage. The explicit live gate uses the real catalog plus candidate skill and
real Jev responses. Unavailable credentials/network blocks that acceptance rather
than substituting a stub. It prints raw routing responses and tier1/tier2
selection lines, checking paraphrases and negatives too. The canonical tier1/tier2
prompts go verbatim; terse delivery paraphrases include the actual tier-qualified
shim requirement as context, without naming the candidate skill. Bare PR requests
can be crowded out by PR tooling, so callers should preserve that injected
requirement when routing. Negatives receive no integration context. Classifier misses must
be reported; do not reduce global thresholds to make this one skill win.
