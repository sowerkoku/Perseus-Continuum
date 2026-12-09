"""CLI commands for Perseus Vault memory provider.

Registers subcommands under `hermes perseus-vault <cmd>`.
Only available when perseus-vault is the active memory provider.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

from . import config as cfg_mod
from .mcp_client import MCPClient, extract_outcome_class, write_disposition

def _get_config() -> dict:
    """Resolve provider config via the greenfield native chain: scoped
    secret env (agent.secret_scope) -> panel config.json (STORAGE_FLAT_JSON)
    -> defaults. No sidecar JSON, no config.yaml section, no legacy bridges."""
    home = str(get_hermes_home())
    return {
        "url": cfg_mod.resolve_url(home),
        "api_key": cfg_mod.get_token(),
        "workspace_hash": cfg_mod.resolve_workspace_hash(home),
    }


def _get_client() -> MCPClient:
    config = _get_config()
    url = config.get("url") or cfg_mod.DEFAULT_URL
    token = config.get("api_key")
    if not token:
        raise RuntimeError(
            "No token configured. Run `hermes memory setup` or set "
            "PERSEUS_VAULT_MCP_TOKEN.")
    # Distinct CLI identity (audit-provenance): hermes-perseus-vault-cli[-suffix]
    suffix = cfg_mod.agent_identity_suffix(str(get_hermes_home()))
    client_name = (f"hermes-perseus-vault-cli-{suffix}" if suffix
                   else "hermes-perseus-vault-cli")
    client = MCPClient(url, token, client_name=client_name)
    init_result = client.initialize()
    if "error" in init_result:
        raise RuntimeError(f"MCP initialize failed: {init_result['error']}")
    return client


def _installed_manifest_version() -> str:
    """Version declared by the plugin.yaml installed next to this file."""
    try:
        p = Path(__file__).resolve().parent / "plugin.yaml"
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return "unknown"


def cmd_status(args) -> int:
    try:
        client = _get_client()
        print("Provider: perseus-vault")
        print(f"Version: {_installed_manifest_version()}")
        print("Connected: True")
        print(f"  URL: {client.url}")
        tools = client.list_tools()
        print(f"  Tools available: {len(tools)}")
    except Exception as e:
        print("Provider: perseus-vault")
        print(f"Version: {_installed_manifest_version()}")
        print("Connected: False")
        print(f"  Error: {e}")
        return 1
    return 0


def cmd_tools(args) -> int:
    try:
        client = _get_client()
        tools = client.list_tools()
        if not tools:
            print("No tools available")
            return 1
        print(f"Available tools ({len(tools)}):")
        for t in tools:
            print(f"  - {t['name']}: {t.get('description', '')[:80]}")
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_call(args) -> int:
    if not args.tool:
        print("Usage: hermes perseus-vault call <tool_name> [json_args]")
        return 1
    try:
        client = _get_client()
        arguments = {}
        if args.json_args:
            try:
                arguments = json.loads(args.json_args)
            except json.JSONDecodeError as e:
                print(f"Invalid JSON: {e}")
                return 1
        result = client.call_tool(args.tool, arguments)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_recall(args) -> int:
    if not args.query:
        print("Usage: hermes perseus-vault recall <query> [--limit N]")
        return 1
    try:
        client = _get_client()
        result = client.call_tool(
            "perseus_vault_recall",
            {"query": args.query, "limit": args.limit or 10, "preview_cap": 400})
        payload = result.get("data")
        if not isinstance(payload, dict):
            try:
                payload = json.loads(result.get("text", "") or "{}")
            except Exception:
                payload = {}
        inner = payload.get("result")
        if isinstance(inner, str):
            try:
                payload = json.loads(inner)
            except Exception:
                pass
        entities = (payload.get("items") or payload.get("results")
                    or payload.get("entities") or [])
        print(f"Found {len(entities)} entities:")
        for e in entities:
            print(f"  - [{e.get('category')}/{e.get('key')}] "
                  f"{str(e.get('summary', e.get('content', '')))[:80]}")
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_semantic(args) -> int:
    if not args.query:
        print("Usage: hermes perseus-vault semantic <query> [--top_k N]")
        return 1
    try:
        client = _get_client()
        result = client.call_tool("perseus_vault_semantic_search",
                                  {"query": args.query, "limit": args.top_k or 10})
        payload = result.get("data")
        if not isinstance(payload, dict):
            try:
                payload = json.loads(result.get("text", "") or "{}")
            except Exception:
                payload = {}
        inner = payload.get("result")
        if isinstance(inner, str):
            try:
                payload = json.loads(inner)
            except Exception:
                pass
        entities = (payload.get("items") or payload.get("results")
                    or payload.get("entities") or [])
        print(f"Found {len(entities)} entities:")
        for e in entities:
            print(f"  - [{e.get('category')}/{e.get('key')}] "
                  f"{str(e.get('summary', e.get('content', '')))[:80]}")
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_remember(args) -> int:
    if not args.category or not args.content:
        print("Usage: hermes perseus-vault remember <category> <content> "
              "[--key KEY] [--type TYPE] [--tags TAGS]")
        return 1
    try:
        client = _get_client()
        config = _get_config()
        call_args = {
            "category": args.category,
            "key": args.key or f"cli-{abs(hash(args.content)) % 100000}",
            "body_json": json.dumps({"summary": args.content}),
            "type": args.type or "insight",
            "tags": args.tags.split(",") if args.tags else [],
        }
        if config.get("workspace_hash"):
            call_args["workspace_hash"] = config["workspace_hash"]
        result = client.call_tool("perseus_vault_remember", call_args)
        # Explicit outcome (greenfield): a write that is not "save"
        # is never reported as a silent success.
        oc = extract_outcome_class(result)
        disp = write_disposition(oc)
        print(f"Remembered: {result.get('ok')} "
              f"(outcome={oc or 'none'}, disposition={disp})")
        print(result.get("text", "")[:400])
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_stats(args) -> int:
    try:
        client = _get_client()
        result = client.call_tool("perseus_vault_stats", {})
        payload = result.get("data")
        if not isinstance(payload, dict):
            try:
                payload = json.loads(result.get("text", "") or "{}")
            except Exception:
                payload = {}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    except Exception as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_config_show(args) -> int:
    config = _get_config()
    safe = {k: v for k, v in config.items() if k != "api_key"}
    print(json.dumps(safe, indent=2))
    return 0


def register_cli(parser) -> None:
    sub = parser.add_subparsers(dest="pv_cmd", required=True)

    sub.add_parser("status", help="Show provider status").set_defaults(func=cmd_status)
    sub.add_parser("tools", help="List available tools").set_defaults(func=cmd_tools)

    p_call = sub.add_parser("call", help="Call a tool directly")
    p_call.add_argument("tool", help="Tool name")
    p_call.add_argument("json_args", nargs="?", help="JSON arguments")
    p_call.set_defaults(func=cmd_call)

    p_recall = sub.add_parser("recall", help="FTS5 keyword recall")
    p_recall.add_argument("query", help="Search query")
    p_recall.add_argument("--limit", type=int, default=10)
    p_recall.set_defaults(func=cmd_recall)

    p_sem = sub.add_parser("semantic", help="Semantic vector search")
    p_sem.add_argument("query", help="Search query")
    p_sem.add_argument("--top_k", type=int, default=10)
    p_sem.set_defaults(func=cmd_semantic)

    p_rem = sub.add_parser("remember", help="Store an entity")
    p_rem.add_argument("category", help="Category")
    p_rem.add_argument("content", help="Content")
    p_rem.add_argument("--key", help="Stable key")
    p_rem.add_argument("--type", default="insight")
    p_rem.add_argument("--tags", help="Comma-separated tags")
    p_rem.set_defaults(func=cmd_remember)

    sub.add_parser("stats", help="Show Vault statistics").set_defaults(func=cmd_stats)
    sub.add_parser("config", help="Show config").set_defaults(func=cmd_config_show)

    def _dispatch(args):
        if hasattr(args, "func"):
            return args.func(args)
        parser.print_help()
        return 1

    parser.set_defaults(func=_dispatch)
