# Security review implementation evidence

**7 pass, 2 partial.** Partial items are host-driven review/budget enforcement
and deployment/live activation. This is implementation evidence, not a shipping
security attestation. No production deployment, live sync, or new credentials.

## Request

User: “Ok, implement the plan please” and “Continue where you left off.”
Source plan: `staged/2026-12-16-musketeer-security-review/PLAN.md` in the original
checkout (local staged proposals are intentionally ignored by Git).

## Claims

| ID | Observable requirement | Evidence / test | Screenshot | Status |
|---|---|---|---|---|
| R1 | Callable security unit uses deterministic checks plus selective full review | `test_security_review.py::test_cli_exit_codes`; CLI `security assess/check/validate`; skill | N/A: CLI | pass |
| R2 | tier0 has no implicit model/audit; real risk escalates tier; explicit audit overrides scratch | `test_tier0_guard_does_not_escalate_or_audit`, `test_permission_endpoint_and_auth_escalation`, `test_explicit_audit_overrides_staged_tier0_guard_only` | N/A: CLI | pass |
| R3 | Credentials, schema, seven review areas, blockers, stale evidence and waivers are checked | `test_staged_secret_cannot_be_hidden_by_unstaged_cleanup`, `test_foreign_tenant_finding_cannot_self_clear_blocker`, `test_stale_digest_and_malformed_findings_fail_closed`, `test_waiver_expiry_digest_and_secrets` | N/A: CLI | pass |
| R4 | Router selects tier2, excludes tier0; degraded routing never loads | `test_security_router.py`; installed gateway live smoke prints `PASS: skill_route tier2 selected; tier0 excluded`; temporary catalog only | N/A: protocol | pass |
| R5 | Reports and packets withhold recognized secrets; dangerous paths/output are bounded | `test_truncated_private_key_diff_bodies_never_leave_packet`, `test_contaminated_reviewer_finding_is_not_retained`, `test_symlinked_ancestor_cannot_escape_repo`, `test_subprocess_output_budget_is_enforced_while_running` | N/A: CLI | pass |
| R6 | Opt-in commit guard scans actual index; lightweight CI checks committed tree | `test_real_commit_guard`; actual staged check: zero findings; actual `--base main --head HEAD --deterministic-only`: exit 0, full review still incomplete | N/A: CLI | pass |
| R7 | Zero runtime dependencies added; normal apply remains isolated; known blind spots fail visibly | `test_harness.py::test_security_skill_apply_is_isolated`; `test_subdirectory_invocation_cannot_bypass_credentials`, `test_unrelated_native_auditor_cannot_clear_other_dependency_changes`, `test_git_attributes_cannot_hide_risk_as_binary_diff`; pyproject/lock unchanged | N/A: CLI | pass |
| R8 | Full LLM review and its token/time/spend budgets use the host's configured independent reviewer | Skill/prompt/schema implemented; validation tested. This CLI deliberately has no model SDK. Actual downstream host invocation and budget enforcement not exercised. | not run | partial |
| R9 | Phased rollout, rollback and shipping enforcement | Docs, opt-in hook and lightweight verify CI implemented. No deployment workflow exists here; downstream shipping must call validate. Main/live harness remains unchanged. | not run | partial |

Test paths above are under `tests/`. This feature has no GUI. No screenshots were
captured or fabricated from transcripts. Reproducible CLI/protocol assertions
provide the real-run evidence; no browser/screenshot dependency was introduced.

## Real runs and before/after

- Base `main` (`713cc14`): execute the new security tests with `PYTHONPATH`
  pointing to an archived base `src/`. Exit 2 at collection:
  `cannot import name 'security_review'`. The feature does not exist on the base.
- Feature: new security tests pass; real temporary Git repositories exercise
  index/working/committed data, actual shell guard and actual gateway JSON-RPC.
- `bash scripts/verify.sh` has completed with `ALL GATES PASSED`; the full suite
  was rerun after reviewer fixes. Exact latest counts belong to the final PR
  validation summary rather than this document (to avoid rewriting evidence
  on every added regression).
