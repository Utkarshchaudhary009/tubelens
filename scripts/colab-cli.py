#!/usr/bin/env python3
"""Colab agent CLI: list specs/runtimes, create/delete GPU runtimes, execute Python."""

import argparse
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from colab_mcp import ColabClient, tool_text  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Colab runtime CLI (ADC auth)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("specs", help="list runtime specs and eligibility")
    sub.add_parser("runtimes", help="list active runtimes")
    sub.add_parser("subscription", help="show Colab subscription tier")

    create = sub.add_parser("create", help="create a runtime and wait until ready")
    create.add_argument("--variant", default="VARIANT_GPU")
    create.add_argument("--accelerator", default="T4")
    create.add_argument("--shape", default="SHAPE_STANDARD")

    get = sub.add_parser("get", help="get runtime details")
    get.add_argument("runtime", help="runtime id or runtimes/{id}")

    delete = sub.add_parser("delete", help="delete a runtime")
    delete.add_argument("runtime")
    delete.add_argument("--allow-missing", action="store_true")

    sessions = sub.add_parser("sessions", help="list sessions on a runtime")
    sessions.add_argument("runtime")

    execute = sub.add_parser("exec", help="execute Python code on a runtime")
    execute.add_argument("runtime")
    execute.add_argument("code")

    args = parser.parse_args()
    client = ColabClient()

    if args.cmd == "specs":
        out = tool_text(client.call_tool("list_runtime_specs"))
        specs = out.get("runtimeSpecs", []) if isinstance(out, dict) else []
        eligible = [s for s in specs if s.get("eligible")]
        print(json.dumps({"eligible": eligible, "all": specs}, indent=2))
        return
    if args.cmd == "runtimes":
        print(json.dumps(tool_text(client.call_tool("list_runtimes")), indent=2))
        return
    if args.cmd == "subscription":
        print(json.dumps(tool_text(client.call_tool("get_subscription")), indent=2))
        return
    if args.cmd == "create":
        out = tool_text(
            client.call_tool(
                "create_runtime",
                {
                    "requestId": str(uuid.uuid4()),
                    "runtime": {
                        "runtimeSpec": {
                            "variant": args.variant,
                            "accelerator": args.accelerator,
                            "shape": args.shape,
                        }
                    },
                },
            )
        )
        print(json.dumps(out, indent=2))
        return

    name = args.runtime if args.runtime.startswith("runtimes/") else f"runtimes/{args.runtime}"
    if args.cmd == "get":
        print(json.dumps(tool_text(client.call_tool("get_runtime", {"name": name})), indent=2))
    elif args.cmd == "delete":
        print(
            json.dumps(
                tool_text(
                    client.call_tool(
                        "delete_runtime", {"name": name, "allowMissing": args.allow_missing}
                    )
                ),
                indent=2,
            )
        )
    elif args.cmd == "sessions":
        print(json.dumps(tool_text(client.call_tool("list_sessions", {"parent": name})), indent=2))
    elif args.cmd == "exec":
        out = tool_text(client.call_tool("execute_code", {"runtime": name, "code": args.code}))
        print(json.dumps(out, indent=2) if isinstance(out, dict) else out)


if __name__ == "__main__":
    main()
