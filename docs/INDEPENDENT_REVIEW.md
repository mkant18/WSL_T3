# Independent code review

`independent-code-review` is an advisory, callable skill. The existing prompt shim
hints it for feature/fix, review, and completion requests. It does not automatically
spawn reviewers in a hook or block git/deployment commands. Activation happens only
through the normal PR/merge/sync process; no always-loaded instruction changes.

- tier0 = scratch/local/for-now (only independent code review)
- tier1 = PR/internal merge (independent review + integration tests)
- tier2 = shipping/production/exposed (all three: review + integration tests + security review)

This unit supplies the independent review only. Integration and security gates stay
with their owners. Git remote presence alone does not imply production scope.

## Invocation

Write the original request/acceptance criteria to a spec file outside the source
repository, pin a base commit, and prepare a bounded packet:

```bash
uv run python -m wsl_t3.independent_review --root /path/to/repo \
  --base BASE_SHA --spec-file /path/to/spec.txt --untracked new-source.py --context caller.py
```

Exit 0 means the packet is complete; exit 2 means omitted paths or missing spec.
The JSON captures base/target bytes, modes, index identity, spec and a packet hash.
Nonignored untracked files require individual allowlisting. Linked/binary/oversized
and common credential paths are explicit omissions. This is a conservative filter,
not a comprehensive secret detector: inspect the packet before sending to a model.
Freeze necessary tracked callers/contracts with repeatable `--context PATH`. Their
base, index and worktree bytes are budgeted and hashed with the packet. Reviewers
request missing context as incomplete; re-prepare rather than inspect live source.

Spawn a fresh reviewer with no inherited history and only this packet. Record actual
host session identity independently of the reviewer's returned JSON. Same-provider
review is valid. Neither the skill nor this helper technically sandboxes model tools.
If the host cannot establish read-only scope and clean history, report unavailable.

The helper is Python stdlib only, with no model/API dependency:

```python
from wsl_t3 import config, independent_review as review

packet = review.prepare(repo, base_sha, spec, untracked=['new-source.py'], context=['caller.py'])
# Host launches a fresh reviewer, obtains receipt JSON, and records provenance.
provenance = {'author_session_id': author_id,
              'reviewer_session_id': actual_reviewer_id, 'history': 'none'}
# Re-prepare after review; reject if files/spec changed while review ran.
current = review.prepare(repo, base_sha, spec, untracked=['new-source.py'], context=['caller.py'])
errors = review.validate(current, receipt, provenance)
if errors:
    raise ValueError(errors)
path = review.record(config.load()['paths']['state_dir'], current, receipt, provenance)
```

`validate` checks identity, clean host provenance, full coverage and finding schema;
a valid findings receipt can still contain defects. `ready(receipt, tier, triage)`
is only a triage check after validation, never a replacement for it or sibling gates.
A claimed fixed defect requires a fresh cold review of the new snapshot. Record
triage using `append_triage(state, packet_hash, row)`; rejected/deferred rows require
reasons, fixed rows require `fix_snapshot`. Keep receipts local. They contain findings
and paths, not the full code packet. No automatic retention cleanup is installed.

The skill owns task-wide call/token/timeout budgets; this helper validates evidence,
not model billing or job scheduling. Tier0 allows one call; tier1/2 allow two calls
including recheck. No silent retry, context inheritance, model substitution or pass
on provider outage. Explicit user skip remains visible as unreviewed.

## Validation and rollout

```bash
bash scripts/verify.sh
uv run python scripts/verify_independent_review_router.py
```

The first command is hermetic and includes receipt/stage/opt-out/token-budget tests.
The second is an **online**, opt-in Jev acceptance check for tier0/tier2 discovery,
using a temporary index containing the candidate and the current skill catalog.
It never installs a skill or rewrites the live index. Outages/degraded fallback
fail visibly; BM25 candidates are not successful selection.

Pilot ten tier0 changes before enabling enforced receipt checks. Measure useful
findings, escaped defects and latency across 30 reviews before stronger enforcement.
Current version is advisory even at tier2 and never declares a release safe by itself.
Rollback via the ordinary revert PR and sync; no receipt deletion is necessary.

Staged application accepts `SKILL.draft.md` and full `prompt_practices.yaml` only.
The helper, tests, docs and router acceptance script must travel in the implementation
PR: `wsl-t3 apply` does not copy arbitrary staged source files. The design proposal
remains in `staged/2026-12-16-musketeer-independent-review/PLAN.md` in the live repo.
