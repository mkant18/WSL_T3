# The brief

Two uses: fill it in as `BRIEF.md` when you build the project yourself, or fill it in and paste everything below the line into another model that will. Replace every `<...>`; delete lines that do not apply. For Convert that includes "Rules about X" and anything about a licensed copy. A default stays unless the user said otherwise.

Keep it to one page. The brief for the CAD example was 25 KB and produced six reports and a 48 KB plan before any code; its default was no window, and the user had to step in twice: once to say it is a standalone app and not a plugin, once to ask for the window.

---

# AI-first <X>

Build an AI-first version of <X>: <one sentence on what a person gets done with it>. A person says what they want, a model does it through the app's own operations, and both can see, check and undo the result.

If the skill `ai-first-x` is installed, follow it. If not, work in this order, and finish each before the next: jobs with checkable results; a spike of the riskiest part; a two-page contract for the operations; one job working end to end in the installed app; the remaining jobs one by one; design pass; attack; short benchmark; one-page handoff.

## What it is

- Route: <Replace: a standalone app that never needs X | Convert: the source is at PATH, keep its engine and window>
- First job: <the one that shows the point of the app>
- In scope: <3 to 7 jobs>
- Out of scope: <what people will expect and not get yet>
- Success: <what the user will do with it in the first week>

## Fixed

- One engine. The window, the tools and the built-in model all change state through the same operations.
- Same input, same result. A failed operation changes nothing. Everything can be undone, or asks first when it cannot.
- Every answer has a size limit and says in numbers or exact values what changed.

## Defaults

- **Window:** yes, from the first slice, native for a new app. Convert keeps the window it has. A command line alone is not the product.
- **Where:** developed in WSL, runs natively on Windows, opened from the Start menu.
- **Models:** the user's Claude login through the installed Claude Code, and a local model through Ollama. One of them in the first slice, both by the end. No API key required.
- **Language and libraries:** <the engine library decides; if nothing does, what is already installed on the target and gives the smallest complete app>. Convert keeps what is there.
- **Design:** use the user's own design skills.
- **Checks:** run on this machine, no hosted CI. Benchmarks short: minutes, not hours.
- **License:** MIT or Apache-2.0, private repository until the user says otherwise.
- **Spending:** none beyond the user's existing logins without asking.

## Known facts

<paths, versions, what is installed, whether a licensed copy of X is here; each with how it was checked>

## Rules about X

Learn X from its documentation, from its public API, and from using a copy the user is licensed to use. Write what you learn in your own words. No bypassing of licensing or protection, no X code or assets in the repository; raw notes stay in a gitignored folder.

## Report

Lead with what the user can open and do now. Then what is not built and what was not checked. Give the command behind each "done".
