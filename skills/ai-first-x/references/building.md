# Building

## Size of the plan

Plan the next slice in detail and the rest as a ranked list. Research answers a question the next slice needs; one page per question, with sources and what is still unknown.

`tickets.json`: id, job, depends on, `acceptance` (a command that can fail), `status`. The command names its test directly, so a missing test fails and does not count as zero passed. Give each serious risk a number that stops the work ("more than 1 in 5 edits lose a reference: redesign naming").

## Tests

- One failing test, make it pass, next.
- Expected values come from X, from arithmetic you show, or from a second method. Never from the code under test, and never adjusted to match it.
- Check reference data before it gates anything. In the example, most of the drafted answer list was wrong.
- A flaky test is a defect until shown otherwise. In the example it was shared state between sessions.

## Working in parallel

Only when the user or the harness allows sub-agents, and only once the types and interfaces that the parts share are written, compiling and committed, with a stand-in engine so nobody waits.

- Workers own separate folders. Overlap means one worktree each.
- Work goes in waves along the dependencies: engine, parser, naming, reference data; then what joins them.
- A follow-up goes to the worker who knows the area.

Put this in front of each worker's task:

> Read only: <files>. Change only: <folder>. The shared interfaces are frozen; if you need a change, stop and say so. One failing test at a time, expected values derived by hand in the test. A crash is a bug. No git. Reply in 25 lines or fewer: the acceptance command, its real output, and what you did not check.

Then run the acceptance command yourself. A report is not evidence, and that includes a report of a defect: reproduce it before changing anything.

## Mistakes to expect

| What happened | Guard |
| :--- | :--- |
| The work drifted toward a plugin for X | Re-read `BRIEF.md` at the start of each step |
| Four milestones passed before the user could open anything | Step 4 comes before step 5 |
| Six research reports, then a plan long enough to go stale | Plan one slice ahead; correct the plan when a decision changes |
| A script carried on after a merge conflict | Stop on the first failure; read each result |
| Hosted CI showed no failures because it never started | "Not run" is not "passed" |
| Third-party files went into the first commit | `.gitignore` first, then read `git status` |
| Tests assumed Linux | Run on the target OS in the first slice |
| A test tool disturbed X while measuring it | Measure in a separate document; clean up after each run |
