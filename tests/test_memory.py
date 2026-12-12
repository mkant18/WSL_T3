import json
import subprocess
import sys

import pytest

from wsl_t3 import memory, memory_mcp


def test_graph_crud_l0_l1_l2_and_traversal(tmp_path):
    g = memory.MemoryGraph(tmp_path / "memory.db")
    e1 = g.upsert_entity("wsl_t3", entity_type="project", summary="Reel-to-harness intelligence engine", scope="project:wsl_t3", source_host="claude")
    e2 = g.upsert_entity("context7", entity_type="tool", summary="Live library documentation MCP", source_host="codex")
    e3 = g.upsert_entity("sqlite-fts5", entity_type="concept", summary="Zero-dep local full-text graph backend", source_host="pi")

    g.add_relation(e1["id"], "uses", e2["id"], evidence="harness/mcp_servers.yaml", source_host="claude")
    g.add_relation(e1["id"], "depends_on", e3["id"], evidence="src/wsl_t3/memory.py", source_host="claude")
    obs = g.add_observation(e1["id"], "Core wsl_t3 must have zero new runtime deps", source_host="claude")

    # L0: compact search cards
    l0 = g.search("intelligence engine")
    assert len(l0) == 1 and l0[0]["level"] == "L0" and l0[0]["id"] == "project:wsl_t3"
    assert l0[0]["rel_count"] == 2 and l0[0]["obs_count"] == 1

    # L1: overview with 1-hop relations and observations
    l1 = g.overview(e1["id"])
    assert l1["level"] == "L1" and len(l1["relations"]) == 2 and len(l1["observations"]) == 1

    # L2: multi-hop recursive traversal (from e2 -> e1 -> e3 in 2 hops)
    l2 = g.traverse(e2["id"], depth=2)
    node_ids = {n["id"] for n in l2["nodes"]}
    assert node_ids == {e1["id"], e2["id"], e3["id"]}
    assert any(ed["hop"] == 2 and ed["dst_id"] == e3["id"] for ed in l2["edges"])

    # Supersede observation (temporal history preserved, old marked valid_to)
    sup = g.supersede_observation(obs["id"], "Core wsl_t3 uses stdlib + existing pyyaml/tiktoken only", reason="clarified")
    assert sup["superseded_id"] == obs["id"]
    det_active = g.detail(e1["id"], include_superseded=False)
    det_all = g.detail(e1["id"], include_superseded=True)
    assert len(det_active["observations"]) == 1 and len(det_all["observations"]) == 2
    assert g.stats()["superseded_observations"] == 1


def test_secret_rejection_and_markdown_import(tmp_path):
    g = memory.MemoryGraph(tmp_path / "memory.db")
    with pytest.raises(memory.SecretRejectedError):
        g.upsert_entity("bad", summary="key is sk-proj-1234567890abcdefghijklmnop")
    e = g.upsert_entity("good", summary="safe summary")
    with pytest.raises(memory.SecretRejectedError):
        g.add_observation(e["id"], "token = ghp_123456789012345678901234567890")

    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "clean.md").write_text("# Architecture\nAlways use uv instead of pip.\n")
    (notes / "leaky.md").write_text("# Leaky\nAPI_KEY=sk-ant-1234567890abcdefghijklmnop\n")
    res = g.import_markdown_dir(notes, source_host="claude")
    assert res["imported"] == 1 and res["skipped_secret"] == 1


def test_memory_mcp_stdio_roundtrip(tmp_path):
    db = tmp_path / "mcp_memory.db"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "memory_upsert_entity",
            "arguments": {"name": "shim", "entity_type": "component", "summary": "Prompt best-practices shim", "source_host": "codex"},
        }},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "memory_search",
            "arguments": {"query": "best-practices"},
        }},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "memory_upsert_entity",
            "arguments": {"name": "leak", "summary": "Bearer abcdefghijklmnopqrstuvwxyz123456"},
        }},
    ]
    env = {**__import__("os").environ, "WSL_T3_MEMORY_DB": str(db)}
    r = subprocess.run(
        [sys.executable, "-m", "wsl_t3.memory_mcp"],
        input="\n".join(json.dumps(x) for x in reqs) + "\n",
        capture_output=True, text=True, check=True, env=env, timeout=15,
    )
    resps = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
    assert len(resps) == 5
    assert resps[0]["result"]["serverInfo"]["name"] == "wsl-t3-memory"
    tool_names = {t["name"] for t in resps[1]["result"]["tools"]}
    assert {"memory_search", "memory_overview", "memory_traverse", "memory_upsert_entity"} <= tool_names
    search_hits = json.loads(resps[3]["result"]["content"][0]["text"])
    assert len(search_hits) == 1 and search_hits[0]["level"] == "L0"
    assert resps[4]["result"]["isError"] is True


