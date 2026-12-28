#!/usr/bin/env python3
"""Minimal stdlib client for Google's Colab MCP endpoint using Google ADC."""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MCP_URL = "https://colaboratory.googleapis.com/mcp"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_QUOTA_PROJECT = "gen-lang-client-0029498447"
TIMEOUT = 600


def load_adc():
    raw = os.environ.get("GOOGLE_ADC_JSON")
    if raw:
        return json.loads(raw)
    path = Path.home() / ".config/gcloud/application_default_credentials.json"
    return json.loads(path.read_text())


def quota_project(adc):
    return (
        os.environ.get("GOOGLE_CLOUD_PROJECT")
        or adc.get("quota_project_id")
        or DEFAULT_QUOTA_PROJECT
    )


class ColabClient:
    """Refreshes an ADC OAuth token on demand and calls the stateless Colab MCP."""

    def __init__(self, adc=None):
        self.adc = adc or load_adc()
        self.project = quota_project(self.adc)
        self._token = None
        self._expiry = 0

    def access_token(self):
        now = time.time()
        if self._token and now < self._expiry - 300:
            return self._token
        exp = self.adc.get("expiry")
        if self.adc.get("access_token") and exp:
            try:
                from datetime import datetime, timezone

                exp_ts = datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
                if now < exp_ts - 300:
                    self._token = self.adc["access_token"]
                    self._expiry = exp_ts
                    return self._token
            except ValueError:
                pass
        body = urllib.parse.urlencode(
            {
                "client_id": self.adc["client_id"],
                "client_secret": self.adc["client_secret"],
                "refresh_token": self.adc["refresh_token"],
                "grant_type": "refresh_token",
            }
        ).encode()
        req = urllib.request.Request(TOKEN_URL, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        self._token = data["access_token"]
        self._expiry = now + data.get("expires_in", 3600)
        return self._token

    def post(self, payload):
        data = json.dumps(payload).encode()
        headers = {
            "Authorization": f"Bearer {self.access_token()}",
            "x-goog-user-project": self.project,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        req = urllib.request.Request(MCP_URL, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as err:
            raise RuntimeError(f"Colab MCP HTTP {err.code}: {err.read().decode()[:400]}") from err
        if "text/event-stream" in ctype:
            for line in raw.splitlines():
                if line.startswith("data:"):
                    msg = json.loads(line[5:].strip())
                    if msg.get("id") == payload.get("id") or "result" in msg or "error" in msg:
                        return msg
            raise RuntimeError("Colab MCP SSE response contained no JSON-RPC result")
        return json.loads(raw)

    def call_tool(self, name, arguments=None, req_id=1):
        return self.post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }
        )


def tool_text(response):
    result = response.get("result", {})
    if result.get("isError"):
        text = "\n".join(c.get("text", "") for c in result.get("content", []))
        raise RuntimeError(text or "Colab MCP tool error")
    structured = result.get("structuredContent")
    if structured is not None:
        return structured
    return "\n".join(c.get("text", "") for c in result.get("content", []))
