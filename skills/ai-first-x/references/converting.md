# Converting an app you have the source of

Read after the route is Convert. It changes steps 1 to 4 and step 8. "X" is the app itself.

## Before anything else

- Run its tests and start it, unchanged. Note what already fails: that is the baseline, not your doing.
- Read the code before the documents about it, which may be stale. Check whether another, newer copy of the app exists.
- Find the user's **existing data**. It must open in the new version, unchanged, and a copy is kept before the first write. Put a real saved file in the tests.
- Work on a branch.

## Find where state lives

This decides the design, so it is the first spike.

| State lives in | Do |
| :--- | :--- |
| a backend or a library of its own | add the operation layer there |
| the window (component state, a page's local storage, a scene graph) | get the engine code to run without the window first; then one process owns the state, and the window becomes a client that shows it and sends operations |
| files that other programs also write | keep the files; detect outside changes and refuse to overwrite them |

**The spike is:** the app's own code does the first job with no window open, twice, with the same result.

If the app saves snapshots and has no history, keep its format, add a journal of operations beside it, and undo by restoring the snapshot from before the prompt.

If things in it have no lasting id, add one to the saved format, fill it in when old files load, and raise the format version.

## The parity list

Find actions by their handlers, not by looking at the screen: search for click, key, drag, menu and command registrations, and for every call that writes state. Give each a row: action, where, what it changes, operation. Mark the list partial until the writes to state are all accounted for; that is the check that it is complete. For a large app, finish it for the first job's area and extend it as jobs are added.

## What stays

- The window it has. A web page stays a web page; to open like an app it can be started as an app window from the Start menu. A native rewrite is a different project.
- Its language, its look, its shortcuts. Add the prompt box and the list of what was done in its style.
- Old paths that change state directly are removed as their operation arrives. Two ways to change state means undo is wrong.

## Comparing

Token cost and the benchmark are measured against how an agent would do the job in the app today. With no API that is usually: export the state, edit it, import it again.