def test_secret_generic_assignment_bypasses_rejected(tmp_path):
    g = memory.MemoryGraph(tmp_path / "memory.db")
    # env-style names (underscore-prefixed) and values with punctuation must be rejected
    for leaked in (
        "OPENAI_API_KEY=abcdef1234567890wxyz",
        "export STRIPE_SECRET_KEY=abcdefghijklmnop1234",
        "password: Hunter2!Secret99",
    ):
        assert memory.contains_secret(leaked), leaked
        with pytest.raises(memory.SecretRejectedError):
            g.add_observation(g.upsert_entity("creds")["id"], leaked)


def test_secret_in_metadata_fields_rejected(tmp_path):
    g = memory.MemoryGraph(tmp_path / "memory.db")
    with pytest.raises(memory.SecretRejectedError):
        g.upsert_entity("meta", source_session="ghp_123456789012345678901234567890")
    e = g.upsert_entity("meta2")
    with pytest.raises(memory.SecretRejectedError):
        g.add_observation(e["id"], "safe fact", source_session="ghp_123456789012345678901234567890")


def test_supersede_already_superseded_observation_rejected(tmp_path):
    g = memory.MemoryGraph(tmp_path / "memory.db")
    e = g.upsert_entity("topic")
    first = g.add_observation(e["id"], "version one")
    g.supersede_observation(first["id"], "version two")
    with pytest.raises(ValueError):
        g.supersede_observation(first["id"], "version three")
    active = g.detail(e["id"], include_superseded=False)["observations"]
    assert [o["fact"] for o in active] == ["version two"]


def test_prune_does_not_drop_entity_with_fresh_relation(tmp_path):
    import sqlite3
    g = memory.MemoryGraph(tmp_path / "memory.db")
    old = g.upsert_entity("old-hub")
    other = g.upsert_entity("other")
    conn = sqlite3.connect(str(g.path))
    conn.execute("UPDATE entities SET updated_ts = 1.0 WHERE id = ?", (old["id"],))
    conn.commit()
    conn.close()
    g.add_relation(other["id"], "links_to", old["id"])
    res = g.prune(stale_days=90)
    assert old["id"] not in res["entity_ids"]
    assert g.detail(old["id"])["entity"]["valid_to"] is None


def test_import_skips_symlink_escaping_base_dir(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.md").write_text("# Private\nPersonal notes outside the import dir.\n")
    (notes / "clean.md").write_text("# Architecture\nAlways use uv instead of pip.\n")
    (notes / "link.md").symlink_to(outside / "private.md")
    g = memory.MemoryGraph(tmp_path / "memory.db")
    res = g.import_markdown_dir(notes, source_host="claude")
    assert res["imported"] == 1
    assert g.search("Personal notes") == []


def test_mcp_tool_type_error_does_not_crash_server(tmp_path):
    db = tmp_path / "mcp_memory.db"
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": {"query": "x", "limit": None},
        }},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    env = {**__import__("os").environ, "WSL_T3_MEMORY_DB": str(db)}
    r = subprocess.run(
        [sys.executable, "-m", "wsl_t3.memory_mcp"],
        input="\n".join(json.dumps(x) for x in reqs) + "\n",
        capture_output=True, text=True, env=env, timeout=15,
    )
    resps = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
    assert [x["id"] for x in resps] == [1, 2]
    assert resps[0]["result"]["isError"] is True


def test_mcp_malformed_json_gets_parse_error_response(tmp_path):
    db = tmp_path / "mcp_memory.db"
    env = {**__import__("os").environ, "WSL_T3_MEMORY_DB": str(db)}
    r = subprocess.run(
        [sys.executable, "-m", "wsl_t3.memory_mcp"],
        input='{"jsonrpc": "2.0", "id": 1, "method": \nnot json\n',
        capture_output=True, text=True, env=env, timeout=15,
    )
    resps = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
    assert len(resps) == 2
    assert all(x["id"] is None and x["error"]["code"] == -32700 for x in resps)


