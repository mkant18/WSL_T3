---
name: integration-journey
description: >-
  Only for a current action request to change or deliver runnable software.
  NEVER select for text labeled "Quoted example", quotations, historical text,
  explanations, prose-only docs or throwaway prototypes.
  Use when opening or creating a PR for a new feature or fix, preparing an
  internal merge, or shipping/deploying a feature, CLI, app or public API,
  even when tests are not explicitly requested. Prove merge/release readiness
  with real integration tests of the changed customer journey, from public
  CLI/API/UI input through persisted or rendered results. tier1 PR/internal
  merge and tier2 shipping/production/exposed require real execution, observable
  assertions, commands, exit codes and artifacts. Also use for customer-journey
  proof and end-to-end acceptance. Not for tier0 scratch/local/for-now,
  prose-only docs, quoted/historical instructions or testing explanations.
---

# Integration journey

Prioritize changed customer outcomes across real boundaries. Keep useful unit
checks; do not measure quality by integration-to-unit test counts.

## Scope first

Use explicit delivery intent and diff, not branch name or whether the tree is dirty.
Highest evidenced tier wins; reassess at PR/release transitions:

- **tier0 = scratch/local/for-now**: only independent code review. Integration
  tests are NOT required: skip discovery, test generation, services, browser and
  receipts. Explicit testing requests still apply. Never claim an unrun journey.
- **tier1 = PR/internal merge**: independent review + integration tests. Prove
  one complete changed journey and its meaningful rejection/failure outcome.
  Default execution budget 5 minutes.
- **tier2 = shipping/production/exposed**: all three musketeers. Prove every
  changed critical flow, persistence/reload, permissions and recovery as relevant,
  using a disposable representative release build. Default budget 15 minutes.

Ambiguous delivery work defaults tier1 with a stated reason. Quoted/historical
release text is not intent. Local wording does not downgrade deployment intent.
Docs-only prose/images can skip with changed paths and rationale; executable
examples, runtime policy, config, dependencies and test-only changes cannot.
Missing tools/secrets/time means blocked or pending, never simulated success.
No new dependencies, automatic installs or unauthorized production mutations.

## Discover → contract → execute

1. Read acceptance criteria, README quickstart, package/CLI entrypoints, routes,
   relevant UI navigation, existing integration tests and CI. Bound the first
   read to relevant files (about 2,000 tokens); follow changed boundaries only.
2. Before running, map requirements to actor, initial state, public entrypoint,
   inputs/actions, real boundaries, expected terminal result, meaningful negative
   outcome, cleanup and env names. Libraries use a real public-API consumer.
3. Reuse sufficient tests; otherwise save one minimal journey test in the repo's
   existing suite. Assert business output **and consequences** (persist, restart,
   read), not merely success text, page load or exit 0. Never mock the application,
   storage, handler or required boundary under test. Synthetic data and disposable
   real services are fine. External stubs prove a narrower claim only; unavailable
   real sandbox APIs leave the full journey blocked.
4. Demonstrate assertion sensitivity: new feature/fix fails behaviorally on the
   base and passes on the change; refactor passes base+head and rejects a controlled
   broken input/variant. Never revert the live workspace or weaken assertions.
5. Run for real, read complete output, capture command/cwd/exit status, assertions,
   limitations and artifact paths. Assert before screenshots; headless CLI needs
   no screenshots. Preserve first failure; at most one explained diagnostic retry.
   Isolate data/ports, use bounded readiness probes and teardown even on failure.
6. Run the repo's required regression gate. Journey evidence supplements it.

Python: existing pytest/uv command, subprocess CLI and temporary real files/DB.
Node: existing package manager/integration script or built-in node test runner.
Bash: real script, strict shell settings, consequence assertions and EXIT cleanup.
Web: real app+backend+store and synthetic account; submit→persist→reload→read.
Use installed playwright-cli discovery/test-generation guidance when host tool
precedence permits; save reproducible assertions, avoid mocked requests.

## Evidence

Reuse the claims/test/result/limitation fields from verify-plus without loading a
second full workflow. Explicit verify-plus requests keep their own requirements.
Use the repo evidence convention, otherwise ignored `.evidence/integration/`.
Never publish credentials or personal data; do not dump environment values.

The optional `wsl-t3 journey run/check` helper captures argv (no shell), bounded
logs, results and fingerprints. See `docs/INTEGRATION_JOURNEY.md` in WSL_T3 for
contract/results schema and a runnable example. Each test writes named assertion
results to `WSL_T3_JOURNEY_RESULTS`; exit 0 alone is insufficient. Check freshness
again after relevant edits; environment/build identity changes require new proof.
Without the helper, provide the same fresh proof as Markdown; do not claim machine
validation. Receipts cannot certify assertion meaning or resist deliberate forgery.

Report: tier/stage/reason, claims and journey coverage, exact rerun command, real
exit/result, proof links, cleanup, retries and anything not verified. Share one
packet with the independent code reviewer; tier2 security review is a separate
unit. Do not start review/security agents merely because this skill ran.
