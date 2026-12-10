---
name: grill-me
description: Use when the user says "grill me", "stress-test this plan", or asks for a relentless interview to sharpen a plan, design or decision before building. Interview only; never writes code.
---
<!-- Adapted from github.com/mattpocock/skills (MIT, (c) 2026 Matt Pocock): grilling + wayfinder, condensed and made self-contained. -->

# grill-me

Interview the user until you share one understanding. Treat the plan as a **design tree**: each decision branches into decisions that depend on it.

Work in **rounds**. The **frontier** = every decision whose prerequisites are already settled. Ask the whole frontier in one round, then wait for answers.

Per question:
```
Q1 - <title>: <body, with options if useful>
-> recommended: <your answer>   (worded so "yes" accepts it)
```

- Answers reshape the tree: recompute the frontier, ask the next round. A question that depends on one still open this round belongs to a later round.
- **Facts are yours to find** (files, tools, docs, git): look them up (sub-agent with fresh context if large). Never ask the user for what you can look up. **Decisions are theirs**: ask and wait; never answer your own questions.
- Done when the frontier is empty: every branch visited, every fact looked up, nothing silently assumed. Then summarise decisions and wait for the user to confirm before acting on them.
