---
name: ai-first-x
description: Build an AI-first version of any app - a standalone replacement for a product X, or a conversion of an app whose source you have. Use when asked for an "AI-first <X>", an agent-native version of an app, or an app a person and an AI model can both drive. Also holds the kickoff prompt to hand such a project to another model.
---

# AI-First X

An app is AI-first when a person can say what they want, a model does it **through the app's own operations**, and both can see, check and undo the result.

**One engine, three doors.** All three call the same operations, and nothing else can change state:

| Door | Who uses it | What it is |
| :--- | :--- | :--- |
| Tools | any agent | a few tools over MCP and a command line |
| Window | the person | the work itself, a prompt box, the list of what was done, undo |
| Ask | a model the person picks | the app runs the model against its own tools: their Claude login or a local model |

Reference files are in `~/dev/wsl_t3/skills/ai-first-x/references/` (only this file is linked into the skill folder). Worked example: `~/dev/ai_first_fusion`, a CAD app; start at its `AGENTS.md`.

## Pick the route

- **Replace**: X is someone else's product. Build a standalone app that does X's jobs. It is not a plugin for X, and it runs on a machine without X.
- **Convert**: you have the source. Keep its engine and its window; put the operation layer between them, move each existing action onto it, then add the other two doors. Read `references/converting.md` now: it changes several steps.

## Steps

In order. A step is finished when its **Done** line is true and you have seen the output that shows it.

### 1. Frame

Fill in `references/brief.md`. It carries the defaults for everything the user did not say; take them and say which you took. Ask only what would change the product and has no default, two questions at most.
The list of jobs is a first guess; step 2 corrects it.
**Done:** `BRIEF.md` is in the project, with the first job named.

### 2. Learn the jobs

List what people get done with X as jobs ("change a dimension and everything follows"), not as features or menus. Give each a result a program can check.

Then settle what could sink the project, by running something: the engine or library that does the hard part, and the window toolkit, on the target OS, with a `GO` or `NO-GO` line. Read the library's license. A spike that needs something you may not use yet (a paid run, a busy GPU, an install, the user's screen) is written down as `NO VERDICT` with what would settle it.

For each choice that is expensive to reverse, get a second opinion from a reviewer who did not make it and who runs the spike again; with no second reviewer, write the strongest case against it and say that it is your own.
**Done:** `JOBS.md` ranks the jobs, each with a check, and every risky choice has a verdict line.

### 3. Write the contract

One or two pages: operations, names, answers, errors, tools. Read `references/contract.md` first; it holds the eleven rules and how they change for apps that are not document editors.
**Done:** three real jobs are written out as operations with their answers, the numbers in them computed by the engine in a throwaway script, and one job takes fewer tokens, requests and answers together, than the way an agent would do it today (X's scripting or API, or export, edit and import). When that way is only known from memory, say so or skip the comparison.

### 4. First slice, in the user's hands

One job through every layer, on the machine the user will run it on: installed the way they start apps, window open, a prompt typed, a **real** model doing it (one is enough here; the second kind comes in step 5), the change visible, the check passing, undo working. Ugly is fine; missing a layer is not. Read `references/window.md`.

Show it to the user before widening. This is where "that's not what I meant" costs an hour instead of a week. If they are away, carry on with the next job and keep the question open; hold back only what their answer could undo.
**Done:** the user has been told how to open it, with a picture of it, and you ran the job there yourself.

### 5. Widen, one job at a time

Take jobs from the top of `JOBS.md`. Each goes through all three doors before the next begins. Read `references/building.md` for tickets, parallel work and the mistakes to expect.
**Done:** every job in scope passes its check through the tools and through the window, or is listed as not built.

### 6. Make the window good

Run the user's own design skills on real renders of it. `references/window.md` says which and in what order.
**Done:** the findings are fixed or listed, and `DESIGN.md` records the rules.

### 7. Attack it

Drive it by hand, give it blind to a small model, have the trust boundaries audited, and run it on every target OS. Read `references/proving.md`.
**Done:** each defect has a test and a fix, or is listed as open.

### 8. Prove the claim

A short benchmark, with the pass rule committed before the first run. Same file.
**Done:** the numbers are published with sample size and model, including the ones that went the wrong way.

### 9. Hand over

`HANDOFF.md` on one page: what the user has said, what you decided without asking, what works with the command that shows it, what is not built, what is open. Then clear out what the project left on the machine.
**Done:** a new session could continue from that file alone.

## Throughout

- Say only what was measured. "Not run" is a result; report it as one.
- When the user corrects you, write the correction into `BRIEF.md` in their words. It outranks the plan.
- Paid runs, publishing, and changes to X or its data need the user's yes first.
