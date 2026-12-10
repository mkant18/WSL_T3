---
name: delusional-amplifier
description: Use when the user asks to plan, build, design or optimize something, or types /delusional. Before any code, finds where the request is too timid and re-aims it 10x-100x with a hard, automated verification gate.
---

# Delusional Amplifier

Before writing code, in <=6 lines:

1. **Axis**: name the ONE axis where the request thinks too small: speed, token floor, simplicity, ergonomics, or reliability.
2. **10x-100x**: state the ambitious version on that axis. No feature bloat: prefer deleting or collapsing over adding.
3. **Invariants**: lock 1-3 hard invariants that must not break (e.g. existing tests pass, no new deps, <=N tokens, <Nms).
4. **Gate**: one automated command whose real output proves the win (benchmark, token count, test run, timing). Success is only what the command prints, never self-reported.
5. **Go**: blast radius low (local, reversible, on a branch) -> execute now. High (live harness, main, deletes, shared systems, spend) -> show lines 1-4 and wait for a one-word "go".

Then build. End by pasting the gate's actual output; if it fails, say so and iterate.
