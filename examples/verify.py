"""Exercise the CLI and MCP server against a fictional RSS feed on localhost."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
ENVIRONMENT = {"NO_PROXY": "127.0.0.1", "PYTHONIOENCODING": "utf-8"}


class FeedHandler(BaseHTTPRequestHandler):
    message = "A fictional public garden opens on Friday."

    def do_GET(self):
        feed = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<title>Fictional Garden News</title><link>https://example.org/garden</link>
<description>Example notices for the monitor demo.</description>
<item><title>Garden opening</title><link>https://example.org/garden/opening</link>
<guid>garden-opening</guid><pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
<description>{self.message}</description></item>
</channel></rss>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(feed)))
        self.end_headers()
        self.wfile.write(feed)

    def log_message(self, *_):
        pass


def invoke(script, *args):
    cmd = [sys.executable, "-B", str(SCRIPTS / script), *map(str, args)]
    result = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8",
        timeout=25, env={**os.environ, **ENVIRONMENT}
    )
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    return json.loads(result.stdout)


def check(condition, message):
    if not condition:
        raise AssertionError(message)


async def verify_mcp(config, data_root):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", str(SCRIPTS / "mcp_server.py"), "--data-root", str(data_root)],
        env=ENVIRONMENT
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as client:
            await client.initialize()
            tools = await client.list_tools()
            expected = {"collect_once", "monitor_cycle", "pending_notifications", "record_notification_outcome"}
            check({tool.name for tool in tools.tools} == expected, "MCP tool list did not match")
            result = await client.call_tool(
                "collect_once", {"config": config, "task_id": "garden-example"}, read_timeout_seconds=15
            )
            check(not result.is_error, "MCP collection failed")
            saved_result = json.loads((data_root / "garden-example" / "result.json").read_text(encoding="utf-8"))
            check(saved_result["counts"]["new"] == 1, "MCP failed to save the new item")
            check(saved_result["outbox_created"] == 0, "One-off MCP collection enqueued a notification")


def main():
    with TemporaryDirectory(prefix="monitor-example-") as folder, ThreadingHTTPServer(("127.0.0.1", 0), FeedHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            root = Path(folder)
            config = {
                "sources": [{
                    "id": "garden", "category": "community", "kind": "rss",
                    "url": f"http://127.0.0.1:{server.server_port}/feed.xml"
                }]
            }
            config_file = root / "config.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")
            data = root / "cli"
            args = ("run", "--config", config_file, "--data-dir", data, "--mode", "monitor")

            first = invoke("monitor.py", *args)
            check(first["counts"]["new"] == 1 and first["outbox_created"] == 0, "Expected a quiet baseline")
            second = invoke("monitor.py", *args)
            check(second["counts"]["unchanged"] == 1 and second["outbox_created"] == 0, "Expected no duplicate reminder")
            FeedHandler.message = "Update: the fictional garden opens on Saturday."
            third = invoke("monitor.py", *args)
            check(third["counts"]["changed"] == 1 and third["outbox_created"] == 1, "Expected a change candidate")
            events = invoke("notify_bridge.py", "pending", "--data-dir", data)["events"]
            check(len(events) == 1 and events[0]["status"] == "needs_review", "Expected a local review event")
            asyncio.run(verify_mcp(config, root / "mcp"))
            print("PASS: RSS baseline, deduplication, changed item, notification outbox, and MCP stdio collection.")
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
