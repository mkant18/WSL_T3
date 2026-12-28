# The contract between the app and the agent

Examples are from `~/dev/ai_first_fusion` (`PLAN.md` section 3, `spec/contracts.md`).

## Eleven rules, each with a test

1. **One short line per operation.** Compact text over nested JSON. In the example JSON took 3.2 times the tokens.
2. **The list of operations is the truth.** State is computed from it; edit and undo add to it.
3. **Every answer says what changed, exactly:** counts, values, totals. Success is checked without looking at a picture.
4. **Things have names that mean something and survive edits:** `face(E1,cap=end)`, `row(invoice=1042)`. Never a position.
5. **Ambiguity is an error that lists the candidates.** The app does not guess.
6. **A suggested fix was tried first,** on a copy, and worked.
7. **The caller sets a size limit and the app keeps it.** `ok`, the error code and `truncated` always fit.
8. **The self-description is under 400 tokens,** with detail per topic on request.
9. **Few tools, by verb rather than by feature.** Four carry a small app: describe, query, apply (with a dry run), undo. Add edit, validate, transaction and export when a job needs them; eight was enough for CAD. New features become operations, not tools. The example's tools cost 1,007 tokens per request; the vendor's own cost 9,830.
10. **Same input, same output,** across runs and machines.
11. **A failed operation changes nothing, and an answer says when nothing was kept.** A small model called `validate`, saw success, and never applied. Now the answer says "nothing was saved".

## Which kind of app is it

The rules were learned on a document editor. Find yours by what undo has to do; mixed apps take the row per part.

| Kind | Examples | Truth | How success is checked | What changes |
| :--- | :--- | :--- | :--- | :--- |
| Document | CAD, spreadsheet, diagram, video or audio timeline | the operation list | computed values | nothing: use the rules as written |
| Records | CRM, tasks, inventory, notes | the database, plus an operation journal in the same transaction | the changed rows, counts, constraint results | undo is a compensating operation; `edit` carries the old value so a stale agent fails instead of overwriting |
| Outside effects | mail, payments, bookings, publishing | the outside system | its receipt or id, read back | split into prepare and commit: prepare shows exactly what will happen, the person commits. Idempotency key on commit. No undo is promised where none exists |
| Taste | image, writing, music, slides | the operation list | limits that can be computed (size, contrast, length, loudness, overlap), plus a small render | show variants side by side and let the person choose; never report "looks good" as a check |
| Live | chat, monitoring, games, devices | a stream with a cursor | state at a stated time | `query` takes "since"; every answer carries its time; commands expire |

Content the app did not write (a mail body, an imported file, a web page) reaches the model marked as data. An operation it asks for still needs the person.

## Operations

```
S1: sketch plane=XY
S1.r1: rect from=(0,0) to=(80,40)
E1: extrude sketch=S1 distance=20mm
```

- Whoever writes the line can name the new thing, so that a later line in the same call can use it. Where the app gives out the ids (records), accept a temporary name: `add as=a "Buy milk"`, then `move a to=Doing`.
- Units, dates and currencies are written, never implied.
- Several lines in one call apply together or not at all. Offer a dry run, and an idempotency key so that a retried call does not add things twice.
- If the domain already has a compact language that models know (SQL, spreadsheet formulas, Markdown, CSS), use it inside your operations and do not invent one.
- Measure tokens on real jobs against the alternatives before fixing the syntax, with any real tokenizer (`tiktoken`, `js-tiktoken`), installed for the project only. Name it with the numbers.
- For models without tool calling, ship a grammar for constrained output and test it against every example.

## Answers

`ok`, ids, what was added, changed and removed, the numbers, status, `error`, `truncated`, `cursor`. Summary first; group repeats (`face(F1) x4`); `query` returns the rest. Count tokens with a real tokenizer and leave a margin, because models count differently.

## Errors

A closed list of codes. Each error has the code, the operation, the cause in plain words, where, and fixes as complete operation lines. Look for library calls that succeed by doing nothing, and make them errors: in the example, a cut that missed the part returned the part unchanged.

## Names

Usually the hardest part. Build names from what made the thing and its role, let selectors filter them, and return a stale-reference error when nothing matches. After every change to naming, edit something early and check that everything later still points at the same things. For records, the key is the name.

## Transports

Keep them thin, with no app logic inside. Start with the command line and MCP over stdio. MCP changes: read the current revision and what the clients you target support before writing the server. Since the 2026-07-28 revision the protocol itself has no sessions, so state that spans calls (an open document, a transaction) goes by a handle that a tool returns and the caller passes back.

Over a network, add authentication and give each session its own process with time and memory limits if a native library can crash.

## Engine boundary

Hide the library that does the hard part behind an interface of your own. None of its types cross; its exceptions become your errors. For sameness: no time, random values or unordered iteration in results, parallelism off where it reorders, library version pinned on every platform.
