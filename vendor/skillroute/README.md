# skillroute (vendored snapshot)

Snapshot of the Jev skill router that runs from `~/.agents/tools/` (`skillroute.py` CLI/engine,
`skills_gateway.py` MCP server). Kept here so changes are reviewed and tested.
`test_gateway.py` is the live acceptance script (needs `~/.agents/skill-index.json`);
hermetic pytest coverage is in `tests/test_skillroute_multiselect.py`.

Multi-select: a skill is returned if it scores >= 0.50 and >= `rel_floor` (0.70) of the best
match, capped at `top_k`. `--rel-floor 0` / `rel_floor: 0` restores "everything above 0.50".

Sync after editing: `cp vendor/skillroute/{skillroute,skills_gateway,test_gateway}.py ~/.agents/tools/`
