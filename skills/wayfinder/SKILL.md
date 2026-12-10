---
name: wayfinder
description: Use when the user types /wayfinder or brings a loose idea too big for one agent session. Plan-only: charts a map of decision tickets (research, prototype, grilling, task) and resolves them one at a time. Never writes product code.
---
<!-- Adapted from github.com/mattpocock/skills (MIT, (c) 2026 Matt Pocock): grilling + wayfinder, condensed and made self-contained. -->

# wayfinder

Find the way to a **destination** (a spec, a locked decision, or a defined change) when it is too big for one session. **Plan, don't do**: tickets resolve *decisions*; the map is done when nothing is left to decide. Wanting to build = you reached the map's edge; hand off. Never write product code unless the map's Notes say so.

## Map
One issue labelled `wayfinder:map` (default tracker: local markdown `.wayfinder/map.md` + `.wayfinder/tickets/<slug>.md`; use GitHub issues only if the user says so). Map = index, not store: it holds only these sections.
- **Destination**: 1-2 lines, set first.
- **Notes**: domain, standing preferences.
- **Decisions so far**: one line per closed ticket: [name](link): gist. Detail lives only in the ticket.
- **Not yet specified**: in-scope fog you can't phrase sharply yet. Ticket if you can state the question precisely (even if you can't answer it); fog otherwise.
- **Out of scope**: ruled beyond the destination; closed, never graduates.

Refer to tickets by **title**, never bare ids. A ticket = a question sized to one ~100K-token session, with a `wayfinder:<type>` label and native "blocked-by" links. **Frontier** = open, unblocked, unclaimed tickets. Claim (assign) before working.

## Ticket types
- **research** (AFK): read docs/APIs/repos for a fact a decision waits on; sub-agent, fresh context.
- **prototype** (HITL): throwaway prototype to answer "how should it look/behave"; link it, don't merge it.
- **grilling** (HITL): default. Use the `grill-me` protocol. The agent never plays the human's side.
- **task** (AFK or HITL): manual step that unblocks a decision (sign up, provision, move data). Record what was done and resulting facts.

## Chart (loose idea in)
1. Grill to name the destination.
2. Grill breadth-first for open decisions. No fog (small enough for one session) -> no map; ask how to proceed.
3. Create the map, then tickets you can specify now; wire blocking in a second pass (ids must exist first).
4. Spawn research tickets in parallel (sub-agents). Stop: charting resolves nothing else.

## Work (map in)
Load the map only. Take the user's ticket or the first frontier ticket, claim it, resolve it as its type, post the answer as a resolution comment, close it, add a line to Decisions so far, graduate newly specifiable fog into tickets, rule out-of-scope tickets out. **One ticket per session** (research excepted). Other sessions may edit concurrently.
