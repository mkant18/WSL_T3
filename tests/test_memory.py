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
