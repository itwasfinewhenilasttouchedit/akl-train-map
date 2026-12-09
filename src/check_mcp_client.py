#!/usr/bin/env python3
"""Interop check: drive Hoki's MCP endpoint with the official MCP Python SDK.

Not part of CI (the SDK is not a runtime dependency). Run by
test_agent_e2e.py via MCP_CLIENT_CMD, e.g.
  MCP_CLIENT_CMD="PYTHONPATH=/path/to/mcp-sdk python3 src/check_mcp_client.py" \
      python src/test_agent_e2e.py
Reads HOKI_MCP_URL and HOKI_KEY from the environment; never prints the key.
"""
import asyncio
import json
import os
import sys

import httpx2 as httpx  # mcp>=2 ships httpx2; fall back below for older SDKs  # noqa: F401
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main() -> int:
    url, key = os.environ["HOKI_MCP_URL"], os.environ["HOKI_KEY"]
    http = httpx.AsyncClient(headers={"Authorization": "Bearer " + key}, timeout=30)
    async with http:
        async with streamable_http_client(url, http_client=http) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as s:
                init = await s.initialize()
                tools = await s.list_tools()
                names = sorted(t.name for t in tools.tools)
                res = await s.call_tool("list_stations", {})
                sc = _a(res, "structured_content", "structuredContent") or json.loads(res.content[0].text)
                bad = await s.call_tool("station_departures", {"station": ""})
                server = _a(init, "server_info", "serverInfo").name
                bad_err = _a(bad, "is_error", "isError")
                print(json.dumps({
                    "sdk_protocol": _a(init, "protocol_version", "protocolVersion"), "server": server,
                    "tools": names, "stations": len(sc["data"]["stations"]),
                    "data_kind": sc["meta"]["data_kind"], "bad_call_isError": bad_err}))
                assert server == "hoki" and len(names) == 7
                assert sc["meta"]["data_kind"] == "reference" and bad_err
    return 0


def _a(obj, *names):
    """SDK 1.x uses camelCase attributes, 2.x snake_case."""
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    raise AttributeError(names[0])


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
