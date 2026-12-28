#!/usr/bin/env python3
"""stdio JSON-RPC bridge to Google's remote Colab MCP endpoint (ADC auth)."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from colab_mcp import ColabClient  # noqa: E402


def main():
    client = ColabClient()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            response = client.post(msg)
        except Exception as err:  # noqa: BLE001 - never leak ADC/token details
            if "id" not in msg:
                continue
            response = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32603, "message": str(err)[:400]},
            }
        if "id" not in msg or response is None:
            continue
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
