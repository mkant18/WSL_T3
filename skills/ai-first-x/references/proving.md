# Attacking and proving

## Drive it yourself

Do the jobs as a person in the window, and as an agent with only the tools. Then edit something early, undo, reopen, do it at a hundred times the size, stop a run halfway, fill the disk or make the save fail. Tests pass on products that are awkward, and this is where the example found names that flipped after an edit.

## Blind run

Give a small model the tool's own description and the jobs, nothing else: no source, no hints. Mix easy jobs, long ones, and follow-up changes. Grade the resulting files with values you worked out, not with what the model says. Every stumble is a fault in the tool until shown otherwise: thin help, a value that cannot be changed, a limit rounded the wrong way.

State what the run stands for. One hosted small model through the command line says nothing about a weaker local one.

## Audit

Someone who did not write the code attacks each place where outside input enters: file paths, imports, prompts and content that reaches the model, resource limits, login, temporary files, native library state shared between sessions. Each finding gets a severity, a test, and fixed or open. An independent review of the change itself is separate and also worth it: on the example's window it found eight defects, the worst in undo and failed saves.

## Every target system

Run the full tests there, then compare all outputs between systems. The example compared 6,757 numbers and 2,521 strings.

## The benchmark

Compare the same model doing the same jobs in two ways: with your app, and with the best thing it could use today. That is X's own agent interface when there is one, otherwise the usual scripting route.

- Write the jobs, the grading and the pass rule, and commit them before the first run.
- Three to five jobs, one small model, minutes. Call that a pilot. More only if the user wants a claim that needs it.
- Count everything the model reads, including tool descriptions. Compare tokens only on jobs both sides got right; a cheap wrong answer is a fail.
- A run that broke for outside reasons counts for neither side, and is mentioned.
- Leave X and the user's files as they were.

What an honest result looks like, from the example: three valid pairs, two of three correct on each side, about half the tokens overall, more tokens on one part. Supported: smaller tool descriptions, faster on every pair. Not shown: that it is more accurate.
