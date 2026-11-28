#!/usr/bin/env python3
"""
CLI entrypoint for PiX OS MCP Manager (mcp).
Part of WO-HAT-SKILL-MCP-001.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Add CLI src to path
CLI_SRC = Path(__file__).resolve().parents[1]
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from mcp.mcp_manager import MCPManager


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp",
        description="PiX OS MCP Manager — configure Model Context Protocol servers and scope them to Hat personas.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    # list
    p_list = sub.add_parser("list", aliases=["ls"], help="List configured MCP servers")
    p_list.add_argument("--hat", "-H", default=None, help="Filter servers scoped to Hat persona")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    # add
    p_add = sub.add_parser("add", help="Register or update an MCP server")
    p_add.add_argument("name", help="Unique MCP server name")
    p_add.add_argument("--command", "-c", required=True, help="Executable command (e.g. python3, node, pixos)")
    p_add.add_argument("--args", "-a", nargs="*", default=[], help="Command arguments")
    p_add.add_argument("--description", "-d", default="", help="Description of MCP capabilities")
    p_add.add_argument("--hat", "-H", action="append", help="Scope server to Hat persona(s)")
    p_add.add_argument("--json", action="store_true", help="Output JSON")

    # remove
    p_rm = sub.add_parser("remove", aliases=["rm"], help="Unregister an MCP server")
    p_rm.add_argument("name", help="Server name to remove")
    p_rm.add_argument("--json", action="store_true", help="Output JSON")

    # scope
    p_scope = sub.add_parser("scope", help="Update Hat scoping for an MCP server")
    p_scope.add_argument("name", help="Server name")
    p_scope.add_argument("--hat", "-H", action="append", required=True, help="Hat persona(s) to whitelist")
    p_scope.add_argument("--json", action="store_true", help="Output JSON")

    # test
    p_test = sub.add_parser("test", help="Test startup and responsiveness of an MCP server")
    p_test.add_argument("name", help="Server name to test")
    p_test.add_argument("--json", action="store_true", help="Output JSON")

    # sync
    p_sync = sub.add_parser("sync", help="Sync canonical MCP servers into installed AI harness configs")
    p_sync.add_argument("--json", action="store_true", help="Output JSON")

    # export-hat
    p_exp = sub.add_parser("export-hat", help="Generate ephemeral MCP config JSON for a specific Hat")
    p_exp.add_argument("hat", help="Hat persona name (developer, auditor, operator, coordinator)")
    p_exp.add_argument("--out", "-o", required=True, help="Target JSON output path")
    p_exp.add_argument("--json", action="store_true", help="Output JSON")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    mgr = MCPManager()

    if args.action in ("list", "ls"):
        servers = mgr.list_servers(hat=args.hat)
        if args.json:
            print(json.dumps(servers, indent=2))
            return 0
        hat_filter_str = f" [Hat: {args.hat}]" if args.hat else ""
        print(f"\n=== PiX OS MCP Servers{hat_filter_str} ({len(servers)}) ===")
        print(f"{'NAME':<20} {'COMMAND':<12} {'HATS':<24} {'DESCRIPTION'}")
        print("-" * 80)
        for s in servers:
            hats_str = ",".join(s["hats"])
            desc = s["description"][:25] + ("..." if len(s["description"]) > 25 else "")
            print(f"{s['name']:<20} {s['command']:<12} {hats_str:<24} {desc}")
        print("")
        return 0

    elif args.action == "add":
        res = mgr.add_server(
            name=args.name,
            command=args.command,
            args=args.args,
            description=args.description,
            hats=args.hat,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"✓ Registered MCP server '{args.name}' with command: {args.command} {' '.join(args.args)}")
        return 0

    elif args.action in ("remove", "rm"):
        res = mgr.remove_server(args.name)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("ok"):
                print(f"✓ Removed MCP server '{args.name}'")
            else:
                print(f"✗ Failed to remove server: {res.get('error')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    elif args.action == "scope":
        res = mgr.scope_server(args.name, args.hat)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("ok"):
                print(f"✓ Scoped MCP server '{args.name}' to: {', '.join(res['hats'])}")
            else:
                print(f"✗ Failed to scope server: {res.get('error')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    elif args.action == "test":
        res = mgr.test_server(args.name)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("ok"):
                cnt = res.get("tools_count", 0)
                tools_list = res.get("tools", [])
                tools_str = f" ({cnt} tools: {', '.join(tools_list[:5])}{'...' if len(tools_list) > 5 else ''})" if cnt else ""
                print(f"✓ MCP server '{args.name}' verified via JSON-RPC 2.0 handshake{tools_str}")
            else:
                print(f"✗ MCP server '{args.name}' test failed: {res.get('error')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    elif args.action == "sync":
        res = mgr.sync_mcp()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"✓ Synced MCP configuration to {res['configs_updated']} harness config files.")
        return 0

    elif args.action == "export-hat":
        out_p = Path(args.out).resolve()
        mgr.generate_ephemeral_config(hat=args.hat, output_path=out_p)
        if args.json:
            print(json.dumps({"ok": True, "hat": args.hat, "path": str(out_p)}, indent=2))
        else:
            print(f"✓ Exported Hat '{args.hat}' MCP config to: {out_p}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
