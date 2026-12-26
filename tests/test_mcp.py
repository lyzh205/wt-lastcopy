"""Exercise the adapter across an actual MCP stdio connection."""

import asyncio
import os
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path

from test_batch import WorktreeFixture

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec("mcp"), "install the MCP extra to test stdio")
class StdioTests(WorktreeFixture):
    def test_protocol(self):
        (self.a / "cache" / "草稿").write_bytes(b"hidden content")
        (self.b / "renamed").write_bytes(b"hidden content")
        asyncio.run(self.run_client())

    async def run_client(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable, cwd=str(ROOT),
            args=["-B", "wt_lastcopy.py", "mcp", "--repo", str(self.main)],
            env={"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            check = "check_worktree_removal"
            self.assertEqual(set(tools), {"list_worktrees", check})
            for tool in tools.values():
                self.assertTrue(tool.annotations.readOnlyHint)
                self.assertFalse(tool.annotations.destructiveHint)
                self.assertNotIn("repo", tool.inputSchema["properties"])

            listing = await client.call_tool("list_worktrees", {})
            targets = [item["path"] for item in listing.structuredContent["worktrees"]
                       if not item["main"]]
            self.assertCountEqual(targets, [str(self.a), str(self.b)])
            single = await client.call_tool(check, {"targets": targets[:1]})
            self.assertEqual(single.structuredContent["status"], "no_findings")
            result = await client.call_tool(check, {"targets": targets})
            self.assertEqual(result.structuredContent["status"], "review")
            self.assertEqual(result.structuredContent["summary"]["batch_only_groups"], 1)
            self.assertNotIn("hidden content", str(result))
            for args in [
                {"targets": []},
                {"targets": ["relative"]},
                {"targets": [str(ROOT.parent)]},
                {"targets": targets, "limit": 0},
                {"targets": targets, "limit": 201},
                {"targets": targets, "limit": True},
            ]:
                with self.subTest(args=args):
                    self.assertTrue((await client.call_tool(check, args)).isError)