- Installed `~/.agents/tools/skills_gateway.py` live smoke passed against a
  temporary catalog containing this skill plus existing competing skills.
  Installed skills/index were not changed. Adaptive reuse is disabled only in
  the smoke to measure fresh classifier decisions.

Local untracked logs: `state/security-implementation/` includes before/after
summaries, full verify output, and staged/committed-check JSON. Do not publish
raw local environment/doctor output. Public evidence here records assertions
and sanitized summaries only.

## Independent review and corrections

A separate read-only agent reviewed the implementation and connected callers.
It reproduced three missed cases. All were corrected and given regression tests:

1. Subdirectory invocation resolved paths from cwd instead of the Git top-level.
   Snapshot now canonicalizes the Git root; native audits use the same root.
2. A clean npm audit could clear an unrelated Python/other dependency change.
   Only exact covered root manifests can be discharged; mixed/unsupported paths
   remain unavailable without an unrelated auditor call.
3. `.gitattributes` could hide a source change as a binary patch.
   Binary patch markers now produce incomplete, including deletion diffs.

The same independent reviewer rechecked all three corrections and separately reran
the ten directly relevant regression cases: 10 passed, no remaining confirmed
blockers. Host/deployment limitations above remain unverified.

Earlier runs also exposed a corpus-membership expectation that needed the new
intent, a timer including YAML setup, and a new test accidentally restoring its
baseline instead of creating a changed blob. These were corrected explicitly;
failures were not labeled flaky or hidden. Self-review added diff-header spoof,
symlink-ancestor, truncated PEM redaction and contaminated-report regressions.

## Diff audit

| Check | Answer |
|---|---|
| Assertions/checks deleted or loosened | No thresholds removed or increased. The regex latency test now passes already-loaded rules to exclude YAML parsing/setup; its 0.2s matcher limit remains. Existing end-to-end shim latency/budget checks remain. |
| skip/only/xfail/no-verify/lint disables | None added. `status:skipped` is the required tier0 policy result, not a test skip. |
| Fixtures/expected values changed | Added 22 tier-routing cases and the new intent to the explicit corpus-coverage set. Existing memory-secret fixture now constructs the same synthetic value from fragments, so the secret guard need not exempt test files. |
| Mocking | Native dependency-audit JSON and Jev transport are stubbed for deterministic offline cases. Real Git, shell hook, gateway and installed live classifier smoke also ran. No production exploits/model reviews or advisory-network audits ran. |
| Hidden fallback/error swallowing | Subprocess failures suppress raw stderr to avoid secret leaks and become incomplete/unavailable. The explicit lightweight CI mode permits missing model/advisory evidence but keeps incomplete in JSON; it never claims a full shipping pass. |
| Feature flags/config | No live host settings changed. Smoke disables adaptive reuse only in its isolated process. Commit guard is opt-in. |
| Unrelated files | None. Evidence docs added by verification workflow; no CLAUDE.md, live hooks, dependency manifests or gateway code modified. |
| Requirements not exercised | Real host budget enforcement, deployment gate integration, live sync, and full independent shipping review remain manual rollout steps. |

## Re-run

```bash
uv run --quiet pytest -q tests/test_security_review.py tests/test_security_router.py tests/test_harness.py tests/test_prompt_shim_expansion.py tests/test_doctor.py
bash scripts/verify.sh
uv run --quiet python scripts/security-router-smoke.py --gateway ~/.agents/tools/skills_gateway.py
uv run --quiet wsl-t3 security check --repo . --base main --head HEAD --tier tier1 --deterministic-only
```

For the base-commit failure proof, archive `main`'s `src/wsl_t3` into a temporary
directory and run `tests/test_security_review.py` with `PYTHONPATH=<temp>/src`
using this checkout's Python environment. Assert exit nonzero and that collection
fails because the base has no security_review module. Never stash or mutate the
live main checkout to reproduce it.