@pytest.mark.parametrize("sub", ["overview", "traverse"])
def test_memory_cli_unknown_entity_prints_one_line_error(tmp_path, monkeypatch, capsys, sub):
    from wsl_t3 import cli

    monkeypatch.setenv("WSL_T3_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    rc = cli.main(["memory", sub, "project:does-not-exist"])
    out, err = capsys.readouterr()
    assert rc != 0
    assert "Traceback" not in err and out == ""
    assert len(err.strip().splitlines()) == 1 and "unknown entity_id" in err


def test_import_markdown_dir_skips_secret_named_file_and_continues(tmp_path):
    src = tmp_path / "notes"
    src.mkdir()
    # The file name itself carries a credential pattern: the entity name is guarded on write.
    (src / "sk-proj-1234567890abcdefghijklmnop.md").write_text("# Benign body\nplain fact")
    (src / "b_ok.md").write_text("# Useful note\nsome plain fact")
    g = memory.MemoryGraph(tmp_path / "memory.db")
    res = g.import_markdown_dir(src, source_host="claude")
    assert res["imported"] == 1 and res["skipped_secret"] == 1
    assert [e["name"] for e in g.search("Useful")] == ["b_ok"]


def test_prune_closes_relations_and_traverse_skips_pruned_nodes(tmp_path):
    import sqlite3
    g = memory.MemoryGraph(tmp_path / "memory.db")
    a = g.upsert_entity("alpha")
    b = g.upsert_entity("bravo")
    c = g.upsert_entity("charlie")
    g.add_relation(a["id"], "links_to", b["id"])
    g.add_relation(b["id"], "links_to", c["id"])
    conn = sqlite3.connect(str(g.path))
    conn.execute("UPDATE entities SET updated_ts = 1.0 WHERE id = ?", (b["id"],))
    conn.commit()
    conn.close()
    assert g.prune(stale_days=90)["entity_ids"] == [b["id"]]
    # pruning soft-deletes the entity's relations as well
    assert g.detail(b["id"])["relations"] == []
    assert {n["id"] for n in g.traverse(a["id"], depth=3)["nodes"]} == {a["id"]}
    # a pruned node that gets a fresh relation must still not be returned by traverse
    g.add_relation(a["id"], "links_to", b["id"])
    l2 = g.traverse(a["id"], depth=3)
    assert b["id"] not in {n["id"] for n in l2["nodes"]}
    assert all(ed["dst_id"] != b["id"] for ed in l2["edges"])
    # a pruned root is treated as unknown, like search() does
    with pytest.raises(KeyError):
        g.traverse(b["id"])


def test_reimport_edited_note_supersedes_old_text(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    g = memory.MemoryGraph(tmp_path / "memory.db")
    f = notes / "style.md"
    f.write_text("# Style\nAlways use uv instead of pip.\n")
    g.import_markdown_dir(notes, source_host="claude")
    f.write_text("# Style\nAlways use uv run instead of pip.\n")
    res = g.import_markdown_dir(notes, source_host="claude")
    assert res["imported"] == 1
    active = [o["fact"] for o in g.detail("note:style")["observations"]]
    assert active == ["# Style Always use uv run instead of pip."]
    assert g.stats()["superseded_observations"] == 1
    # re-importing an unchanged file is a no-op: no churn, no new superseded rows
    g.import_markdown_dir(notes, source_host="claude")
    assert len(g.detail("note:style")["observations"]) == 1
    assert g.stats()["superseded_observations"] == 1


def test_add_observation_dedupe_check_is_serialized_with_insert(tmp_path):
    import sqlite3
    import threading
    import time
    g = memory.MemoryGraph(tmp_path / "memory.db")
    e = g.upsert_entity("race")
    # Another writer inserts the same fact and holds the write lock briefly. A correct add_observation
    # must wait for that transaction before its duplicate check, then return the existing row.
    blocker = sqlite3.connect(str(g.path), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    blocker.execute("INSERT INTO observations(entity_id, fact, valid_from, created_ts) VALUES (?, 'same fact', 1.0, 1.0)", (e["id"],))
    t = threading.Thread(target=g.add_observation, args=(e["id"], "same fact"))
    t.start()
    time.sleep(0.3)
    blocker.execute("COMMIT")
    blocker.close()
    t.join(10)
    assert not t.is_alive()
    assert len(g.detail(e["id"])["observations"]) == 1
