"""Entry point of the `web-renderer` command: `web-renderer mcp` runs the MCP server over stdio, anything else is the command line (`web-renderer --help`)."""

import asyncio
import sys

from .environment import ensure_playwright


def main():
    # MCP messages and Markdown are UTF-8; Windows would otherwise use its legacy code page for pipes.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    ensure_playwright()
    if sys.argv[1:2] == ["mcp"]:
        from .mcp_server import serve
        asyncio.run(serve())
    else:
        from .cli import main as cli_main
        cli_main()


if __name__ == "__main__":
    main()
