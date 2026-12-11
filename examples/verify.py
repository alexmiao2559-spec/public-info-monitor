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
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
ENVIRONMENT = {"NO_PROXY": "127.0.0.1", "PYTHONIOENCODING": "utf-8"}


class FeedHandler(BaseHTTPRequestHandler):
    message = "A fictional public garden opens on Friday."
    requests = []

    def do_GET(self):
        self.requests.append(self.path)
        if self.path in {"/redirect-feed", "/redirect-page"}:
            self.send_response(302)
            self.send_header("Location", "/redirect-destination")
            self.end_headers()
            return
        if self.path == "/garden.html":
            page = (b"<html><head><title>Garden entrance</title></head>"
                    b"<main>The <strong>blue</strong> gate is open."
                    b"<a href='/garden/entrance'>Entrance</a></main></html>")
            self.write_document(page, "text/html")
            return
        feed = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<title>Fictional Garden News</title><link>https://example.org/garden</link>
<description>Example notices for the monitor demo.</description>
<item><title>Garden opening</title><link>https://example.org/garden/opening</link>
<guid>garden-opening</guid><pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
<description>{self.message}</description></item>
</channel></rss>""".encode()
        self.write_document(feed, "application/rss+xml")

    def write_document(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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


async def verify_mcp(config_file, data_root, rejected_url):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-B", str(SCRIPTS / "mcp_server.py"), "--data-root", str(data_root),
            "--config", str(config_file)
        ],
        env=ENVIRONMENT
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as client:
            await client.initialize()
            tools = await client.list_tools()
            expected = {"collect_once", "monitor_cycle", "pending_notifications", "record_notification_outcome"}
            check({tool.name for tool in tools.tools} == expected, "MCP tool list did not match")

            for tool_name, bad_argument in (
                ("collect_once", {"url": rejected_url}),
                ("monitor_cycle", {"config": {"sources": [{"url": rejected_url}]}}),
            ):
                arguments = {"task_id": "rejected-example", **bad_argument}
                if tool_name == "monitor_cycle":
                    arguments["continuous_monitoring_requested"] = True
                try:
                    await client.call_tool(tool_name, arguments, read_timeout_seconds=15)
                except MCPError as error:
                    check(error.error.code == INVALID_PARAMS, "Expected unexpected arguments to be rejected")
                else:
                    raise AssertionError("MCP accepted caller-supplied collection source settings")

            result = await client.call_tool(
                "collect_once", {"task_id": "garden-example"}, read_timeout_seconds=15
            )
            check(not result.is_error, "MCP collection failed")
            saved_result = json.loads((data_root / "garden-example" / "result.json").read_text(encoding="utf-8"))
            check(saved_result["counts"]["new"] == 2, "MCP failed to save the approved RSS and HTML items")
            check_html(saved_result, rejected_url.rsplit("/", 1)[0])
            check(saved_result["outbox_created"] == 0, "One-off MCP collection enqueued a notification")
            blocked = [source for source in saved_result["sources"] if source["http_status"] == 302]
            check(len(blocked) == 2 and all(source["status"] == "failed" for source in blocked),
                  "MCP did not reject redirects for both RSS and HTML")
            check("/unapproved" not in FeedHandler.requests and "/redirect-destination" not in FeedHandler.requests,
                  "The monitor contacted a URL outside the approved configuration")


def check_html(result, base_url):
    item = next(item for item in result["items"] if item["title"] == "Garden entrance")
    check("The blue gate is open." in item["fact_excerpt"], "HTML selection did not retain nested text")
    check(item["url"] == base_url + "/garden/entrance", "CSS attribute selection lost the relative link")
    check(item["fetch_evidence"]["transport"] == "httpx", "Expected bounded HTTPX transport")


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

            base_url = f"http://127.0.0.1:{server.server_port}"
            garden_page = {
                "id": "garden-page", "category": "community", "kind": "html", "url": base_url + "/garden.html",
                "transport": "scrapling",
                "selectors": {"title": "title::text", "content": "main", "url": "a::attr(href)"},
            }
            config_file.write_text(json.dumps({"sources": [garden_page]}), encoding="utf-8")
            cli_html = invoke("monitor.py", "run", "--config", config_file, "--data-dir", root / "cli-html")
            check_html(cli_html, base_url)
            config["sources"].extend([
                garden_page,
                {"id": "redirect-feed", "category": "community", "kind": "rss", "url": base_url + "/redirect-feed",
                 "transport": "scrapling"},
                {"id": "redirect-page", "category": "community", "kind": "html", "url": base_url + "/redirect-page"},
            ])
            config_file.write_text(json.dumps(config), encoding="utf-8")
            asyncio.run(verify_mcp(config_file, root / "mcp", base_url + "/unapproved"))
            print("PASS: CLI monitoring, MCP approved sources, caller-supplied source rejection, and redirect rejection.")
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
