"""Python environment of the web renderer. With Nix: re-run under nixpkgs' Python with Playwright, its Chromium and pypdf when started without them (straight from the checkout instead of the installed `web-renderer` command). Without Nix (Windows, macOS, other Linux): use the Playwright installed with the package and download its Chromium on first start (in the background for the MCP server)."""

import os
import shutil
import subprocess
import sys
import threading

NIX_ENV = 'let p = import (builtins.getFlake "nixpkgs") {}; in [ (p.python3.withPackages (ps: [ ps.playwright ps.pypdf ps.websockets ])) p.playwright-driver.browsers ]'


def ensure_playwright():
    """Re-exec `python -m web_renderer` with the same arguments under nixpkgs' Python with Playwright, pypdf and websockets, unless already there (the installed command is)."""
    try:
        import playwright  # noqa: F401
        if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
            return
        if not shutil.which("nix"):
            if sys.argv[1:2] == ["mcp"]:
                # The client gives up if the server does not answer within about 30 s, and the download takes longer: answer at once and let the first render wait.
                start_chromium_download()
            else:
                ensure_chromium()
            return
    except ImportError:
        if not shutil.which("nix"):
            sys.exit("web-renderer: Playwright is missing; install web-renderer as a package (see 'Without Nix' in the README)")
    if os.environ.get("WEB_RENDERER_BOOTSTRAPPED"):
        sys.exit("web-renderer: Playwright still missing after bootstrapping through nix")
    paths = subprocess.run(["nix", "build", "--no-link", "--print-out-paths", "--impure", "--expr", NIX_ENV], capture_output=True, text=True)
    if paths.returncode:
        sys.exit("web-renderer: could not build Playwright from nixpkgs:\n" + paths.stderr[-2000:])
    pyenv = next(p for p in paths.stdout.split() if "python3" in p)
    browsers = next(p for p in paths.stdout.split() if "playwright-browsers" in p)
    package_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=browsers, WEB_RENDERER_BOOTSTRAPPED="1", PYTHONPATH=package_parent)
    os.execve(f"{pyenv}/bin/python3", [f"{pyenv}/bin/python3", "-m", "web_renderer", *sys.argv[1:]], env)


_download = {"thread": None, "error": None}


def start_chromium_download():
    """Run `ensure_chromium` in a background thread; `wait_for_chromium` blocks until it is done."""
    def run():
        try:
            ensure_chromium()
        except Exception as error:  # noqa: BLE001 - reported on the first render
            _download["error"] = error
    _download["thread"] = threading.Thread(target=run, daemon=True)
    _download["thread"].start()


def wait_for_chromium():
    """Block until a download started by `start_chromium_download` has finished; raise its error, if any."""
    if _download["thread"] is not None:
        _download["thread"].join()
    if _download["error"] is not None:
        raise RuntimeError(f"web-renderer: downloading Playwright's Chromium failed: {_download['error']}")


def ensure_chromium():
    """Download Playwright's Chromium unless it is already there. Its progress goes to stderr, since stdout carries the MCP protocol."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        if os.path.exists(p.chromium.executable_path):
            return
    print("web-renderer: downloading Playwright's Chromium (once)", file=sys.stderr)
    # stdin from DEVNULL: on Windows a child that inherits the MCP pipe hangs at start while the server thread blocks in a read on it.
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True)
