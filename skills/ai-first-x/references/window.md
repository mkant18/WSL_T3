# The person's door

Build it in the first slice. In the example the window came last, after three hours of engine, protocol and server work, and only because the user stopped and said "No no, we need a graphical window".

## What it has

- **The work itself**, largest: the part, the sheet, the inbox, the timeline.
- **A prompt box** with a choice of model, progress while it runs, and Stop.
- **What was done**, one line per operation in the user's words ("Built", "Measured"), each with undo. Pointing at a line lights up what it made, and the other way round.
- **Pointing.** Select a thing and say "this". The selection goes into the prompt as its name.
- **Direct changes** for what is faster by hand. They go through the same operations, so the model sees them.

Behaviour that proved right:

- Undo takes back a whole prompt, not one step of it.
- Every change is saved at once, atomically; a failed save is loud.
- A failed prompt goes back into the box. The message says what happened, then what to do, then the technical reason in small print.
- After a run, the app reports from its own state, in the same plain words as the list, not in operation syntax. The model's own summary is shown as such or not at all: a model will report success over a rolled-back change.
- The engine runs on its own thread, so the window never freezes. Closing during a run is handled.
- Decide whether prompts share a conversation. If they do not, say so in the window.

Parity: for each action in the window, ask the model for the same outcome; for each operation, find where the person sees it. Gaps either way get listed.

## The model door

Example code: `~/dev/ai_first_fusion/crates/cad-agent/src/ask.rs`. Check the flags below against `claude --help`, and the Ollama API as installed.

- **Claude:** run the installed Claude Code with only the app's MCP server, no built-in tools and no user settings:

  ```
  claude -p --system-prompt TEXT --output-format stream-json --verbose \
    --tools "" --setting-sources "" --strict-mcp-config --mcp-config JSON \
    --allowedTools mcp__APP --no-session-persistence [--model NAME]
  ```

  On Windows an npm install puts only `claude.cmd` on the PATH; start the `claude.exe` behind it (`node_modules/@anthropic-ai/claude-code/bin/`), because arguments do not survive `cmd.exe`.

  It uses the login the user already has and the app never sees a token. If `ANTHROPIC_API_KEY` is set it may bill that instead; tell the user.
- **Local:** a tool loop against Ollama with the same tool schemas, a turn limit, and a context size that fits. Prefer a model that is already loaded and can call tools.
- **When the tools are missing, the model answers anyway.** If the app's server fails to start, the run still ends normally. Read the first event of the stream, and fail the run if the app's tools are not in it. Have a test start the server with a real MCP client.
- Test the loop against a scripted stand-in, then run each model once for real through the window. A stand-in passing does not show that the real one works.

## Building in WSL for Windows

- Mirror the source to the Windows disk, then build or run it there with Windows tools started from WSL. Keep data there too: SQLite on a `\\wsl.localhost` path fails with "database is locked". Working example for a compiled app: `~/dev/ai_first_fusion/tools/windows/install.sh` (mirror, build, copy the needed DLLs, Start menu entry).
- Do this in the first slice. The example's first Windows run found a missing compiler flag that turned a failed import into a deadlock, and paths that escaped into hidden streams.
- The user may be working on the machine. Test the window headless and look at rendered images; start the installed app once at the end, and send no keystrokes or clicks to their desktop.

## Making it good

The user has design skills and expects them used without asking. Pick by what each is for; most of the rest are for websites, phones or games, and stacking style packs pulls the look apart.

1. `impeccable` leads: shape the direction, then audit and polish. Its finish reviewer looks at the result with fresh eyes.
2. `ui-ux-pro-max` for the platform's conventions; `design:ux-copy` for wording.
3. `break-ui` and `test-error-states`: longest names, nothing at all, thousands, failure, slow, small window.
4. `agent-skills:accessibility-engineering` and `verify-keyboard-access`: everything the mouse does has a key, focus is visible, text reaches 4.5:1. The tools behind them read web pages; for a native window apply the criteria by hand and in tests.
5. `create-design-md` to write `DESIGN.md`.

Judge rendered images of real states (empty, working, failed, small, large), with the target system's own fonts. Follow the system's light or dark setting. Name what you did not check, such as a screen reader.
