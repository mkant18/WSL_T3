"""Zero-dependency stdio MCP server for wsl-t3 shared graph memory (JSON-RPC 2.0).

Run via: `python -I -m wsl_t3.memory_mcp` (fanned out to all 5 hosts via harness/mcp_servers.yaml).
Provides L0/L1/L2 progressive-disclosure reads and secret-guarded graph writes.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from .memory import MemoryGraph

SERVER_INFO = {"name": "wsl-t3-memory", "version": "0.1.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "memory_search",
        "description": "L0 progressive-disclosure search: returns compact entity cards (~30 tokens each) with id, type, name, summary, and counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (empty lists recent entities)."},
                "scope": {"type": "string", "description": "Optional scope filter (e.g. 'global' or 'project:wsl_t3')."},
                "entity_type": {"type": "string", "description": "Optional entity type filter (project, tool, decision, preference, concept, etc.)."},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_overview",
        "description": "L1 read: returns one entity card, its immediate 1-hop typed relations, and top active observations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "max_obs": {"type": "integer", "default": 5},
                "max_rels": {"type": "integer", "default": 12},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "memory_traverse",
        "description": "L2 multi-hop graph traversal (1..3 hops) from an entity, returning connected nodes and typed edges.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "depth": {"type": "integer", "default": 2},
                "rel_types": {"type": "array", "items": {"type": "string"}},
                "direction": {"type": "string", "enum": ["out", "in", "both"], "default": "both"},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "memory_detail",
        "description": "L2 read: full entity record, all observations with provenance, and all active relations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "include_superseded": {"type": "boolean", "default": False},
            },
            "required": ["entity_id"],
        },
    },
    {
        "name": "memory_stats",
        "description": "Return counts of active entities, relations, and observations in the shared memory graph.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_upsert_entity",
        "description": "Create or update an entity node in the shared graph. Secrets are rejected.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "entity_type": {"type": "string", "default": "concept"},
                "summary": {"type": "string", "default": ""},
                "entity_id": {"type": "string"},
                "scope": {"type": "string", "default": "global"},
                "confidence": {"type": "number", "default": 0.8},
                "source_host": {"type": "string", "default": ""},
                "source_session": {"type": "string", "default": ""},
            },
            "required": ["name"],
        },
    },
    {
        "name": "memory_add_relation",
        "description": "Add or update a typed directed relation between two existing entities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "src_id": {"type": "string"},
                "rel_type": {"type": "string"},
                "dst_id": {"type": "string"},
                "weight": {"type": "number", "default": 1.0},
                "evidence": {"type": "string", "default": ""},
                "source_host": {"type": "string", "default": ""},
            },
            "required": ["src_id", "rel_type", "dst_id"],
        },
    },
    {
        "name": "memory_add_observation",
        "description": "Attach an atomic fact/observation to an existing entity. Secrets are rejected.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "fact": {"type": "string"},
                "confidence": {"type": "number", "default": 0.8},
                "source_host": {"type": "string", "default": ""},
                "source_session": {"type": "string", "default": ""},
            },
            "required": ["entity_id", "fact"],
        },
    },
    {
        "name": "memory_supersede_observation",
        "description": "Mark an outdated/conflicting observation as superseded and record the replacement fact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "obs_id": {"type": "integer"},
                "new_fact": {"type": "string"},
                "reason": {"type": "string", "default": ""},
                "confidence": {"type": "number", "default": 0.85},
                "source_host": {"type": "string", "default": ""},
                "source_session": {"type": "string", "default": ""},
            },
            "required": ["obs_id", "new_fact"],
        },
    },
]


def _call_tool(graph: MemoryGraph, name: str, args: dict[str, Any]) -> Any:
    if name == "memory_search":
        return graph.search(args.get("query", ""), scope=args.get("scope"), entity_type=args.get("entity_type"), limit=int(args.get("limit", 10)))
    if name == "memory_overview":
        return graph.overview(args["entity_id"], max_obs=int(args.get("max_obs", 5)), max_rels=int(args.get("max_rels", 12)))
    if name == "memory_traverse":
        return graph.traverse(
            args["entity_id"],
            depth=int(args.get("depth", 2)),
            rel_types=args.get("rel_types"),
            direction=str(args.get("direction", "both")),
            limit=int(args.get("limit", 50)),
        )
    if name == "memory_detail":
        return graph.detail(args["entity_id"], include_superseded=bool(args.get("include_superseded", False)))
    if name == "memory_stats":
        return graph.stats()
    if name == "memory_upsert_entity":
        return graph.upsert_entity(
            args["name"],
            entity_type=str(args.get("entity_type", "concept")),
            summary=str(args.get("summary", "")),
            entity_id=args.get("entity_id"),
            scope=str(args.get("scope", "global")),
            confidence=float(args.get("confidence", 0.8)),
            source_host=str(args.get("source_host", "")),
            source_session=str(args.get("source_session", "")),
        )
    if name == "memory_add_relation":
        return graph.add_relation(
            args["src_id"],
            args["rel_type"],
            args["dst_id"],
            weight=float(args.get("weight", 1.0)),
            evidence=str(args.get("evidence", "")),
            source_host=str(args.get("source_host", "")),
        )
    if name == "memory_add_observation":
        return graph.add_observation(
            args["entity_id"],
            args["fact"],
            confidence=float(args.get("confidence", 0.8)),
            source_host=str(args.get("source_host", "")),
            source_session=str(args.get("source_session", "")),
        )
    if name == "memory_supersede_observation":
        return graph.supersede_observation(
            int(args["obs_id"]),
            args["new_fact"],
            reason=str(args.get("reason", "")),
            confidence=float(args.get("confidence", 0.85)),
            source_host=str(args.get("source_host", "")),
            source_session=str(args.get("source_session", "")),
        )
    raise KeyError(f"unknown tool: {name!r}")


def handle_request(graph: MemoryGraph, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 message. Returns response dict, or None for notifications."""
    method = msg.get("method")
    mid = msg.get("id")
    if method == "notifications/initialized" or mid is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            res = _call_tool(graph, tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as e:  # bad argument types (TypeError), sqlite errors, etc. must not kill the stdio loop
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(e)})}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    graph = MemoryGraph()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(msg, dict):
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            else:
                resp = handle_request(graph, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
