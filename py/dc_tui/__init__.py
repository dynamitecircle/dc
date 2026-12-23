"""`dc term` — DC Terminal, the Dynamite Circle terminal app (`dc tui` still works).

Ships in the `dynamitecircle` wheel next to the single-file client; Textual is
the `[term]` extra. `dc.py` calls `run(DC, argv)` after a lazy import, so the
stdlib-only CLI never pays for this package unless you launch it.

Python 3.9 or newer, same floor as the client.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Optional, Sequence

__all__ = ["run", "TUI_VERSION"]

TUI_VERSION = "0.1.0"

_MIN_PY = (3, 9)
#: Same floor as the [term] extra in pyproject.toml.
_MIN_TEXTUAL = (6, 0)


def textual_problem() -> str:
    """Why Textual can't run the app ("" when it can): missing, or older than the floor.
    Used by `dc term` and `dc doctor`, so both give the same answer."""
    fix = "pip install --upgrade 'dynamitecircle[term]'"
    try:
        import textual
    except ImportError:
        return "Textual is not installed. Run: " + fix
    version = str(getattr(textual, "__version__", ""))
    found = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
    if found and found < _MIN_TEXTUAL:
        return "Textual %s is too old, %d.%d or newer is needed. Run: %s" % (version, *_MIN_TEXTUAL, fix)
    return ""


def run(dc: Any, argv: Optional[Sequence[str]] = None) -> int:
    """Entry point used by `dc.py` (`DC.run_tui`). Accepts a `DC` instance or
    the class itself. Returns a process exit code."""
    if sys.version_info < _MIN_PY:
        print(f"dc term needs Python {_MIN_PY[0]}.{_MIN_PY[1]}+ (you have "
              f"{sys.version_info[0]}.{sys.version_info[1]}).", file=sys.stderr)
        return 1
    problem = textual_problem()
    if problem:
        print("dc term: " + problem, file=sys.stderr)
        return 1

    argv = list(argv or [])
    if "--help" in argv or "-h" in argv:
        print("usage: dc term [section] [--clear-cache] [--api-url URL]\n\n"
              "  Interactive terminal app for your DC membership.\n"
              "  section: home | rooms | browse | events | locator | trips | following | newtrips | people | search | me | notifications\n"
              "  Keys: 1-7 sections · / palette · r refresh · o open in browser · ? help · q quit\n"
              "  --clear-cache   drop the on-disk response cache before starting\n"
              "  --api-url URL   talk to another Member API (e.g. a local dev server); also DC_API_URL")
        return 0

    from .app import DCApp
    from .cache import DiskCache, cache_dir
    from .data import DataClient, cache_secret

    api_url = os.environ.get("DC_API_URL") or ""
    if not isinstance(dc, type) and getattr(dc, "api_url", None):
        api_url = dc.api_url             # `dc --api-url URL term`: dc.py already took the flag
    if "--api-url" in argv:
        i = argv.index("--api-url")
        api_url = argv[i + 1] if i + 1 < len(argv) else ""
        del argv[i:i + 2]

    # a separate cache per API host, so dev and production data never mix
    root = cache_dir() / api_cache_name(api_url) if api_url else None
    if "--clear-cache" in argv:
        clear_cache(root)

    _tmux_flags()

    if api_url:
        client = (dc if isinstance(dc, type) else type(dc))(api_url=api_url)
        data = DataClient(client, cache=DiskCache(root, secret=cache_secret(client)))
        print("dc term → %s" % api_url, file=sys.stderr)
    else:
        client = dc() if isinstance(dc, type) else dc
        data = None
    app = DCApp(client, argv=[a for a in argv if not a.startswith("--")], data=data)
    app.run()
    return 0


#: tmux keeps its own width table. Unless it counts a flag's regional-indicator
#: letters as wide, it positions them one by one in a pane that does not start at
#: the left edge, and the terminal draws a gray box instead of the flag (and the
#: row loses a column). One entry fixes it for every pane of that tmux server.
_TMUX_RI_WIDTHS = "U+1F1E6-U+1F1FF=2"


def _tmux_flags() -> None:
    """Inside tmux: teach the server that flags are two columns wide, then use real
    flags. If that fails (old tmux, no permission) flags fall back to country codes.
    DC_TUI_FLAGS=0/1 skips this and forces the choice."""
    import subprocess
    if not os.environ.get("TMUX") or os.environ.get("DC_TUI_FLAGS") is not None:
        return
    try:
        current = subprocess.run(["tmux", "show-options", "-sv", "codepoint-widths"],
                                 capture_output=True, text=True, timeout=3)
        if current.returncode != 0:
            return
        if "1F1E6" not in current.stdout.upper():
            added = subprocess.run(["tmux", "set-option", "-as", "codepoint-widths", _TMUX_RI_WIDTHS],
                                   capture_output=True, text=True, timeout=3)
            if added.returncode != 0:
                return
        os.environ["DC_TUI_FLAGS"] = "1"
    except (OSError, subprocess.SubprocessError):
        return


def api_cache_name(api_url: str) -> str:
    """The cache folder for an --api-url server: readable host + a hash of the whole
    URL, so `api-dev.x` and `api.dev.x` (or two ports, or two paths) never share one."""
    import hashlib
    host = re.sub(r"[^A-Za-z0-9]+", "-", api_url.split("//", 1)[-1]).strip("-")[:40]
    return "api-%s-%s" % (host, hashlib.sha1(api_url.rstrip("/").encode("utf-8")).hexdigest()[:10])


def clear_cache(root: Any = None) -> None:
    """`--clear-cache`: drop the on-disk response cache (stdlib only) — the one for
    `root` (an --api-url server's own cache), else the default one."""
    from .cache import DiskCache
    DiskCache(root).clear()
    print("cleared the dc term response cache", file=sys.stderr)
