#!/usr/bin/env python3
from __future__ import annotations
"""DC Member API client — read and act on your own DC membership data.

A self-contained Python client that wraps the public DC Member API at
https://api.dynamitecircle.com — your own profile, trips, events, virtual
events, tickets, invites, inbox, rooms, chapters, places, and locator
digest. Every endpoint is authenticated with the team member's personal
API key (see SKILL.md for setup).

Compatible with Claude Code, Codex, Gemini CLI, and GitHub Copilot — the
file is plain Python with stdlib only and a small embedded runtime that
provides command registration, argument parsing, and CLI dispatch.

All list-returning commands accept cursor pagination flags
`[--limit N] [--cursor TOKEN]` and return the standard envelope:
`{ items: [...], count: N, cursor: <next-or-null>, has_more: bool }`.

Usage as import:
    from dc import DC
    dc = DC()
    dc.profile()                              # your profile
    dc.profile_update({"headline": "..."})    # patch profile fields
    dc.limits()                               # rate limits + current usage
    dc.announcements()                        # mixed feed of recent broadcast announcements
    dc.announcements_latest()                 # one most-recent announcement per channel
    dc.trips()                                # upcoming trips
    dc.trips(past=True, cursor="abc")         # paged history
    dc.overlaps()                             # destination overlaps
    dc.trip_create(start_date="2026-12-01", end_date="2026-12-05", place_id="ChIJ...")
    dc.trip_update("<tripID>", end_date="2026-12-06")
    dc.trip_delete("<tripID>")
    dc.events()                               # upcoming in-person events
    dc.event_attendees("<eventID>")           # who's attending
    dc.event_rsvp("<eventID>", "yes")         # RSVP yes|maybe|no
    dc.virtual_events()
    dc.virtual_event_rsvp("<sessionID>", "yes")
    dc.tickets(status="valid")
    dc.invites()
    dc.permacode()
    dc.invite_create(email="x@y.com", full_name="X Y")
    dc.inbox()
    dc.rooms()
    dc.browse_rooms("channel")
    dc.chapters()                             # all DC chapters (cities)
    dc.chapter("<cityID>")                    # one chapter + members
    dc.places_search(q="Tokyo")               # Google Places search
    dc.place("<placeID>")                     # Place details
    dc.locator(sections="homeCity,favoriteCities")

Usage as CLI:
    python3 dc.py setup --api-key dk_<api-key>
    python3 dc.py profile
    python3 dc.py profile-update --headline 'CEO at Acme'
    python3 dc.py trips [--past] [--limit N] [--cursor TOKEN]
    ... (run `python3 dc.py help` for the full list)
"""

import base64
import contextlib
import contextvars
import html as _html
import inspect
import json
import os
import re
import sys
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlencode

# ── Cross-platform stdio safety ────────────────────────────────────────
#
# Force UTF-8 on stdout / stderr so emit text and the version-mismatch
# warning don't crash on legacy Windows consoles (cmd.exe defaults to
# cp1252). On Mac and Linux this is a no-op — the streams are already
# UTF-8. `errors="replace"` ensures we never raise UnicodeEncodeError
# even on the most stubborn legacy terminal — characters we can't encode
# get replaced with `?`.
#
# `sys.stdout.reconfigure` was added in Python 3.7. The try/except guard
# protects against fringe cases where stdout has been replaced with a
# non-TextIOWrapper (e.g. some embedded launchers, IDE plugins).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError, OSError):
        pass

# Optional MCP support — only loaded when the user runs `python3 dc.py --mcp`.
# CLI and Python-import users have zero dependencies.
try:
    from mcp.server import Server as _MCPServer
    from mcp import types as _mcp_types
    from mcp.shared.message import SessionMessage as _MCPSessionMessage
    _MCP_AVAILABLE = True
except ImportError:
    _MCP_AVAILABLE = False


@contextlib.asynccontextmanager
async def _mcp_stdio_server():
    """MCP stdio transport with buffered streams for Python SDK compatibility."""
    if not _MCP_AVAILABLE:
        raise RuntimeError("MCP package is not available")

    import asyncio

    import anyio

    read_stream_writer, read_stream = anyio.create_memory_object_stream(100)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(100)

    def _stdout_write(line: str):
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    async def stdin_reader():
        try:
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader()
            protocol = asyncio.StreamReaderProtocol(reader)
            await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
            async with read_stream_writer:
                while True:
                    raw_line = await reader.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace")
                    try:
                        message = _mcp_types.JSONRPCMessage.model_validate_json(line)
                    except Exception as exc:  # noqa: BLE001
                        await read_stream_writer.send(exc)
                        continue
                    await read_stream_writer.send(_MCPSessionMessage(message))
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdout_writer():
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    payload = session_message.message.model_dump_json(
                        by_alias=True,
                        exclude_none=True,
                    )
                    _stdout_write(payload)
                    await asyncio.sleep(0)
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as tg:
        tg.start_soon(stdin_reader)
        tg.start_soon(stdout_writer)
        try:
            yield read_stream, write_stream
        finally:
            await read_stream.aclose()
            await write_stream.aclose()
            await read_stream_writer.aclose()
            await write_stream_reader.aclose()


# ── Client version ──────────────────────────────────────────────────────
# Bump manually when this client catches up to a new API version. Sent as
# the User-Agent on every request; compared against the server's
# `X-API-Version` header to warn the user when they're behind.
DC_API_VERSION = "2.8.1"


# ════════════════════════════════════════════════════════════════════════
#  Embedded mini-runtime
# ════════════════════════════════════════════════════════════════════════


class DCError(RuntimeError):
    """Raised by client code when validation, auth, or API calls fail.

    `code` is the API's machine error (`unauthorized`, `profile_not_found`,
    `rate_limited`, …) when the failure came from the API; it decides the
    CLI exit code (see `exit_code_for`)."""

    def __init__(self, message: str = "", *, code: str = ""):
        super().__init__(message)
        self.code = code or ""


class UsageError(DCError):
    """Raised when the CLI is invoked with the wrong arguments."""


class NetworkError(DCError):
    """Raised when the API could not be reached at all."""


#: CLI exit codes — one per error class, so scripts can branch on them.
EXIT_OK = 0
EXIT_ERROR = 1          # anything else the API refused or the client could not do
EXIT_USAGE = 2          # wrong arguments / validation_error
EXIT_AUTH = 3           # missing or invalid API key, no permission (incl. ticket_required)
EXIT_NOT_FOUND = 4      # the thing does not exist or is not visible to you
EXIT_RATE_LIMITED = 5   # per-minute / per-day budget spent
EXIT_NETWORK = 6        # could not reach the API


#: CSI escape sequences and C0/C1 control characters: never echoed from API text into a table.
_TERMINAL_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def exit_code_for(err: Exception) -> int:
    """The CLI exit code for an exception (documented in README + SKILL.md)."""
    if isinstance(err, UsageError):
        return EXIT_USAGE
    if isinstance(err, NetworkError):
        return EXIT_NETWORK
    code = (getattr(err, "code", "") or "").lower()
    text = str(err).lower()
    # auth first: `invalid_api_key` would otherwise match the `invalid_` usage prefix
    if code in ("unauthorized", "forbidden", "invalid_api_key", "api_key_revoked") \
            or (code.endswith("_required") and code != "q_required") \
            or "missing required environment variable: dc_api_key" in text:
        return EXIT_AUTH
    if code in ("validation_error", "invalid_request", "q_required") or code.startswith("invalid_"):
        return EXIT_USAGE
    if code == "not_found" or code.endswith("_not_found"):
        return EXIT_NOT_FOUND
    if code in ("rate_limited", "too_many_requests"):
        return EXIT_RATE_LIMITED
    return EXIT_ERROR


# ── Emit sink ──────────────────────────────────────────────────────────
#
# `Runtime.emit(*args)` is the public way for command code to send extra
# text back to the calling agent (follow-up instructions, context hints,
# friendly status). When no command is in flight the call falls back to
# `print(...)` so it is always safe to use.
#
# The dispatcher sets `_EMIT_SINK` to a list-appender for the duration of
# each command. Anything emitted lands in the buffer, and the dispatcher
# decides where to surface it: CLI prints it to stderr after the result;
# the MCP server appends it as an extra `TextContent`; Python callers get
# it on `result.emitted`.
_EMIT_SINK: contextvars.ContextVar = contextvars.ContextVar(
    "dc_emit_sink", default=None,
)


# ── .env loader ────────────────────────────────────────────────────────

def _env_file_path(source_file: str) -> Path:
    """Return the client-local .env path — `<dc_dir>/.env.dc` next to this file."""
    return Path(source_file).resolve().parent / ".env.dc"


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ if not already set.

    Zero-dependency parser — supports plain `KEY=VALUE` lines, optional
    quotes around the value, and `#` comments. Existing env vars win.
    """
    if not path.is_file():
        return
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if (value.startswith('"') and value.endswith('"')) or \
               (value.startswith("'") and value.endswith("'")):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


def _write_dotenv_value(path: Path, key: str, value: str) -> None:
    """Append or replace a KEY=VALUE entry in a .env file (atomic write)."""
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
    new_line = f"{key}={value}"
    replaced = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(f"{key}="):
            lines[i] = new_line
            replaced = True
            break
    if not replaced:
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ── @skill_command decorator ───────────────────────────────────────────

def skill_command(*, name: str, help: str = "", parser=None, args: dict | None = None):
    """Mark a method as a CLI command.

    Args:
        name:   public command name (kebab-case)
        help:   one-line description shown in `help`
        parser: optional staticmethod that converts raw_args → (args, kwargs)
        args:   optional per-flag schema hints used to generate richer MCP
                tool input schemas. Keys are kebab-case flag names (matching
                what the CLI accepts). Values are dicts with any of:
                  - type:        "string" | "integer" | "boolean" | "number"
                  - description: human-readable explanation
                  - required:    bool (default False)
                  - enum:        list of allowed values
                  - format:      "date" | "email" | etc. (JSON Schema format)
                  - default:     default value when omitted
                Example:
                    args={
                        "start-date": {"type": "string", "format": "date", "required": True,
                                       "description": "YYYY-MM-DD"},
                        "status":     {"type": "string", "enum": ["yes", "maybe", "no"],
                                       "required": True},
                    }
                When omitted, the MCP tool schema falls back to
                `{type: object, additionalProperties: true}` (still works,
                just less helpful for the agent).
    """
    def wrap(fn):
        fn._skill_command = {
            "name":   name,
            "help":   help,
            "parser": parser,
            "args":   args,
        }
        return fn
    return wrap


def _build_input_schema(arg_specs: dict | None, *, positional: list[str] | None = None) -> dict:
    """Convert a `@skill_command(args=...)` dict into a JSON Schema object.

    `positional` lists positional args derived from the wrapper signature.
    Each positional arg is exposed as a required named field — agents pass
    them as named keys (snake_case, e.g. `{"event_id": "abc"}`) and the
    dispatcher translates them back to positional CLI args.

    Positional names are only auto-included when they don't collide with
    a flag in `arg_specs` and the name doesn't look like a parser-collected
    bag (e.g. `fields` for `profile-update`, where the parser collects all
    unknown flags into a single dict).
    """
    if arg_specs is None and not positional:
        return {"type": "object", "additionalProperties": True}

    arg_specs = arg_specs or {}
    properties: dict = {}
    required: list[str] = []

    # Skip auto-included positional names that look like parser-collected
    # bags or that already appear in arg_specs.
    _PARSER_BAG_NAMES = {"fields", "raw_args", "raw-args", "kwargs", "_unused"}

    for arg_name in (positional or []):
        if arg_name in _PARSER_BAG_NAMES:
            continue
        if arg_name in arg_specs:
            continue
        properties[arg_name] = {
            "type":        "string",
            "description": f"Positional argument: {arg_name}",
        }
        required.append(arg_name)

    for flag_name, spec in arg_specs.items():
        # Skip sentinel keys (start with underscore) — they configure the
        # schema rather than describing a real flag.
        if flag_name.startswith("_"):
            continue
        prop = {"type": spec.get("type", "string")}
        if "description" in spec:
            prop["description"] = spec["description"]
        if "enum" in spec:
            prop["enum"] = spec["enum"]
        if "format" in spec:
            prop["format"] = spec["format"]
        if "default" in spec:
            prop["default"] = spec["default"]
        properties[flag_name] = prop
        if spec.get("required"):
            required.append(flag_name)

    # If any spec has `additional: True`, the schema accepts unknown flags
    # too. This is for commands like `profile-update` whose parser collects
    # every `--<key> <value>` flag — the listed args= entries are common
    # examples but the agent is free to send more.
    accept_extras = any(
        isinstance(spec, dict) and spec.get("additional") is True
        for spec in arg_specs.values()
    )

    # MCP tool fields are snake_case (Python / JSON convention). The CLI flags
    # and the `args=` schema keys stay kebab-case; we convert ONLY here, at the
    # MCP boundary. `_call_tool` does the reverse (snake field -> kebab flag)
    # when bridging back to the CLI parser. Command/flag names are lowercase
    # kebab with no underscores, so the dash<->underscore swap is reversible.
    properties = {k.replace("-", "_"): v for k, v in properties.items()}
    required = [r.replace("-", "_") for r in required]

    schema: dict = {
        "type":                 "object",
        "properties":           properties,
        "additionalProperties": True if accept_extras else False,
    }
    if required:
        schema["required"] = required
    return schema


# ── MCP tool annotations ───────────────────────────────────────────────
#
# Commands that MUTATE the caller's DC account data. Everything else is a
# read. Mirrors the hosted MCP server's method-based annotations (where every
# GET is readOnly) so the two surfaces advertise the same safety hints — which
# lets clients auto-approve reads and flag writes. Names are the kebab CLI
# command names. `setup` writes the local .env.dc (still a mutation, but local,
# not network — see openWorldHint below).
# Derived from the actual HTTP verbs each command issues (POST/PATCH/PUT/DELETE
# = write; GET = read), verified by tests/test_annotations.py which re-derives
# this set from the source and fails on drift. `setup` is the one local-only
# write (it persists .env.dc; no network).
_WRITE_COMMANDS = frozenset({
    "setup",
    "profile-update", "profile-match",
    "trip-create", "trip-update", "trip-delete", "trip-refresh",
    "event-rsvp", "virtual-event-rsvp", "session-bookmark", "meetup-rsvp",
    "event-free-slots",
    "room-subscribe", "room-unsubscribe", "room-mute", "room-unmute",
    "room-archive", "room-unarchive", "room-pin", "room-unpin",
    "room-read", "room-unread",
    "follow-profile", "unfollow-profile", "follow-chapter", "unfollow-chapter",
    "invite-create", "calendar-update", "notifications-update",
    "locator-settings-update", "report-issue",
    "alerts-create", "alerts-update", "alerts-delete", "interests-update",
})
# Irreversible data removal — sets destructiveHint. (Un-toggles like
# `unfollow-*` / `room-unsubscribe` are reversible, so NOT destructive.)
_DESTRUCTIVE_COMMANDS = frozenset({"trip-delete"})
# Purely local commands — no outbound network, so openWorldHint is False.
_LOCAL_COMMANDS = frozenset({"setup", "workflows"})


def _tool_annotations(command_name: str) -> dict:
    """MCP annotation hints for a command (accepts snake or kebab name).

    Returns a plain dict of the hint fields so it's unit-testable without the
    `mcp` package; `run_mcp` wraps it in `mcp.types.ToolAnnotations`.
    """
    kebab = command_name.replace("_", "-")
    is_write = kebab in _WRITE_COMMANDS
    return {
        "readOnlyHint":    not is_write,
        "destructiveHint": kebab in _DESTRUCTIVE_COMMANDS,
        "openWorldHint":   kebab not in _LOCAL_COMMANDS,
    }


# ── Argument helpers ───────────────────────────────────────────────────

class ArgHelpers:
    """Static helpers for common CLI argument parsing patterns."""

    @staticmethod
    def parse_flags(args):
        """Split --flag=value and --flag value pairs from positional args.

        Supports three flag styles:
        - --key=value (single token)
        - --key value (two tokens, value must not start with --)
        - --flag (boolean, no value)

        Returns:
            tuple: (positional_args, flags_dict)
        """
        positional = []
        flags: dict = {}
        i = 0
        while i < len(args):
            arg = args[i]
            if arg.startswith("--"):
                key = arg[2:]
                if "=" in key:
                    k, val = key.split("=", 1)
                    flags[k] = val
                    i += 1
                elif i + 1 < len(args) and not args[i + 1].startswith("--"):
                    flags[key] = args[i + 1]
                    i += 2
                else:
                    flags[key] = True
                    i += 1
            else:
                positional.append(arg)
                i += 1
        return positional, flags

    @staticmethod
    def _coerce_flag_value(value, spec, *, name):
        """Coerce one parsed flag value to the type declared in `spec`.

        `value` is a str (from `--flag value` / `--flag=value`) or `True`
        (a bare `--flag`, which the MCP bridge emits for a boolean `true`).
        Unspecified/unknown types pass through as a stripped string.
        """
        ftype = (spec or {}).get("type")
        if ftype == "boolean":
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}
        if isinstance(value, bool):
            # Bare `--flag` on a non-boolean field — pass the bool through.
            return value
        sval = str(value).strip()
        if ftype == "integer":
            try:
                return int(sval)
            except (TypeError, ValueError):
                raise UsageError(f"--{name} must be an integer (got {sval!r})")
        if ftype == "number":
            try:
                return int(sval) if sval.lstrip("+-").isdigit() else float(sval)
            except (TypeError, ValueError):
                raise UsageError(f"--{name} must be a number (got {sval!r})")
        return sval

    @staticmethod
    def auto_parse_declared_flags(cmd_name, sig_params, arg_specs, flags):
        """Route a command's declared `args=` flags to wrapper kwargs.

        The MCP→CLI bridge serializes every non-positional tool input as
        `--flag value` (or a bare `--flag` for a boolean). A command that
        declares an `args=` schema but registers no custom `parser=` would
        otherwise reject its own declared flags (the no-parser branch in
        `_invoke`), breaking it for every MCP caller. This maps each
        kebab-case flag to the wrapper's matching snake_case parameter and
        coerces the value to the declared type. Flags that don't match any
        parameter still raise UsageError.
        """
        named = {
            p.name for p in sig_params
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                          inspect.Parameter.KEYWORD_ONLY)
        }
        accepts_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params
        )
        kwargs: dict = {}
        unknown: list = []
        for raw_key, value in flags.items():
            key = raw_key.replace("-", "_")
            if key not in named and not accepts_var_kw:
                unknown.append(raw_key)
                continue
            spec = arg_specs.get(raw_key) or arg_specs.get(key) or {}
            kwargs[key] = ArgHelpers._coerce_flag_value(value, spec, name=raw_key)
        if unknown:
            raise UsageError(
                f"Command '{cmd_name}' does not accept flag(s): {sorted(unknown)}"
            )
        return kwargs

    @staticmethod
    def require_args(raw_args, count, usage):
        """Raise UsageError if fewer than `count` positional args were given."""
        if len(raw_args) < count:
            raise UsageError(usage)

    @staticmethod
    def parse_int(value, *, name: str = "value", default: int | None = None) -> int:
        if value is None or value == "":
            if default is not None:
                return default
            raise UsageError(f"--{name} is required")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise UsageError(f"--{name} must be an integer (got {value!r})")

    @staticmethod
    def parse_pagination(raw_args, *, defaults: dict | None = None):
        """Pull --limit / --cursor out of raw_args; return (pagination, remaining).

        defaults: {"limit": int} — the limit used when --limit is absent.
        """
        defaults = defaults or {}
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        pag = {
            "limit":  ArgHelpers.parse_int(flags.pop("limit", defaults.get("limit", 50)), name="limit"),
            "cursor": flags.pop("cursor", None) or None,
        }
        rest: list = list(positionals)
        for k, v in flags.items():
            rest.append(f"--{k}")
            if v is not True:
                rest.append(str(v))
        return pag, rest

    @staticmethod
    def envelope(items, *, cursor=None) -> dict:
        """Standard list-response shape: items, count, cursor, has_more."""
        items = list(items or [])
        return {
            "items":    items,
            "count":    len(items),
            "cursor":   cursor or None,
            "has_more": bool(cursor),
        }


# ── HTTP client (stdlib only) ──────────────────────────────────────────

#: Server-side credential failures behind an HTML 500 (an expired Google
#: login behind a local API, a broken service account). Kept as a prefix the
#: TUI recognises even when the detail itself gets cut short.
_CREDENTIAL_SIGNS = ("Getting metadata from plugin failed", "invalid_grant", "invalid_rapt",
                     "Could not load the default credentials")
CREDENTIAL_PREFIX = "server credentials failed"


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def strip_tags(text: str) -> str:
    """Drop <...> tags in one linear pass (a regex rescans on every stray '<')."""
    parts = str(text).split("<")
    out = [parts[0]]
    for part in parts[1:]:
        end = part.find(">")
        out.append(" " + part[end + 1:] if end >= 0 else "<" + part)
    return "".join(out)


def _error_body_text(raw: str, limit: int = 200) -> str:
    """A non-JSON error body as one readable line.

    Proxies and framework error pages answer with HTML; showing that markup
    to a member (or in a TUI card) is useless. Prefer the <pre> block, then
    the <body> text, then the <title>; strip tags, entities and terminal
    control sequences, and collapse whitespace. The input is capped and every
    step is linear, so a huge or malformed page stays cheap."""
    text = str(raw or "")[:20000]
    credential = any(sign in text for sign in _CREDENTIAL_SIGNS)
    lower = text.translate(_ASCII_LOWER)        # ASCII only: offsets stay valid for the original
    if "</" in text or "<!doctype" in lower or "<html" in lower:
        found = ""
        for tag in ("pre", "body", "title"):
            start = lower.find("<" + tag)
            open_end = lower.find(">", start) if start >= 0 else -1
            close = lower.find("</" + tag, open_end) if open_end >= 0 else -1
            if close > open_end >= 0:
                found = strip_tags(text[open_end + 1:close])
                if found.strip():
                    break
        text = found or strip_tags(text)
    text = _TERMINAL_CONTROL.sub("", _html.unescape(text))
    text = " ".join(text.split()) or "no details"
    if credential:
        text = "%s: %s" % (CREDENTIAL_PREFIX, text)
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."

class HttpClient:
    """Minimal urllib-based HTTP client — GET/POST/PATCH/DELETE returning JSON.

    Always sends `User-Agent: dc-py/<DC_API_VERSION>` so server-side
    logs can attribute traffic to the client. Reads the server's
    `X-API-Version` response header and notifies a registered observer
    (used by `_VersionTracker` to warn users when their client is behind).

    Handles HTTP 429 (rate limited) automatically: parses `Retry-After`
    (preferred — RFC 7231 standard) or `X-RateLimit-Reset` (DC's epoch
    timestamp), waits the indicated time, and retries up to
    `HttpClient.max_retries` times. Configurable via the `--max-retries N`
    and `--no-retry` global CLI flags, or by setting the class attributes
    before any request.
    """

    # Module-level observer: called once per response with the server's
    # X-API-Version header value (or None if missing). Set by
    # `_VersionTracker.attach()` at runtime construction time.
    _on_server_version = None  # type: ignore[var-annotated]
    _on_response = None  # Optional[Callable[[method, url, status, headers], None]] — see request()

    # Retry policy. Mutable so dispatch() can adjust based on CLI flags.
    max_retries: int = 1          # number of retries on 429 (1 by default)
    max_retry_wait: int = 120     # cap any single wait at 2 minutes
    fallback_retry_wait: int = 60 # used when neither header is present

    @staticmethod
    def _parse_retry_seconds(headers, *, body: dict | None = None) -> int:
        """Extract seconds-to-wait from a 429 response.

        Order of preference:
          1. `Retry-After` header — RFC 7231 standard, may be seconds OR HTTP-date
          2. `X-RateLimit-Reset` header — DC's per-window epoch timestamp
          3. Number embedded in the JSON body's `message` field (e.g.
             "Try again in 32 seconds.") — last-ditch fallback
          4. `HttpClient.fallback_retry_wait` (60s) — gives up gracefully
        """
        if not headers:
            headers = {}

        # 1. Retry-After (seconds form)
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after:
            try:
                return max(1, int(float(retry_after)))
            except (TypeError, ValueError):
                pass  # may be HTTP-date — fall through to the next strategy

        # 2. X-RateLimit-Reset (epoch seconds)
        reset_raw = headers.get("X-RateLimit-Reset") or headers.get("x-ratelimit-reset")
        if reset_raw:
            try:
                reset_ts = int(reset_raw)
                import time as _time
                wait = reset_ts - int(_time.time())
                if wait > 0:
                    return wait
            except (TypeError, ValueError):
                pass

        # 3. Parse "Try again in N seconds." from the body message
        if body and isinstance(body, dict):
            msg = str(body.get("message", ""))
            import re as _re
            match = _re.search(r"in (\d+)\s*second", msg, _re.IGNORECASE)
            if match:
                try:
                    return max(1, int(match.group(1)))
                except (TypeError, ValueError):
                    pass

        # 4. Last-resort fallback
        return HttpClient.fallback_retry_wait

    @staticmethod
    def request(method: str, url: str, *, headers: dict | None = None, body: dict | None = None) -> dict:
        data = None
        hdrs = dict(headers or {})
        hdrs.setdefault("User-Agent", f"dc-py/{DC_API_VERSION}")
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")

        # Outer retry loop — re-attempts on 429 only. All other errors and
        # successes fall through to a single response.
        attempt = 0
        while True:
            req = urlrequest.Request(url, data=data, headers=hdrs, method=method.upper())
            status: int | None = None
            resp_headers: dict = {}
            raw: str = "{}"
            try:
                with urlrequest.urlopen(req, timeout=30) as resp:
                    raw = resp.read().decode("utf-8") or "{}"
                    resp_headers = dict(resp.headers)
                    status = resp.status
            except urlerror.HTTPError as e:
                status = e.code
                try:
                    resp_headers = dict(e.headers or {})
                except Exception:
                    resp_headers = {}
                try:
                    err_body = e.read() or b""
                except Exception:
                    err_body = b""
                charset = "utf-8"
                try:
                    charset = e.headers.get_content_charset() or "utf-8"
                except Exception:
                    pass
                try:
                    raw = err_body.decode(charset, errors="replace")
                except (LookupError, UnicodeError):  # unknown or unusable charset name
                    raw = err_body.decode("utf-8", errors="replace")
                raw = raw or "{}"
            except urlerror.URLError as e:
                raise NetworkError(f"Network error contacting {url}: {e.reason}")

            # Always notify the version-tracker — works on success and error
            server_version = resp_headers.get("X-API-Version") or resp_headers.get("x-api-version")
            if HttpClient._on_server_version and server_version:
                HttpClient._on_server_version(server_version)
            # Generic response observer (status + headers) — the TUI reads the
            # X-RateLimit-* headers off every response to pace itself. Never
            # raises: an observer failure must not break the request.
            if HttpClient._on_response:
                try:
                    HttpClient._on_response(method.upper(), url, status, resp_headers)
                except Exception:
                    pass

            # Parse the body (best-effort)
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                if status is not None and status >= 400:
                    return {"ok": False, "error": "http_error",
                            "message": f"HTTP {status}: {_error_body_text(raw)}"}
                raise DCError(f"Non-JSON response from {url}: {raw[:200]}")

            # Retry on 429 if budget allows
            if status == 429 and attempt < HttpClient.max_retries:
                wait = min(HttpClient._parse_retry_seconds(resp_headers, body=payload),
                           HttpClient.max_retry_wait)
                attempt += 1
                Runtime.emit(
                    f"Rate limited (HTTP 429) — waiting {wait}s before retry "
                    f"{attempt}/{HttpClient.max_retries}..."
                )
                import time as _time
                _time.sleep(wait)
                continue

            return payload

    @staticmethod
    def get(url, **kw):    return HttpClient.request("GET",    url, **kw)
    @staticmethod
    def post(url, **kw):   return HttpClient.request("POST",   url, **kw)
    @staticmethod
    def patch(url, **kw):  return HttpClient.request("PATCH",  url, **kw)
    @staticmethod
    def delete(url, **kw): return HttpClient.request("DELETE", url, **kw)


# ── Version mismatch warning ───────────────────────────────────────────

class _VersionTracker:
    """Compare the server's X-API-Version against DC_API_VERSION; emit a
    one-shot stderr warning when the server has new features.

    Rules:
    - Major or minor bump on the server → warn (this client is behind)
    - Patch-only bump → silent (per-version-strategy: patch is bug fix)
    - Server version older than client → silent (we don't tell the user
      to downgrade — they're running newer client; that's fine)
    - Warning fires once per process to avoid spamming script users
    """

    _warned = False

    @staticmethod
    def _parse(version: str) -> tuple[int, int, int] | None:
        try:
            parts = version.strip().split(".")
            if len(parts) < 2:
                return None
            major = int(parts[0])
            minor = int(parts[1])
            patch = int(parts[2]) if len(parts) >= 3 else 0
            return major, minor, patch
        except (ValueError, AttributeError):
            return None

    @classmethod
    def observe(cls, server_version: str) -> None:
        if cls._warned:
            return
        server = cls._parse(server_version)
        client = cls._parse(DC_API_VERSION)
        if not server or not client:
            return
        # Major or minor newer on server → client is behind on features
        if server[0] > client[0] or (server[0] == client[0] and server[1] > client[1]):
            cls._warned = True
            print(
                f"\n⚠  DC API has new features available "
                f"(server {server_version}, this client built for {DC_API_VERSION}).\n"
                f"   Update the dc client: cd <your dc clone> && git pull\n",
                file=sys.stderr,
            )

    @classmethod
    def attach(cls) -> None:
        """Wire HttpClient → version-tracker observer. Call once at startup."""
        HttpClient._on_server_version = cls.observe


def _silence_version_banner() -> None:
    """`--quiet` means nothing on stdout or stderr: skip the update notice too."""
    for obj in list(globals().values()):
        if isinstance(obj, type) and hasattr(obj, "_warned") and hasattr(obj, "observe"):
            obj._warned = True


# ── Runtime base class ───────────────────────────────────────────────────

class Result:
    """Wraps a command's return value alongside any text emitted during the call.

    Behaves transparently like the underlying ``data`` for callers that don't
    care about emit — delegates iteration, indexing, length, bool, and
    dict-style access to ``self.data``. The ``emitted`` attribute holds any
    text produced via ``Runtime.emit()`` during command execution.

    Callers that don't care about emit simply use the object as if it were
    the raw result (`result["userID"]`, `for item in result["items"]:`, etc.).
    Callers that want the emit log access ``result.emitted``.
    """

    __slots__ = ("data", "emitted")

    def __init__(self, data, emitted: str = ""):
        self.data = data
        self.emitted = emitted

    # Transparent delegation -------------------------------------------------
    def __getitem__(self, key):     return self.data[key]
    def __setitem__(self, k, v):    self.data[k] = v
    def __contains__(self, item):   return item in self.data
    def __iter__(self):             return iter(self.data)
    def __len__(self):              return len(self.data)
    def __bool__(self):             return bool(self.data)
    def __eq__(self, other):        return self.data == (other.data if isinstance(other, Result) else other)

    def get(self, key, default=None):
        if isinstance(self.data, dict):
            return self.data.get(key, default)
        raise AttributeError(f"'{type(self.data).__name__}' has no attribute 'get'")

    def keys(self):
        if isinstance(self.data, dict):
            return self.data.keys()
        raise AttributeError(f"'{type(self.data).__name__}' has no attribute 'keys'")

    def values(self):
        if isinstance(self.data, dict):
            return self.data.values()
        raise AttributeError(f"'{type(self.data).__name__}' has no attribute 'values'")

    def items(self):
        if isinstance(self.data, dict):
            return self.data.items()
        raise AttributeError(f"'{type(self.data).__name__}' has no attribute 'items'")

    def __repr__(self):
        return f"Result(data={self.data!r}, emitted={self.emitted!r})"

    def __str__(self):
        return str(self.data) if self.data is not None else ""


class Runtime:
    """Lightweight base class — env loading, command registration, dispatch."""

    def __init__(self, name: str, source_file: str):
        self.name = name
        self.source_file = source_file
        self.env_path = _env_file_path(source_file)
        _load_dotenv(self.env_path)
        self.api_url: str | None = None
        self._commands: dict = {}

    # ── Emit ─────────────────────────────────────────────────────────
    #
    # Skills call `self.emit("instruction text")` during command
    # execution to send follow-up guidance back to the calling agent.
    # When a sink is registered (set by `_invoke()` for the duration of
    # each command), emitted text lands in the buffer instead of stdout.
    # When no sink is registered, `emit()` falls back to `print(...)` so
    # it is always safe to call.
    #
    # The dispatcher decides where to surface buffered emit:
    #   - CLI:  prints to stderr after the formatted result
    #   - MCP:  appended as a second TextContent item with an "📣 emit:" prefix
    #   - Python import: returned on `result.emitted` when wrapping is enabled

    @staticmethod
    def emit(*args, sep: str = " ", end: str = "\n", file=None, flush: bool = False) -> None:
        """Send follow-up text — or structured JSON — to the calling agent.

        Mirrors `print(...)` for plain text use, with one extra trick: any
        dict/list argument is auto-serialized as pretty-printed JSON. So both
        of these work:

            self.emit("Trip created. Run `dc trips` to see it.")
            self.emit({"hint": "next-step", "command": "trips"})

        Routed through the active emit sink when one is registered (during
        command dispatch), or passes through to `print(...)` when no sink is
        set — making `emit()` always safe to call.
        """
        rendered_parts: list[str] = []
        for arg in args:
            if isinstance(arg, (dict, list, tuple)):
                rendered_parts.append(json.dumps(arg, indent=2, ensure_ascii=False, default=str))
            else:
                rendered_parts.append(str(arg))

        sink = _EMIT_SINK.get()
        target = sys.stdout if file is None else file
        if sink is not None and target is sys.stdout:
            sink(sep.join(rendered_parts) + end)
            return
        print(*rendered_parts, sep=sep, end=end, file=file, flush=flush)

    def _discover_commands(self) -> dict:
        commands: dict = {}
        for attr in dir(self):
            if attr.startswith("_"):
                continue
            try:
                fn = getattr(self, attr)
            except AttributeError:
                continue
            meta = getattr(fn, "_skill_command", None)
            if meta:
                commands[meta["name"]] = {**meta, "fn": fn}
        return commands

    def require_env(self, key: str) -> str:
        value = os.environ.get(key)
        if not value:
            raise DCError(
                f"Missing required environment variable: {key}\n"
                f"Run: python3 {Path(self.source_file).name} setup --api-key dk_<api-key>"
            )
        return value

    def set_env(self, key: str, value: str) -> None:
        """Persist an env var to the .env file at the repo root."""
        _write_dotenv_value(self.env_path, key, value)
        os.environ[key] = value

    # ── Output formatting ────────────────────────────────────────────

    @staticmethod
    def _format_output(result, fmt: str, *, command_name: str = "", emitted: str = "") -> str:
        """Render a result for stdout in the requested format.

        Accepts either a raw value or a `Result` — extracts `.data`
        before serializing. When `--json` is requested AND emit text was
        captured, wraps the response in a structured envelope so the agent
        can see both the data and the follow-up instructions.
        """
        data = result.data if isinstance(result, Result) else result

        if fmt == "json":
            if emitted:
                payload = {
                    "ok":      True,
                    "client": "dc",
                    "command": command_name,
                    "result":  data,
                    "emitted": emitted,
                }
                return json.dumps(payload, indent=2, ensure_ascii=False, default=str)
            return json.dumps(data, indent=2, ensure_ascii=False, default=str)

        if fmt == "python":
            return repr(data)

        if isinstance(data, (dict, list)):
            return json.dumps(data, indent=2, ensure_ascii=False, default=str)
        return str(data)

    @staticmethod
    def _list_of(data):
        """The list inside a result: a list, a `{items: […]}` envelope, or the one
        list-valued field of a dict (`hits`, `rooms`, `attendees`, …). None if none."""
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if isinstance(data.get("items"), list):
                return data["items"]
            lists = [v for v in data.values() if isinstance(v, list)]
            if len(lists) == 1:
                return lists[0]
        return None

    @staticmethod
    def _id_of(item):
        """An item's ID: its first `…ID` field (`roomID`, `eventID`, `userID`, …)."""
        if not isinstance(item, dict):
            return item
        for key, value in item.items():
            if (key.endswith("ID") or key in ("id", "objectID")) and value not in (None, ""):
                return value
        for nested in ("profile", "user", "member"):      # e.g. profile-match: {profile: {userID}, …}
            if isinstance(item.get(nested), dict):
                found = Runtime._id_of(item[nested])
                if found not in (None, ""):
                    return found
        return None

    @staticmethod
    def _table(rows) -> str:
        """A plain text table for a list of objects: ID, name, type, date."""
        import shutil
        width = shutil.get_terminal_size((100, 20)).columns
        width = width if width >= 40 else 100          # a pty that reports no size
        pick = lambda item, keys: next((str(item[k]) for k in keys if isinstance(item, dict) and item.get(k) not in (None, "")), "")
        name_keys = ("displayName", "name", "title", "eventName", "roomName", "subject", "body")
        type_keys = ("type", "eventType", "kind", "status", "roomType")
        date_keys = ("startDate", "date", "lastActivityAt", "sentAt", "scheduledAt", "createdAt", "joinedDate")
        # API text can hold terminal escapes; a table cell never passes them through
        safe = lambda text: _TERMINAL_CONTROL.sub("", text)
        table = [(safe(str(Runtime._id_of(r) or "")), safe(pick(r, name_keys)), safe(pick(r, type_keys)),
                  safe(pick(r, date_keys))[:10]) for r in rows]
        if not any(name or kind or date for _, name, kind, date in table):
            return "\n".join(_TERMINAL_CONTROL.sub("", json.dumps(r, ensure_ascii=False, default=str)) for r in rows)
        idw = min(28, max([len(t[0]) for t in table] + [2]))
        tw = min(16, max([len(t[2]) for t in table] + [4]))
        dw = 10 if any(t[3] for t in table) else 0
        nw = max(10, width - idw - tw - dw - 6)
        cut = lambda text, n: text if len(text) <= n else text[: max(1, n - 1)] + "…"
        lines = ["%-*s  %-*s  %-*s  %s" % (idw, "ID", nw, "NAME", tw, "TYPE", "DATE" if dw else "")]
        for rid, name, kind, date in table:
            lines.append("%-*s  %-*s  %-*s  %s" % (idw, cut(rid, idw), nw, cut(" ".join(name.split()), nw), tw, cut(kind, tw), date))
        return "\n".join(line.rstrip() for line in lines)

    # ── Built-ins ────────────────────────────────────────────────────

    def _cli_builtins(self) -> dict:
        """CLI-only built-ins a subclass may add: `{name: (help, fn)}`.

        `fn(rest_args) -> int` runs in place of a skill command. Unlike
        `@skill_command` methods these are never exposed as MCP tools —
        they're for interactive things (e.g. `dc term`) that make no sense
        for an agent.
        """
        return {}

    def _builtin_help(self, command: str | None = None) -> str:
        builtins = self._cli_builtins()
        if command and command in self._commands:
            cmd = self._commands[command]
            return f"{cmd['name']}\n  {cmd['help']}"
        if command and command in builtins:
            return f"{command}\n  {builtins[command][0]}"
        lines = [f"{self.name} — commands:\n"]
        width = max((len(n) for n in self._commands), default=20)
        for name in sorted(self._commands):
            cmd = self._commands[name]
            lines.append(f"  {name:{width}}  {cmd['help']}")
        lines.append("")
        lines.append("Built-ins:")
        lines.append(f"  {'help [command]':{width}}  Show this help (or details for one command)")
        lines.append(f"  {'docs [command]':{width}}  Alias for help")
        for name in sorted(builtins):
            lines.append(f"  {name:{width}}  {builtins[name][0]}")
        lines.append("")
        lines.append("Global flags (before or after command):")
        lines.append(f"  {'--format table|text|json|python':{width}}  Output format (default: table on a terminal, json when piped)")
        lines.append(f"  {'--json':{width}}  Shortcut for --format json")
        lines.append(f"  {'--python':{width}}  Shortcut for --format python")
        lines.append(f"  {'--jq <expr>':{width}}  Filter the JSON result with jq (needs the jq binary)")
        lines.append(f"  {'--ids-only':{width}}  Print only the IDs of a list result, one per line")
        lines.append(f"  {'--count':{width}}  Print only how many items a list result has")
        lines.append(f"  {'--quiet, -q':{width}}  Print nothing; the exit code says how it went")
        lines.append("")
        lines.append("Exit codes: 0 ok · 1 error · 2 usage · 3 auth/permission · 4 not found · 5 rate limited · 6 network")
        lines.append(f"  {'--api-url <url>':{width}}  Override the API base URL")
        lines.append(f"  {'--help, -h':{width}}  Show help")
        return "\n".join(lines)

    # ── Dispatch ─────────────────────────────────────────────────────

    def dispatch(self, argv=None) -> int:
        argv = list(sys.argv[1:] if argv is None else argv)
        fmt = "auto"                  # a table on a terminal, plain JSON when piped
        jq_expr = None
        ids_only = count_only = quiet = False

        cleaned: list = []
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok in ("--help", "-h"):
                rest = argv[i + 1:] if i + 1 < len(argv) else []
                target = rest[0] if rest else None
                print(self._builtin_help(target))
                return 0
            if tok == "--json":
                fmt = "json"; i += 1; continue
            if tok == "--python":
                fmt = "python"; i += 1; continue
            if tok == "--format":
                fmt = argv[i + 1] if i + 1 < len(argv) else "text"
                i += 2; continue
            if tok == "--api-url":
                self.api_url = argv[i + 1] if i + 1 < len(argv) else None
                i += 2; continue
            if tok == "--jq":
                jq_expr = argv[i + 1] if i + 1 < len(argv) else "."
                i += 2; continue
            if tok == "--ids-only":
                ids_only = True; i += 1; continue
            if tok == "--count":
                count_only = True; i += 1; continue
            if tok in ("--quiet", "-q"):
                quiet = True; i += 1; continue
            cleaned.append(tok); i += 1
        argv = cleaned

        if not argv:
            print(self._builtin_help())
            return 0

        cmd_name, rest = argv[0], argv[1:]

        if cmd_name in ("help", "docs"):
            target = rest[0] if rest else None
            print(self._builtin_help(target))
            return 0

        builtin = self._cli_builtins().get(cmd_name)
        if builtin is not None:
            return int(builtin[1](rest) or 0)
        if cmd_name == "setup" and rest and rest[0] in getattr(self, "_AGENTS", ()):
            return int(self.run_setup_agent(rest[0], rest[1:]) or 0)

        cmd = self._commands.get(cmd_name)
        if not cmd:
            print(f"Unknown command: {cmd_name}\n", file=sys.stderr)
            print(self._builtin_help(), file=sys.stderr)
            return 2

        if jq_expr is not None and not (quiet or count_only or ids_only):   # only when jq will run
            import shutil
            if not shutil.which("jq"):          # check before the call: a write must not run first
                print("Usage: --jq needs the `jq` binary on PATH (https://jqlang.org)", file=sys.stderr)
                return EXIT_USAGE
        if quiet:
            _silence_version_banner()
        try:
            result = self._invoke(cmd, rest)
        except TypeError as e:
            # a missing / extra positional argument is a usage error, not a crash
            if "positional argument" not in str(e) and "unexpected keyword" not in str(e):
                raise
            if not quiet:
                print(f"Usage: {cmd_name}: {str(e).split(') ', 1)[-1]}\n", file=sys.stderr)
                print(self._builtin_help(cmd_name), file=sys.stderr)
            return EXIT_USAGE
        except UsageError as e:
            if not quiet:
                print(f"Usage: {e}", file=sys.stderr)
            return EXIT_USAGE
        except DCError as e:
            if not quiet:
                print(f"Error: {e}", file=sys.stderr)
            return exit_code_for(e)

        if quiet:
            return EXIT_OK
        data_only = result.data if isinstance(result, Result) else result
        if count_only or ids_only:
            items = self._list_of(data_only)
            if items is None:
                print(f"Usage: {cmd_name} does not return a list (--count / --ids-only need one)", file=sys.stderr)
                return EXIT_USAGE
            if count_only:
                print(len(items))
            else:
                for item in items:
                    rid = self._id_of(item)
                    if rid not in (None, ""):
                        print(rid)
            return EXIT_OK
        if jq_expr is not None:
            import subprocess
            done = subprocess.run(["jq", jq_expr], input=json.dumps(data_only, ensure_ascii=False, default=str),
                                  text=True, capture_output=True)
            sys.stdout.write(done.stdout)
            if done.returncode:
                sys.stderr.write(done.stderr)
                print("(the %s call itself succeeded; only the --jq filter failed)" % cmd_name, file=sys.stderr)
                return EXIT_USAGE
            return EXIT_OK
        if fmt == "auto":
            # piped: the same plain JSON as always (no envelope), so scripts never break
            fmt = "table" if sys.stdout.isatty() else "text"
        if fmt == "table":
            items = self._list_of(data_only)
            if items is not None and all(isinstance(i, dict) for i in items):
                if items:
                    print(self._table(items))
                emitted = result.emitted if isinstance(result, Result) else ""
                if emitted:
                    print(emitted, file=sys.stderr)
                return EXIT_OK
            fmt = "text"

        # `_invoke` always returns a Result; extract emit text for
        # the chosen format. In JSON mode, emit is folded into the envelope
        # by `_format_output`. In text/python mode, we print emit to stderr
        # AFTER the result so it doesn't pollute pipelines.
        emitted = result.emitted if isinstance(result, Result) else ""
        data = result.data if isinstance(result, Result) else result

        if data is not None:
            print(self._format_output(result, fmt, command_name=cmd_name, emitted=emitted))

        if emitted and fmt != "json":
            print(emitted, file=sys.stderr)

        return 0

    def _invoke(self, cmd: dict, raw_args: list) -> "Result":
        """Run a command with an emit sink installed; return a Result.

        Captures any `self.emit(...)` calls made during execution and
        attaches the joined text to the result as `.emitted`. Callers that
        don't care about emit can use `result.data` (or the result directly,
        thanks to the proxy methods on `Result`).
        """
        fn = cmd["fn"]
        parser = cmd.get("parser")

        emit_chunks: list[str] = []
        token = _EMIT_SINK.set(emit_chunks.append)
        try:
            if parser is not None:
                args, kwargs = parser(raw_args)
                raw = fn(*args, **kwargs)
            else:
                sig = inspect.signature(fn)
                params = [p for p in sig.parameters.values() if p.name != "self"]
                positionals, flags = ArgHelpers.parse_flags(list(raw_args))
                arg_specs = cmd.get("args") or {}
                if flags and not arg_specs:
                    # No declared flag schema → genuinely positional-only.
                    raise UsageError(
                        f"Command '{cmd['name']}' does not accept flags. Got: {sorted(flags)}"
                    )
                # Auto-parser fallback: a command with an `args=` schema but no
                # custom `parser=` still accepts its declared flags. Without
                # this, every such command breaks over MCP, whose bridge
                # serializes each kwarg tool input as `--flag value`.
                kwargs = (
                    ArgHelpers.auto_parse_declared_flags(cmd["name"], params, arg_specs, flags)
                    if flags else {}
                )
                if len(positionals) > len(params):
                    raise UsageError(
                        f"Command '{cmd['name']}' takes at most {len(params)} args; got {len(positionals)}"
                    )
                raw = fn(*positionals, **kwargs)
        finally:
            _EMIT_SINK.reset(token)

        emitted = "".join(emit_chunks).rstrip("\n")

        # Don't double-wrap: if a command already returned a Result,
        # merge its emit text with anything we captured.
        if isinstance(raw, Result):
            combined = "\n".join(filter(None, [raw.emitted, emitted]))
            return Result(raw.data, combined)
        return Result(raw, emitted)


# ════════════════════════════════════════════════════════════════════════
#  DC Member API client
# ════════════════════════════════════════════════════════════════════════


class _DCCore:
    """Private helper class — wraps HTTP calls to the DC Member API."""

    DEFAULT_API_URL = "https://api.dynamitecircle.com"

    # ── CLI arg parsers (registered via parser= on @skill_command) ──

    @staticmethod
    def _truthy(value) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "y", "t"}

    @staticmethod
    def _parse_paginated(raw_args, *, default_limit=50, extra_flags=()):
        pag, rest = ArgHelpers.parse_pagination(list(raw_args), defaults={"limit": default_limit})
        positionals, flags = ArgHelpers.parse_flags(list(rest))
        kwargs: dict = {"limit": pag["limit"], "cursor": pag["cursor"]}
        for flag in extra_flags:
            if flag in flags:
                value = flags[flag]
                if flag == "past":
                    kwargs["past"] = _DCCore._truthy(value)
                elif flag == "type":
                    kwargs["room_type"] = str(value).strip()
                else:
                    kwargs[flag.replace("-", "_")] = str(value).strip()
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_list_args(raw_args):
        return _DCCore._parse_paginated(
            raw_args,
            extra_flags=("past", "status", "type", "sections", "q", "filter"),
        )

    @staticmethod
    def _parse_id_with_limit(raw_args):
        return _DCCore._parse_paginated(raw_args)

    @staticmethod
    def _parse_search(raw_args, *, accepted=()):
        """Generic search parser — positional q + any of the accepted flags.
        Numeric flags (`limit`, `page`) get coerced to int. Hyphen-named
        flags map to snake_case kwargs (`--room-id` → `room_id`)."""
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        for flag in accepted:
            if flag not in flags:
                continue
            value = flags[flag]
            key = flag.replace("-", "_")
            if flag in ("limit", "page"):
                try:
                    kwargs[key] = int(value)
                except (TypeError, ValueError):
                    pass
            else:
                kwargs[key] = str(value).strip()
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_search_omni(raw_args):
        return _DCCore._parse_search(raw_args, accepted=("limit", "user-id"))

    @staticmethod
    def _parse_search_profiles(raw_args):
        return _DCCore._parse_search(raw_args, accepted=("limit", "page"))

    @staticmethod
    def _parse_search_rooms(raw_args):
        return _DCCore._parse_search(raw_args, accepted=("q", "limit", "page", "type", "user-id"))

    @staticmethod
    def _parse_search_messages(raw_args):
        return _DCCore._parse_search(raw_args, accepted=("q", "limit", "page", "room-id", "user-id"))

    @staticmethod
    def _parse_search_events(raw_args):
        return _DCCore._parse_search(raw_args, accepted=(
            "q", "limit", "page", "user-id", "city-id", "country", "since", "until",
        ))

    @staticmethod
    def _parse_search_chapters(raw_args):
        return _DCCore._parse_search(raw_args, accepted=("limit", "page"))

    @staticmethod
    def _parse_trip_create(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "start-date" in flags: kwargs["start_date"] = str(flags["start-date"]).strip()
        if "end-date"   in flags: kwargs["end_date"]   = str(flags["end-date"]).strip()
        if "place-id"   in flags: kwargs["place_id"]   = str(flags["place-id"]).strip()
        if "event-id"   in flags: kwargs["event_id"]   = str(flags["event-id"]).strip()
        if "note"       in flags: kwargs["note"]        = str(flags["note"]).strip()
        if "points"     in flags:
            points_raw = str(flags["points"]).strip()
            if not points_raw or points_raw == "True":
                raise UsageError("--points must be a JSON array, e.g. '[{\"note\":\"Coffee\",\"noteHTML\":\"<p>Coffee</p>\"}]'.")
            try:
                points = json.loads(points_raw)
            except json.JSONDecodeError as e:
                raise UsageError(f"--points must be valid JSON: {e}") from e
            if not isinstance(points, list):
                raise UsageError("--points must be a JSON array. Pass [] to clear points on trip-update.")
            kwargs["points"] = points
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_trip_update(raw_args):
        return _DCCore._parse_trip_create(raw_args)

    @staticmethod
    def _parse_rsvp(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "status" in flags:
            kwargs["status"] = str(flags["status"]).strip()
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_invite(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "email"     in flags: kwargs["email"]     = str(flags["email"]).strip()
        if "full-name" in flags: kwargs["full_name"] = str(flags["full-name"]).strip()
        return tuple(positionals), kwargs

    # ── profile-update field contract ──────────────────────────────
    # Canonical Member API `/profile` field names. MUST mirror the server's
    # ProfileUpdateSchema, which is `.strict()` — any unknown key is rejected
    # with a 400. This dict is the single source of truth for BOTH the parser's
    # accepted-field set and the MCP `args=` schema (see `profile_update`), so
    # the two can never drift. field -> (json type, description).
    _PROFILE_FIELD_SPECS = {
        "headline":                  ("string",  "Short tagline shown on your profile"),
        "nickname":                  ("string",  "Preferred display nickname"),
        "askMeAnythingTopics":       ("string",  "Topics other members can ask you about"),
        "spouseName":                ("string",  "Partner / spouse name"),
        "hobbies":                   ("string",  "Comma-separated hobby list"),
        "currentChallenge":          ("string",  "Your current business challenge or goal"),
        "expertise":                 ("string",  "Areas of expertise"),
        "peopleOfInterest":          ("string",  "What kinds of DCers you want to connect with"),
        "peopleOfInterestIsPrivate": ("boolean", "Hide your people-of-interest answer from non-staff DCers"),
        "relevantLocations":         ("string",  "Cities / regions you frequently visit"),
        "diet":                      ("string",  "Dietary preference (server-validated enum)"),
        "shirtSize":                 ("string",  "T-shirt size (server-validated enum)"),
        "businessName":              ("string",  "Primary business name"),
        "businessDescription":       ("string",  "Primary business description (HTML allowed)"),
        "businessWebsite":           ("string",  "Primary business website URL"),
        "businessIndustry":          ("string",  "Business industry (server-validated enum)"),
        "annualRevenue":             ("string",  "Annual revenue band (server-validated enum)"),
        "annualRevenueIsPrivate":    ("boolean", "Hide annual revenue from non-staff DCers"),
        "teamSize":                  ("string",  "Team-size band (server-validated enum)"),
        "teamSizeIsPrivate":         ("boolean", "Hide team size from non-staff DCers"),
        "otherBusinesses":           ("string",  "Other businesses you run"),
        "previousBusinesses":        ("string",  "Previous businesses"),
        "yearsInBusiness":           ("string",  "Years in business (server-validated enum)"),
        "github":                    ("string",  "GitHub username or github.com link, stored as the username — required for private DC repo access"),
        "linkedin":                  ("string",  "LinkedIn username or linkedin.com/in link, stored as the username"),
        "twitter":                   ("string",  "Twitter/X username or x.com link, stored as the username"),
        "instagram":                 ("string",  "Instagram username or instagram.com link, stored as the username"),
        "facebook":                  ("string",  "Facebook username or facebook.com link, stored as the username"),
        "whatsApp":                  ("string",  "WhatsApp number with country code (+...)"),
        "focusmate":                 ("string",  "Focusmate username or focusmate.com/user link, stored as the username"),
        "bluesky":                   ("string",  "Bluesky handle (name.bsky.social or custom domain) or bsky.app link, stored as the handle"),
        "threads":                   ("string",  "Threads username or threads.com link, stored as the username"),
        "substack":                  ("string",  "Substack publication name or name.substack.com, stored as the name"),
        "tiktok":                    ("string",  "TikTok username or tiktok.com link, stored as the username"),
        "youtube":                   ("string",  "YouTube @handle or youtube.com/@handle link, stored as the handle"),
    }
    _PROFILE_FIELDS = frozenset(_PROFILE_FIELD_SPECS)
    _PROFILE_BOOL_FIELDS = frozenset(k for k, spec in _PROFILE_FIELD_SPECS.items() if spec[0] == "boolean")
    # v2.0 formal field names are canonical and sent as-is. No aliases: an
    # unknown field gets the server's "did you mean 'X'?" discoverability error.
    _PROFILE_ALIASES = {}

    @staticmethod
    def _coerce_bool_flag(name, value):
        """Coerce a CLI flag value to a bool, or raise UsageError."""
        sv = str(value).strip().lower()
        if sv in ("true", "1", "yes"):
            return True
        if sv in ("false", "0", "no"):
            return False
        raise UsageError(f"--{name} expects true|false (got {value!r})")

    @staticmethod
    def _parse_profile_patch(raw_args):
        """Map --<field> <value> flags to the strict server field set.

        Unknown fields are rejected client-side (the server schema is
        `.strict()` and would 400 anyway); the three historically
        mis-documented names are accepted as aliases.
        """
        _positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        fields: dict = {}
        for k, v in flags.items():
            field = _DCCore._PROFILE_ALIASES.get(k, k)
            if field not in _DCCore._PROFILE_FIELDS:
                raise UsageError(
                    f"Unknown profile field --{k}. Valid fields: "
                    + ", ".join(sorted(_DCCore._PROFILE_FIELDS))
                )
            if field in _DCCore._PROFILE_BOOL_FIELDS:
                fields[field] = _DCCore._coerce_bool_flag(k, v)
            else:
                fields[field] = str(v).strip()
        return tuple(), {"fields": fields}

    @staticmethod
    def _parse_notifications_patch(raw_args):
        """Parse `--cat-<category>-<channel>` flags into the nested PATCH shape."""
        _positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        cats: dict = {}
        for k, v in flags.items():
            sv = str(v).strip().lower()
            if sv in ("true", "1", "yes"):
                bv = True
            elif sv in ("false", "0", "no"):
                bv = False
            else:
                raise UsageError(f"--{k} expects true|false (got {v!r})")
            if not k.startswith("cat-"):
                raise UsageError(
                    f"Unknown flag --{k}. Use --cat-<category>-<push|email>."
                )
            rest = k[len("cat-"):]
            if "-" not in rest:
                raise UsageError(f"--cat-{rest} must be of form --cat-<category>-<channel>")
            category, channel = rest.rsplit("-", 1)
            if channel not in ("push", "email"):
                raise UsageError(f"--cat-{category}-{channel} must end with -push or -email")
            cats.setdefault(category, {})[channel] = bv
        return tuple(), {"fields": {"categories": cats} if cats else {}}

    @staticmethod
    def _parse_locator_settings_patch(raw_args):
        """Parse boolean flags --enabled / --events / --tickets / --trips."""
        _positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        allowed = {"enabled", "events", "tickets", "trips"}
        out: dict = {}
        for k, v in flags.items():
            if k not in allowed:
                raise UsageError(
                    f"Unknown flag --{k}. Allowed: --enabled, --events, --tickets, --trips."
                )
            sv = str(v).strip().lower()
            if sv in ("true", "1", "yes"):
                out[k] = True
            elif sv in ("false", "0", "no"):
                out[k] = False
            else:
                raise UsageError(f"--{k} expects true|false (got {v!r})")
        return tuple(), {"fields": out}

    _CALENDAR_TOGGLES = frozenset({
        "includeMyTickets", "includeEventAgenda", "includeVirtualCalls",
        "includeMyTrips", "includeFlagshipEvents", "includeDCBlackEvents",
        "includeHomeChapterEvents", "includeFollowedChapterEvents",
        "includeOtherChapterEvents",
    })

    @staticmethod
    def _parse_calendar_patch(raw_args):
        """Parse boolean --include* toggles into the calendar PATCH body.

        Only the nine known toggles are accepted — the server schema is
        strict, so unknown flags are rejected client-side with a clear
        error instead of a server 400.
        """
        _positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        out: dict = {}
        for k, v in flags.items():
            if k not in _DCCore._CALENDAR_TOGGLES:
                raise UsageError(
                    f"Unknown calendar toggle --{k}. Valid toggles: "
                    + ", ".join(sorted(_DCCore._CALENDAR_TOGGLES))
                )
            out[k] = _DCCore._coerce_bool_flag(k, v)
        return tuple(), {"fields": out}

    @staticmethod
    def _parse_report_issue(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "text"       in flags: kwargs["text"]       = str(flags["text"])
        if "severity"   in flags: kwargs["severity"]   = str(flags["severity"]).strip()
        if "screenshot" in flags: kwargs["screenshot"] = str(flags["screenshot"]).strip()
        if "context"    in flags:
            ctx_raw = str(flags["context"]).strip()
            if ctx_raw:
                try:
                    parsed = json.loads(ctx_raw)
                except json.JSONDecodeError as e:
                    raise UsageError(f"--context must be valid JSON: {e}") from e
                if not isinstance(parsed, dict):
                    raise UsageError("--context must be a JSON object (e.g. '{\"key\":\"value\"}').")
                kwargs["context"] = parsed
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_places_search(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "q"     in flags: kwargs["q"]     = str(flags["q"]).strip()
        if "limit" in flags: kwargs["limit"] = ArgHelpers.parse_int(flags["limit"], name="limit")
        return tuple(positionals), kwargs

    @staticmethod
    def _parse_setup(raw_args):
        positionals, flags = ArgHelpers.parse_flags(list(raw_args))
        kwargs: dict = {}
        if "api-key" in flags:
            kwargs["api_key"] = str(flags["api-key"]).strip()
        elif positionals:
            kwargs["api_key"] = positionals[0]
        return tuple(), kwargs

    # ── Init / HTTP plumbing ────────────────────────────────────────

    def __init__(self, runtime: Runtime):
        self._runtime = runtime

    @property
    def _api_url(self) -> str:
        return self._runtime.api_url or self.DEFAULT_API_URL

    def _api_key(self) -> str:
        key = self._runtime.require_env("DC_API_KEY")
        if not key.startswith("dk_"):
            raise DCError(
                "DC_API_KEY must start with 'dk_'. "
                "Generate one from your DC profile dropdown → DC Member API Key."
            )
        return key

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._api_key()}",
            "Accept":        "application/json",
        }

    def _build_url(self, path: str, params: dict | None = None) -> str:
        url = f"{self._api_url}{path}"
        if params:
            qs = urlencode({k: v for k, v in params.items() if v is not None and v != ""})
            if qs:
                url = f"{url}?{qs}"
        return url

    def _get(self, path, params=None):
        return self._unwrap(HttpClient.get(self._build_url(path, params), headers=self._headers()))

    def _post(self, path, body=None):
        return self._unwrap(HttpClient.post(self._build_url(path), headers=self._headers(), body=body or {}))

    def _patch(self, path, body=None):
        return self._unwrap(HttpClient.patch(self._build_url(path), headers=self._headers(), body=body or {}))

    def _delete(self, path):
        return self._unwrap(HttpClient.delete(self._build_url(path), headers=self._headers()))

    @staticmethod
    def _unwrap(result) -> dict:
        if not isinstance(result, dict):
            raise DCError(f"Unexpected response: {result!r}")
        if result.get("ok") is True:
            return result.get("data") or {}
        error = result.get("error") or "unknown_error"
        message = result.get("message") or ""
        raise DCError(f"{error}: {message}", code=str(error))

    @staticmethod
    def _wrap_list(api_data: dict, items_field: str, *, extra=None) -> dict:
        items = api_data.get(items_field) or []
        cursor = api_data.get("nextCursor")
        envelope = ArgHelpers.envelope(items, cursor=cursor)
        passthrough = {
            k: v for k, v in api_data.items()
            if k not in {items_field, "nextCursor"}
        }
        if passthrough:
            envelope["extra"] = passthrough
        if extra:
            envelope.setdefault("extra", {}).update(extra)
        return envelope

    # ── Setup ───────────────────────────────────────────────────────

    def setup(self, api_key: str = "") -> dict:
        if not api_key:
            raise UsageError("setup requires --api-key dk_<api-key>")
        if not api_key.startswith("dk_"):
            raise DCError("API key must start with 'dk_'.")
        self._runtime.set_env("DC_API_KEY", api_key)

        # Heads up for Windows users — Unix-style chmod 600 is a no-op there,
        # so the file relies on the user's home-dir permissions instead.
        if sys.platform == "win32":
            Runtime.emit(
                "Note: file permissions can't be tightened on Windows the way "
                "they can on Unix. .env.dc inherits NTFS perms from its parent "
                "directory — make sure your repo isn't on a shared drive."
            )

        Runtime.emit("Next: run `self-test` to verify the connection.")
        return {
            "ok":      True,
            "message": f"Saved DC_API_KEY to {self._runtime.env_path}",
            "envFile": str(self._runtime.env_path),
        }

    # ── Self-test ──────────────────────────────────────────────────

    def self_test(self) -> dict:
        """Validate env, network, and /profile end-to-end."""
        checks: list = []

        # 1. Env present
        api_key = os.environ.get("DC_API_KEY")
        if not api_key:
            checks.append({"step": "env", "ok": False, "message": "DC_API_KEY not set — run `setup --api-key dk_...`"})
            return {"ok": False, "checks": checks}
        checks.append({"step": "env", "ok": True, "message": f"DC_API_KEY loaded from {self._runtime.env_path}"})

        # 2. Key shape
        if not api_key.startswith("dk_"):
            checks.append({"step": "keyShape", "ok": False, "message": "DC_API_KEY must start with 'dk_'"})
            return {"ok": False, "checks": checks}
        parts = api_key.split("_", 2)
        expected_user_id = parts[1] if len(parts) >= 3 else None
        checks.append({"step": "keyShape", "ok": True,
                       "message": f"Key prefix valid (expected userID: {expected_user_id or 'unknown'})"})

        # 3. Network + profile
        try:
            profile = self.profile()
        except DCError as e:
            checks.append({"step": "profile", "ok": False, "message": str(e)})
            return {"ok": False, "checks": checks}

        if not isinstance(profile, dict) or not profile.get("userID"):
            checks.append({"step": "profile", "ok": False, "message": "Profile response missing userID"})
            return {"ok": False, "checks": checks}

        actual_user_id = profile.get("userID")
        if expected_user_id and actual_user_id != expected_user_id:
            checks.append({"step": "profile", "ok": False,
                           "message": f"userID mismatch — key prefix says {expected_user_id}, profile says {actual_user_id}"})
            return {"ok": False, "checks": checks}

        display = profile.get("displayName") or profile.get("userName") or ""
        checks.append({"step": "profile", "ok": True,
                       "message": f"connected as userID[{actual_user_id}] {display}"})

        # 4. MCP schema coverage — every @skill_command must declare an
        # explicit `args=` (even if empty) so MCP clients see a typed schema
        # instead of the catch-all `additionalProperties: true` fallback.
        # Commands without `args=` get flagged as missing.
        commands = self._runtime._commands
        missing_schema = [
            name for name, cmd in commands.items()
            if cmd.get("args") is None
        ]
        if missing_schema:
            checks.append({
                "step":    "mcpSchemas",
                "ok":      False,
                "message": f"{len(missing_schema)} command(s) missing args= schema: "
                           f"{', '.join(sorted(missing_schema))}",
            })
            return {"ok": False, "userID": actual_user_id, "displayName": display, "checks": checks}
        checks.append({
            "step":    "mcpSchemas",
            "ok":      True,
            "message": f"All {len(commands)} commands declare args= schemas",
        })

        return {
            "ok":          True,
            "userID":      actual_user_id,
            "displayName": display,
            "checks":      checks,
        }

    # ── Follows (DCers + chapters) ─────────────────────────────────

    def follows_profiles(self):
        """List the DCers you currently follow. Mini-profile cards.
        Drives the /locator/digest favoritePeople section."""
        return self._get("/follows/profiles")

    def follow_profile(self, user_id: str):
        """Follow a DCer. Idempotent. Cannot follow yourself. Target
        must exist + be publicly visible. Cap: 150 follows."""
        if not user_id:
            raise UsageError("follow-profile requires a userID")
        return self._post(f"/follows/profiles/{user_id}")

    def unfollow_profile(self, user_id: str):
        """Unfollow a DCer. Idempotent."""
        if not user_id:
            raise UsageError("unfollow-profile requires a userID")
        return self._delete(f"/follows/profiles/{user_id}")

    def follows_chapters(self):
        """List the chapters you currently follow. Mini-chapter cards.
        Drives the /locator/digest favoriteCities section."""
        return self._get("/follows/chapters")

    def follow_chapter(self, city_id: str):
        """Follow a chapter (city hub). Idempotent. Cap: 50 follows."""
        if not city_id:
            raise UsageError("follow-chapter requires a cityID")
        return self._post(f"/follows/chapters/{city_id}")

    def unfollow_chapter(self, city_id: str):
        """Unfollow a chapter. Idempotent."""
        if not city_id:
            raise UsageError("unfollow-chapter requires a cityID")
        return self._delete(f"/follows/chapters/{city_id}")

    # ── Search ──────────────────────────────────────────────────────

    def _search_get(self, path: str, params: dict) -> dict:
        """Build a /search/... GET with non-empty params only and call _get."""
        clean = {k: v for k, v in params.items() if v is not None and v != ""}

        return self._get(path, clean if clean else None)

    def search(self, q: str, *, limit: int = 5, user_id: str | None = None):
        """Cross-resource search across profiles, rooms, messages
        (incl. private DMs + group DMs you're in), events, chapters
        in one round trip. Returns the top-N matches per resource,
        grouped by resource.

        Use this first when you don't yet know which resource carries
        the answer. Drill into `search_<resource>` for more depth on
        any one bucket.
        """
        if not q:
            raise UsageError("search requires a query")
        return self._search_get("/search", {
            "limit":  limit,
            "q":      q,
            "userID": user_id,
        })

    def search_profiles(self, q: str, *, limit: int = 20, page: int = 1):
        """Full-text search across DCer profiles. For richer structured
        matchmaking ('DCers in Lisbon who run SaaS'), prefer
        `profile_match`."""
        if not q:
            raise UsageError("search-profiles requires a query")
        return self._search_get("/search/profiles", {
            "limit": limit,
            "page":  page,
            "q":     q,
        })

    def search_rooms(self, q: str = "", *, limit: int = 20, page: int = 1,
                     type_: str | None = None, user_id: str | None = None):
        """Search rooms by name / topic. Optional ?type= filter
        (channel / dm / group / discussion / quick-question / event)
        and ?userID= for rooms created by that DCer."""
        if not q and not user_id:
            raise UsageError("search-rooms requires a query or --user-id")
        return self._search_get("/search/rooms", {
            "limit":  limit,
            "page":   page,
            "q":      q,
            "type":   type_,
            "userID": user_id,
        })

    def search_messages(self, q: str = "", *, limit: int = 20, page: int = 1,
                        room_id: str | None = None, user_id: str | None = None):
        """Search message bodies across every room you can access —
        incl. your private DMs and any group DMs you're a member of.

        Scope to one room with `--room-id` (must be a room you're in,
        else 403). Scope to one author with `--user-id`. The two
        compose."""
        if not q and not user_id:
            raise UsageError("search-messages requires a query or --user-id")
        return self._search_get("/search/messages", {
            "limit":  limit,
            "page":   page,
            "q":      q,
            "roomID": room_id,
            "userID": user_id,
        })

    def search_events(self, q: str = "", *, limit: int = 20, page: int = 1,
                      user_id: str | None = None, city_id: str | None = None,
                      country: str | None = None,
                      since: str | None = None, until: str | None = None):
        """Search DC events by name / description / host. Optional
        filters: ?userID= (host), ?cityID= (Google Place ID),
        ?country= (ISO alpha-2 like 'TH'), ?since=/?until=
        (ISO 8601 dates, compose for a window)."""
        if not q and not user_id:
            raise UsageError("search-events requires a query or --user-id")
        return self._search_get("/search/events", {
            "cityID":  city_id,
            "country": country,
            "limit":   limit,
            "page":    page,
            "q":       q,
            "since":   since,
            "until":   until,
            "userID":  user_id,
        })

    def search_chapters(self, q: str, *, limit: int = 20, page: int = 1):
        """Search DC chapters by city or country name."""
        if not q:
            raise UsageError("search-chapters requires a query")
        return self._search_get("/search/chapters", {
            "limit": limit,
            "page":  page,
            "q":     q,
        })

    # ── Workflows / discovery ───────────────────────────────────────

    def workflows(self):
        """Machine-readable list of common API recipes (who-is-in-city,
        plan-together-at-event, etc.). Each entry includes a goal, an
        ordered list of `{method, path}` steps, and notes. Useful as a
        starting point for agents new to the API.

        Returns the raw payload — this endpoint is mounted before the
        normal `{ok, data}` envelope (alongside `/` and `/openapi.json`)
        because it is part of the public unauthenticated discovery
        surface.
        """
        return HttpClient.get(self._build_url("/workflows"), headers=self._headers())

    # ── Profile ─────────────────────────────────────────────────────

    def profile(self):
        return self._get("/profile")

    def update_profile(self, fields: dict):
        if not fields:
            raise UsageError("profile-update requires at least one --<field> <value>")
        return self._patch("/profile", fields)

    def member_profile(self, user_id):
        """Another DCer's public profile by userID."""
        if not user_id:
            raise UsageError("member requires a userID")
        return self._get(f"/profiles/{user_id}")

    def member_events(self, user_id):
        """Events a DCer is attending or has attended."""
        if not user_id:
            raise UsageError("member-events requires a userID")
        return self._get(f"/profiles/{user_id}/events")

    def limits(self):
        """Effective rate limits + current usage for this API key.

        Returns the same numbers exposed via the X-RateLimit-* response
        headers, in JSON form. Useful for clients that want a single
        snapshot rather than parsing headers on every call.
        """
        return self._get("/limits")

    # ── Membership ──────────────────────────────────────────────────

    def membership(self):
        """Your full membership state — role, lifecycle, trial, billing.

        Returns role label/key, joined date, DC BLACK status, trial
        info, and full billing details (status, plan, current period,
        next billing date, amounts, manage-billing URL). Use this when
        you need to know whether the member is active, on trial, or
        when their next charge is.
        """
        return self._get("/membership")

    def membership_invoices(self, limit=20):
        """Your Stripe invoices (newest first) with hosted URL + PDF.

        Returns an empty list for legacy paypal/chargify members or
        members with no Stripe customer record.
        """
        return self._get("/membership/invoices", {"limit": limit})

    # ── Notifications ───────────────────────────────────────────────

    def notifications(self):
        """Read your push/email preferences per notification category."""
        return self._get("/notifications")

    def update_notifications(self, fields: dict):
        """Update notification preferences. Pass a `categories` dict:

            {"categories": {
                "announcement": {"email": False},
                "reaction":     {"push": True}
            }}
        """
        if not fields:
            raise UsageError("notifications-update requires at least one field")
        return self._patch("/notifications", fields)

    # ── Alerts ──────────────────────────────────────────────────────

    def alerts(self):
        """List your alerts, newest first. Max 50 results."""
        return self._get("/alerts")

    def create_alert(self, description: str, notify_daily: bool, notify_weekly: bool):
        """Create an alert. The system searches for matching content and
        delivers digests daily, weekly, or both. The server names it."""
        if not description:
            raise UsageError("alerts-create requires --description")
        if not notify_daily and not notify_weekly:
            raise UsageError("alerts-create requires --notify-daily and/or --notify-weekly")
        return self._post("/alerts", {
            "description":  description,
            "notifyDaily":  notify_daily,
            "notifyWeekly": notify_weekly,
        })

    def update_alert(self, alert_id: str, fields: dict):
        """Update one or more fields on an alert. Only send what changes."""
        if not alert_id:
            raise UsageError("alerts-update requires an alertID")
        if not fields:
            raise UsageError("alerts-update requires at least one field to change")
        return self._patch(f"/alerts/{alert_id}", fields)

    def delete_alert(self, alert_id: str):
        """Deactivate an alert (soft delete — history is preserved).
        Reactivate with alerts-update --active."""
        if not alert_id:
            raise UsageError("alerts-delete requires an alertID")
        return self._delete(f"/alerts/{alert_id}")

    # ── Interests ───────────────────────────────────────────────────

    def interests(self):
        """Read your interests config — which tags you are subscribed to."""
        return self._get("/interests")

    def update_interests(self, updates: dict):
        """Subscribe/unsubscribe interest tags in one call. Pass a map of
        `{slug: {"subscribed": bool}}`, max 20 entries."""
        if not updates:
            raise UsageError("interests-update requires an updates map")
        return self._post("/interests", {"updates": updates})

    # ── Locator (Friday email) ──────────────────────────────────────

    def locator_settings(self):
        """Read your Friday locator email digest toggles."""
        return self._get("/locator/settings")

    def update_locator_settings(self, fields: dict):
        """Update Friday locator email toggles. Any subset of:
        enabled, events, tickets, trips.
        """
        if not fields:
            raise UsageError("locator-settings-update requires at least one field")
        return self._patch("/locator/settings", fields)

    # ── Calendar ────────────────────────────────────────────────────

    def calendar(self):
        """Your iCalendar feed URLs + the 9 feed-content toggles."""
        return self._get("/calendar")

    def update_calendar(self, fields: dict):
        """Update calendar feed toggles. Any subset of:
        includeMyTickets, includeEventAgenda, includeVirtualCalls,
        includeMyTrips, includeFlagshipEvents, includeDCBlackEvents,
        includeHomeChapterEvents, includeFollowedChapterEvents,
        includeOtherChapterEvents.
        """
        if not fields:
            raise UsageError("calendar-update requires at least one field")
        return self._patch("/calendar", fields)

    # ── Report Issue ────────────────────────────────────────────────

    @staticmethod
    def _encode_screenshot(value) -> str:
        """Normalize a screenshot input to a base64 string.

        Accepts:
          - bytes: raw image bytes (e.g. from PIL or a screenshot lib)
          - str: a filesystem path, a `data:image/...;base64,...` URL,
            or an already-encoded base64 string

        Returns the base64-encoded string the API expects. Raises
        UsageError on unsupported extensions or oversize files.
        """
        max_bytes = 4 * 1024 * 1024  # mirror server cap

        # bytes → base64
        if isinstance(value, (bytes, bytearray)):
            if len(value) > max_bytes:
                raise UsageError(
                    f"Screenshot too large ({len(value) / 1024 / 1024:.1f} MB). Max 4 MB."
                )
            return base64.b64encode(bytes(value)).decode("ascii")

        if not isinstance(value, str):
            raise UsageError(
                "screenshot must be a file path, base64 string, or bytes."
            )

        s = value.strip()
        if not s:
            raise UsageError("screenshot is empty.")

        # Already a data URL — pass through; server strips the prefix.
        if s.startswith("data:image/"):
            return s

        # Looks like a file path? Read it.
        candidate = Path(os.path.expanduser(s))
        if candidate.is_file():
            ext = candidate.suffix.lower().lstrip(".")
            if ext not in {"png", "jpg", "jpeg", "webp"}:
                raise UsageError(
                    f"Unsupported screenshot type: .{ext}. Use png, jpg, jpeg, or webp."
                )
            data = candidate.read_bytes()
            if len(data) > max_bytes:
                raise UsageError(
                    f"Screenshot too large ({len(data) / 1024 / 1024:.1f} MB). Max 4 MB."
                )
            return base64.b64encode(data).decode("ascii")

        # Otherwise assume it's already a base64 string.
        return s

    def report_issue(self, text="", severity="bug", screenshot=None, context=None):
        """Submit a bug report, feedback, or question to the DC team.

        Args:
            text: Description of the issue (required, 1-4000 chars).
            severity: One of "bug", "feedback", "question". Defaults to "bug".
            screenshot: Optional. File path, base64 string, data URL, or raw bytes.
                The helper handles encoding automatically. PNG/JPEG/WebP only,
                max 4 MB raw.
            context: Optional dict of debug context — anything useful for
                triage (last error, request payload, endpoint, etc.).

        **Privacy note:** Screenshots and report text go to the DC team
        unredacted. Don't include passwords, payment details, or secrets.
        """
        if not text:
            raise UsageError("report-issue requires --text")
        if severity not in ("bug", "feedback", "question"):
            raise UsageError(
                f"--severity must be one of: bug, feedback, question (got: {severity!r})"
            )
        body: dict = {"text": text, "severity": severity}
        if screenshot is not None:
            body["screenshot"] = self._encode_screenshot(screenshot)
        if context:
            if not isinstance(context, dict):
                raise UsageError("--context must be a JSON object.")
            body["context"] = context
        result = self._post("/report-issue", body)
        Runtime.emit(
            "Issue reported. The DC team has been notified."
        )
        return result

    # ── Announcements ───────────────────────────────────────────────

    def announcements(self, limit=10, cursor=None):
        """Recent announcements from DC's broadcast channels (mixed feed)."""
        return self._get("/announcements", {
            "cursor": cursor or None,
            "limit":  limit,
        })

    def announcements_latest(self):
        """One most-recent announcement per visible channel (quick overview)."""
        return self._get("/announcements/latest")

    # ── Event extras (schedule / agenda / meetups / sponsors) ───────

    def event_schedule(self, event_id):
        """Full schedule (sessions, day-grouped) for an event you have a ticket to.

        Time fields are wall-clock ISO strings paired with `timezone` (IANA) —
        the digits are venue-local, not real UTC. See the API docs for details.
        """
        if not event_id:
            raise UsageError("event-schedule requires an event ID")
        return self._get(f"/events/{event_id}/schedule")

    def event_agenda(self, event_id, user_id=None):
        """Sessions and meetups on the agenda for an event.

        With no user_id (default): returns YOUR agenda.
        With user_id: returns another attendee's agenda — useful when
        AI agents want to plan together (find a coffee window with a
        DCer, suggest sessions to overlap, etc.). YOUR own agenda needs
        your event ticket; another attendee's agenda is open to any DCer
        (the target must hold a ticket, else there's no agenda → 404).
        """
        if not event_id:
            raise UsageError("event-agenda requires an event ID")
        if user_id:
            return self._get(f"/events/{event_id}/agenda/{user_id}")
        return self._get(f"/events/{event_id}/agenda")

    def event_agendas(self, event_id, user_ids):
        """Bulk fetch agendas for up to 20 attendees in one call.

        Cheaper than fanning out N requests when an LLM compares
        schedules across several DCers ("what sessions are Lina,
        Alex, and Jeff all attending?"). Non-attendee userIDs are
        silently dropped — pass a candidate list without pre-checking
        each ticket. Open to any DCer.
        """
        if not event_id:
            raise UsageError("event-agendas requires an event ID")
        ids = user_ids if isinstance(user_ids, list) else [s.strip() for s in str(user_ids).split(",") if s.strip()]
        if not ids:
            raise UsageError("event-agendas requires at least one userID")
        if len(ids) > 20:
            raise UsageError("event-agendas accepts at most 20 userIDs per call")
        return self._get(f"/events/{event_id}/agendas", {"userIDs": ",".join(ids)})

    def event_free_slots(self, event_id, user_ids, min_duration_mins=30, within_day_date=None):
        """Compute shared free time slots across event attendees.

        Returns the windows where the given attendees are NOT in a
        bookmarked session or meetup. Use to find a coffee window
        with one DCer or a junto-style lunch slot for a group. Slots
        are ranked by overlap (most-shared first). Non-attendee IDs
        silently dropped. Wall-clock ISO out, paired with the event's
        IANA timezone.
        """
        if not event_id:
            raise UsageError("event-free-slots requires an event ID")
        ids = user_ids if isinstance(user_ids, list) else [s.strip() for s in str(user_ids).split(",") if s.strip()]
        if not ids:
            raise UsageError("event-free-slots requires at least one userID")
        if len(ids) > 20:
            raise UsageError("event-free-slots accepts at most 20 userIDs per call")
        body = {
            "userIDs":         ids,
            "minDurationMinutes": int(min_duration_mins),
        }
        if within_day_date:
            body["eventDayDate"] = within_day_date
        return self._post(f"/events/{event_id}/free-slots", body)

    def profile_match(self, query=None, limit=50, location_chapter_place_id=None,
                      location_current_place_id=None, event_id=None, is_dcb=None,
                      industry=None, min_team_size=None, min_revenue=None,
                      gender=None, no_rerank=None):
        """Match DCers against a description, or recommend if no query.

        With `query`: free-form description ("DCers in Lisbon who run SaaS").
        Without `query`: server uses your own profile to recommend "DCers
        you should meet". Useful for cold-start "who should I message?"

        Optional filters (compose with AND):
            location_chapter_place_id  — DCers based here (Google Place ID)
            location_current_place_id  — DCers currently here
            event_id                   — DCers attending this event
            is_dcb                     — DC BLACK members only
            industry                   — exact match on PrimaryBusinessIndustry
                                         (e.g. "SaaS & Tech")
            min_team_size              — "at least this size" (e.g. "10-14");
                                         only DCers who set TeamSizePrivacy
                                         to "all DCers" are matched.
            min_revenue                — "at least this revenue" (e.g. "$1M+");
                                         only DCers who set AnnualRevenuePrivacy
                                         to "all DCers" are matched.
            gender                     — exact match. "Man" | "Woman" | "Non-binary".
                                         NOTE: Gender is sparsely populated —
                                         most DCers leave it blank.
            no_rerank                  — skip the keyword reranker and return
                                         results in raw vector-similarity order.

        Resolve place IDs via `places-search` first.

        Each result carries `score` (composite, sortable), `vectorScore` (pure
        semantic similarity 0..1), and `keywordScore` (raw keyword overlap, only
        when reranker ran). Limit cap 50.
        """
        body = {"limit": int(limit)}
        if query:
            body["query"] = query
        if location_chapter_place_id:
            body["locationChapterPlaceID"] = location_chapter_place_id
        if location_current_place_id:
            body["locationCurrentPlaceID"] = location_current_place_id
        if event_id:
            body["eventID"] = event_id
        if is_dcb is True:
            body["isDCB"] = True
        if industry:
            body["businessIndustry"] = industry
        if min_team_size:
            body["minTeamSize"] = min_team_size
        if min_revenue:
            body["minAnnualRevenue"] = min_revenue
        if gender:
            body["gender"] = gender
        if no_rerank is True:
            body["skipReranking"] = True
        return self._post("/profile-match", body)

    def event_meetups(self, event_id):
        """Approved member-organized meetups for an event."""
        if not event_id:
            raise UsageError("event-meetups requires an event ID")
        return self._get(f"/events/{event_id}/meetups")

    def event_sponsors(self, event_id):
        """Sponsors for an event, ordered by tier then display order."""
        if not event_id:
            raise UsageError("event-sponsors requires an event ID")
        return self._get(f"/events/{event_id}/sponsors")

    def session_attendees(self, event_id, session_id):
        """Attendees who have bookmarked a specific session."""
        if not event_id or not session_id:
            raise UsageError("session-attendees requires <eventID> <sessionID>")
        return self._get(f"/events/{event_id}/schedule/{session_id}/attendees")

    def meetup_attendees(self, event_id, meetup_id):
        """Attendees who have RSVPd to a specific meetup."""
        if not event_id or not meetup_id:
            raise UsageError("meetup-attendees requires <eventID> <meetupID>")
        return self._get(f"/events/{event_id}/meetups/{meetup_id}/attendees")

    def session_bookmark(self, event_id, session_id, bookmarked=True):
        """Add or remove a session from your agenda. Requires an event ticket."""
        if not event_id or not session_id:
            raise UsageError("session-bookmark requires <eventID> <sessionID>")
        return self._post(f"/events/{event_id}/schedule/{session_id}/bookmark", {
            "bookmarked": bool(bookmarked),
        })

    def meetup_rsvp(self, event_id, meetup_id, joined=True):
        """Join or leave a meetup. Requires an event ticket."""
        if not event_id or not meetup_id:
            raise UsageError("meetup-rsvp requires <eventID> <meetupID>")
        return self._post(f"/events/{event_id}/meetups/{meetup_id}/rsvp", {
            "joined": bool(joined),
        })

    # ── Trips ───────────────────────────────────────────────────────

    def trips(self, past=False, limit=50, cursor=None):
        data = self._get("/trips", {
            "past":   "true" if past else None,
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "trips")

    def trip(self, trip_id):
        """Get a single trip — points + enriched discovery block (top-10
        picks with mini profile + score, fullPool, whyToMeet AI paragraphs,
        overlapping trips, events in town).
        """
        if not trip_id:
            raise UsageError("trip requires a tripID")
        return self._get(f"/trips/{trip_id}")

    def trip_discovery(self, trip_id, include=None):
        """Discovery-only read for a trip. Optional `include` is a comma-
        separated subset of `people,fullPool,whyToMeet,events,overlappingTrips`
        (default = all). Useful when you just want the matchmaking signal
        without the trip body.
        """
        if not trip_id:
            raise UsageError("trip-discovery requires a tripID")
        params: dict = {}
        if include:
            params["include"] = include
        return self._get(f"/trips/{trip_id}/discovery", params or None)

    def trip_refresh(self, trip_id):
        """Owner-only: enqueue a background sync to regenerate this trip's
        discovery cache (recompute people, events, AI blurbs). Spammy
        triggers coalesce — the response is 202 immediately and the cache
        updates seconds later.
        """
        if not trip_id:
            raise UsageError("trip-refresh requires a tripID")
        return self._post(f"/trips/{trip_id}/refresh", {})

    def overlaps(self, limit=10, cursor=None):
        data = self._get("/trips/overlaps", {"limit": limit, "cursor": cursor or None})
        return self._wrap_list(data, "overlaps")

    def recent_trips(self, limit=50):
        """Recently added community trips that have not ended, newest first."""
        data = self._get("/trips/recent", {"limit": limit})
        return self._wrap_list(data, "trips")

    def create_trip(self, start_date="", end_date="", place_id="", event_id="", points=None, note=""):
        if not start_date or not end_date:
            raise UsageError("trip-create requires --start-date and --end-date")
        if bool(place_id) == bool(event_id):
            raise UsageError("Provide exactly one of --place-id or --event-id (not both, not neither).")
        body: dict = {"startDate": start_date, "endDate": end_date}
        if place_id: body["placeID"] = place_id
        if event_id: body["eventID"] = event_id
        if points:   body["points"]  = points if isinstance(points, list) else [points]
        if note:     body["note"]    = note
        result = self._post("/trips", body)
        Runtime.emit("Trip created. Run `trips` to see your upcoming list, or `overlaps` to find DCers visiting at the same time.")
        return result

    def update_trip(self, trip_id, start_date="", end_date="", place_id="", event_id="", points=None, note=""):
        if not trip_id:
            raise UsageError("trip-update requires a tripID")
        body: dict = {}
        if start_date: body["startDate"] = start_date
        if end_date:   body["endDate"]   = end_date
        if place_id:   body["placeID"]   = place_id
        if event_id:   body["eventID"]   = event_id
        if note:       body["note"]      = note
        if points is not None:
            # `points` replaces the entire array. Pass [] to clear.
            body["points"] = points if isinstance(points, list) else [points]
        if not body:
            raise UsageError("trip-update requires at least one of --start-date, --end-date, --place-id, --event-id, --points, --note")
        return self._patch(f"/trips/{trip_id}", body)

    def delete_trip(self, trip_id):
        if not trip_id:
            raise UsageError("trip-delete requires a tripID")
        return self._delete(f"/trips/{trip_id}")

    # ── Events ──────────────────────────────────────────────────────

    def events(self, past=False, limit=20, cursor=None):
        data = self._get("/events", {
            "past":   "true" if past else None,
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "events")

    def event(self, event_id):
        return self._get(f"/events/{event_id}")

    def event_attendees(self, event_id, limit=100, cursor=None):
        data = self._get(f"/events/{event_id}/attendees", {"limit": limit, "cursor": cursor or None})
        return self._wrap_list(data, "attendees")

    def event_rsvp(self, event_id, status):
        if status not in ("yes", "maybe", "no"):
            raise UsageError("--status must be yes|maybe|no")
        result = self._post(f"/events/{event_id}/rsvp", {"status": status})
        if status == "yes":
            Runtime.emit(f"RSVP'd yes. Run `event {event_id}` for full details, or `event-attendees {event_id}` to see who else is coming.")
        return result

    # ── Virtual events ─────────────────────────────────────────────

    def virtual_events(self, past=False, limit=50, cursor=None):
        data = self._get("/virtual-events", {
            "past":   "true" if past else None,
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "events")

    def virtual_event(self, session_id):
        return self._get(f"/virtual-events/{session_id}")

    def virtual_event_rsvp(self, session_id, status):
        if status not in ("yes", "maybe", "no"):
            raise UsageError("--status must be yes|maybe|no")
        return self._post(f"/virtual-events/{session_id}/rsvp", {"status": status})

    def virtual_event_attendees(self, session_id, limit=100, cursor=None):
        data = self._get(f"/virtual-events/{session_id}/attendees", {"limit": limit, "cursor": cursor or None})
        return self._wrap_list(data, "attendees")

    # ── Tickets ────────────────────────────────────────────────────

    def tickets(self, status="", limit=50, cursor=None):
        data = self._get("/tickets", {
            "status": status or None,
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "tickets")

    # ── Invites ────────────────────────────────────────────────────

    def invites(self, limit=50, cursor=None):
        data = self._get("/invites", {"limit": limit, "cursor": cursor or None})
        return self._wrap_list(data, "invites")

    def permacode(self):
        return self._get("/invites/permacode")

    def create_invite(self, email="", full_name=""):
        if not email:     raise UsageError("invite-create requires --email")
        if not full_name: raise UsageError("invite-create requires --full-name")
        return self._post("/invites", {"email": email, "fullName": full_name})

    # ── Inbox ─────────────────────────────────────────────────────

    def inbox(self, limit=50, cursor=None):
        data = self._get("/inbox/unread", {"limit": limit, "cursor": cursor or None})
        items_field = "rooms" if "rooms" in data else "items"
        return self._wrap_list(data, items_field)

    # ── Rooms ─────────────────────────────────────────────────────

    # The API names two types differently from the app's internal ones; accept both.
    _ROOM_TYPE_ALIASES = {"direct": "dm", "activity": "quick-question"}

    def rooms(self, room_type="", limit=50, cursor=None, filter=None):
        room_type = self._ROOM_TYPE_ALIASES.get(room_type, room_type)
        if filter and filter not in ("pinned", "muted", "archived"):
            raise UsageError("rooms --filter must be pinned, muted or archived")
        path = f"/rooms/inbox/{room_type}" if room_type else "/rooms"
        data = self._get(path, {
            "limit":  limit,
            "cursor": cursor or None,
            "filter": filter or None,
        })
        return self._wrap_list(data, "rooms")

    def browse_rooms(self, room_type, limit=50, cursor=None):
        if not room_type:
            raise UsageError("browse-rooms requires a type (channel|discussion|quick-question)")
        room_type = self._ROOM_TYPE_ALIASES.get(room_type, room_type)
        data = self._get(f"/rooms/browse/{room_type}", {
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "rooms")

    def room(self, room_id):
        if not room_id:
            raise UsageError("room requires a roomID")
        return self._get(f"/rooms/{room_id}")

    def room_messages(self, room_id, limit=50, before=None):
        if not room_id:
            raise UsageError("room-messages requires a roomID")
        data = self._get(f"/rooms/{room_id}/messages", {
            "limit":  limit,
            "before": before or None,
        })
        return self._wrap_list(data, "messages")

    def room_summary(self, room_id, summary_type):
        if not room_id:
            raise UsageError("room-summary requires a roomID")
        if summary_type not in ("daily", "weekly"):
            raise UsageError("room-summary requires --type daily or weekly")
        return self._get(f"/rooms/{room_id}/summary/{summary_type}")

    def room_summaries(self, room_id, summary_type, limit=20, cursor=None):
        if not room_id:
            raise UsageError("room-summaries requires a roomID")
        if summary_type not in ("daily", "weekly"):
            raise UsageError("room-summaries requires --type daily or weekly")
        data = self._get(f"/rooms/{room_id}/summaries/{summary_type}", {
            "limit":  limit,
            "cursor": cursor or None,
        })
        return self._wrap_list(data, "summaries")

    def _room_mutation(self, room_id, action):
        if not room_id:
            raise UsageError(f"room-{action} requires a roomID")
        return self._post(f"/rooms/{room_id}/{action}", {})

    def room_subscribe(self, room_id):
        return self._room_mutation(room_id, "subscribe")

    def room_unsubscribe(self, room_id):
        return self._room_mutation(room_id, "unsubscribe")

    def room_mute(self, room_id):
        return self._room_mutation(room_id, "mute")

    def room_unmute(self, room_id):
        return self._room_mutation(room_id, "unmute")

    def room_archive(self, room_id):
        return self._room_mutation(room_id, "archive")

    def room_unarchive(self, room_id):
        return self._room_mutation(room_id, "unarchive")

    def room_pin(self, room_id):
        return self._room_mutation(room_id, "pin")

    def room_unpin(self, room_id):
        return self._room_mutation(room_id, "unpin")

    def room_read(self, room_id):
        return self._room_mutation(room_id, "read")

    def room_unread(self, room_id):
        return self._room_mutation(room_id, "unread")

    # ── Chapters ──────────────────────────────────────────────────

    def chapters(self, limit=50, cursor=None):
        data = self._get("/chapters", {"limit": limit, "cursor": cursor or None})
        return self._wrap_list(data, "chapters")

    def chapter(self, city_id):
        if not city_id:
            raise UsageError("chapter requires a cityID (Google Place ID)")
        return self._get(f"/chapters/{city_id}")

    # ── Places ────────────────────────────────────────────────────

    def places_search(self, q="", limit=10):
        if not q:
            raise UsageError("places-search requires --q <query>")
        return self._get("/places/search", {"q": q, "limit": limit})

    def place(self, place_id):
        if not place_id:
            raise UsageError("place requires a placeID")
        return self._get(f"/places/{place_id}")

    # ── Locator ───────────────────────────────────────────────────

    def locator(self, sections=""):
        return self._get("/locator/digest", {"sections": sections or None})


class DC(Runtime):
    """Public DC Member API client — command registration and dispatch."""

    # ── Reusable schema fragments for @skill_command(args=...) ─────
    #
    # Defined once and merged into per-command schemas via the `**` spread
    # so MCP clients see consistent flag descriptions across every command
    # that takes pagination, the past-toggle, or a status filter.

    _PAGINATION_ARGS: dict = {
        "limit":  {"type": "integer", "description": "Page size (1-100)"},
        "cursor": {"type": "string",  "description": "Opaque continuation token from a previous response"},
    }
    _PAST_ARG: dict = {
        "past": {"type": "boolean", "description": "Return past records instead of upcoming",
                 "default": False},
    }
    _RSVP_STATUS_ARG: dict = {
        "status": {"type": "string", "enum": ["yes", "maybe", "no"],
                   "description": "Your RSVP response", "required": True},
    }

    def __init__(self, api_url: str | None = None):
        super().__init__("dc", __file__)
        if api_url:
            self.api_url = api_url
        self._core = _DCCore(self)
        self._commands = self._discover_commands()
        # Wire HttpClient response-header observer so we can warn the
        # user once per process when the server's API version has
        # outpaced this client's DC_API_VERSION on major or minor.
        _VersionTracker.attach()

    # ── Setup ───────────────────────────────────────────────────────

    @skill_command(name="setup",
                   help="Save your DC API key to .env.dc: --api-key dk_<api-key>",
                   parser=_DCCore._parse_setup,
                   args={
                       "api-key": {"type": "string", "required": True,
                                   "description": "Your DC Member API key, format dk_<api-key>"},
                   })
    def setup(self, api_key=""):
        return self._core.setup(api_key=api_key)

    @skill_command(name="self-test",
                   help="Validate env, network, and /profile end-to-end",
                   args={})
    def self_test(self):
        return self._core.self_test()

    @skill_command(name="workflows",
                   help="Machine-readable list of common API recipes "
                        "(who-is-in-city, plan-together-at-event, etc.). "
                        "Each entry: goal + ordered {method, path} steps. "
                        "Good starting point for agents.",
                   args={})
    def workflows(self):
        return self._core.workflows()

    # ── Follows (DCers + chapters) ─────────────────────────────────

    @skill_command(name="follows-profiles",
                   help="List DCers you currently follow. Mini-profile cards. "
                        "The same list that drives the /locator/digest "
                        "favoritePeople section. Cap: 150.",
                   args={})
    def follows_profiles(self):
        return self._core.follows_profiles()

    @skill_command(name="follow-profile",
                   help="Follow a DCer (idempotent). Target must exist + be "
                        "publicly visible. You cannot follow yourself. Cap 150 "
                        "— hitting it returns 409 follow_limit_reached.",
                   args={})
    def follow_profile(self, user_id):
        return self._core.follow_profile(user_id)

    @skill_command(name="unfollow-profile",
                   help="Unfollow a DCer (idempotent).",
                   args={})
    def unfollow_profile(self, user_id):
        return self._core.unfollow_profile(user_id)

    @skill_command(name="follows-chapters",
                   help="List chapters (city hubs) you currently follow. "
                        "Mini-chapter cards. Drives the /locator/digest "
                        "favoriteCities section. Cap: 50.",
                   args={})
    def follows_chapters(self):
        return self._core.follows_chapters()

    @skill_command(name="follow-chapter",
                   help="Follow a chapter / city hub (idempotent). Discover "
                        "valid cityIDs via `chapters` or `places-search` (filter "
                        "type=city). Cap 50.",
                   args={})
    def follow_chapter(self, city_id):
        return self._core.follow_chapter(city_id)

    @skill_command(name="unfollow-chapter",
                   help="Unfollow a chapter (idempotent).",
                   args={})
    def unfollow_chapter(self, city_id):
        return self._core.unfollow_chapter(city_id)

    # ── Search ──────────────────────────────────────────────────────

    _SEARCH_PAGE_ARGS: dict = {
        "limit": {"type": "integer", "description": "Max hits per page (1-100, omni: 1-25)"},
        "page":  {"type": "integer", "description": "1-indexed page number (default 1)"},
    }

    @skill_command(name="search",
                   help="Cross-resource search across profiles, rooms, messages "
                        "(incl. your private DMs + group DMs), events, chapters. "
                        "Returns the top-N matches per resource, grouped. Use as "
                        "the first call when unsure which resource has the answer; "
                        "drill into search-<resource> for more depth on one bucket. "
                        "Optional --user-id scopes each resource to that DCer's content.",
                   parser=_DCCore._parse_search_omni,
                   args={
                       "q":       {"type": "string", "required": True,
                                   "description": "Search text"},
                       "limit":   {"type": "integer", "description": "Per-resource hits cap (1-25, default 5)"},
                       "user_id": {"type": "string", "description": "Optional. Scope each resource to this DCer's content"},
                   })
    def search(self, q, *, limit=5, user_id=None):
        return self._core.search(q, limit=limit, user_id=user_id)

    @skill_command(name="search-profiles",
                   help="Full-text search across DCer profiles. For richer "
                        "structured matchmaking ('DCers in Lisbon who run "
                        "SaaS'), prefer `profile-match`.",
                   parser=_DCCore._parse_search_profiles,
                   args={"q": {"type": "string", "required": True,
                               "description": "Search text"},
                         **_SEARCH_PAGE_ARGS})
    def search_profiles(self, q, *, limit=20, page=1):
        return self._core.search_profiles(q, limit=limit, page=page)

    @skill_command(name="search-rooms",
                   help="Search rooms by name / topic. Optional --type (channel/dm/"
                        "group/discussion/quick-question/event) and --user-id "
                        "for rooms created by that DCer.",
                   parser=_DCCore._parse_search_rooms,
                   args={
                       "q":       {"type": "string", "required": False,
                                   "description": "Search text. Required unless user_id is given."},
                       "type":    {"type": "string",
                                   "enum": ["channel", "dm", "group", "discussion",
                                            "quick-question", "event"],
                                   "description": "Room type filter"},
                       "user_id": {"type": "string", "description": "Scope to rooms this DCer created"},
                       **_SEARCH_PAGE_ARGS,
                   })
    def search_rooms(self, q="", *, limit=20, page=1, type=None, user_id=None):  # pylint: disable=redefined-builtin
        return self._core.search_rooms(q, limit=limit, page=page, type_=type, user_id=user_id)

    @skill_command(name="search-messages",
                   help="Search message bodies across every room you can access "
                        "— incl. your private DMs and group DMs you're in. Scope "
                        "to one room with --room-id (must be one you're in, else "
                        "403). Scope to messages by one author with --user-id. "
                        "Compose both for 'just X's messages in room Y'.",
                   parser=_DCCore._parse_search_messages,
                   args={
                       "q":       {"type": "string", "required": False,
                                   "description": "Search text. Required unless user_id is given."},
                       "room_id": {"type": "string",
                                   "description": "Scope to this room (must be one you're a member of)"},
                       "user_id": {"type": "string",
                                   "description": "Scope to messages authored by this DCer"},
                       **_SEARCH_PAGE_ARGS,
                   })
    def search_messages(self, q="", *, limit=20, page=1, room_id=None, user_id=None):
        return self._core.search_messages(q, limit=limit, page=page,
                                          room_id=room_id, user_id=user_id)

    @skill_command(name="search-events",
                   help="Search DC events. Optional filters: --user-id (host), "
                        "--city-id (Google Place ID), --country (ISO alpha-2 e.g. "
                        "'TH'), --since / --until (ISO 8601 dates, compose for "
                        "a window). No default time filter — pass --since to "
                        "narrow to upcoming only.",
                   parser=_DCCore._parse_search_events,
                   args={
                       "q":       {"type": "string", "required": False,
                                   "description": "Search text. Required unless user_id is given."},
                       "user_id": {"type": "string", "description": "Host of the event"},
                       "city_id": {"type": "string", "description": "Google Place ID of the event city"},
                       "country": {"type": "string", "description": "ISO 3166-1 alpha-2 country code"},
                       "since":   {"type": "string", "description": "Events ending on or after this ISO 8601 date"},
                       "until":   {"type": "string", "description": "Events starting on or before this ISO 8601 date"},
                       **_SEARCH_PAGE_ARGS,
                   })
    def search_events(self, q="", *, limit=20, page=1, user_id=None, city_id=None,
                      country=None, since=None, until=None):
        return self._core.search_events(q, limit=limit, page=page, user_id=user_id,
                                        city_id=city_id, country=country,
                                        since=since, until=until)

    @skill_command(name="search-chapters",
                   help="Search DC chapters by city or country name.",
                   parser=_DCCore._parse_search_chapters,
                   args={"q": {"type": "string", "required": True,
                               "description": "Search text"},
                         **_SEARCH_PAGE_ARGS})
    def search_chapters(self, q, *, limit=20, page=1):
        return self._core.search_chapters(q, limit=limit, page=page)

    # ── Profile ─────────────────────────────────────────────────────

    @skill_command(name="profile",
                   help="Get your own DC profile",
                   args={})
    def profile(self):
        return self._core.profile()

    @skill_command(name="profile-update",
                   help="Update your profile. Pass any subset of fields as --<field> <value>, e.g. "
                        "--headline 'CEO at Acme' --businessName Acme --linkedin myhandle. Run `profile` "
                        "to see current values. Enum fields (businessIndustry, annualRevenue, teamSize, diet, "
                        "shirtSize, yearsInBusiness) are validated server-side.",
                   parser=_DCCore._parse_profile_patch,
                   # Built from the single source of truth so the MCP schema
                   # always matches the parser's accepted field set.
                   args={field: {"type": ftype, "description": desc}
                         for field, (ftype, desc) in _DCCore._PROFILE_FIELD_SPECS.items()})
    def profile_update(self, fields: dict):
        return self._core.update_profile(fields or {})

    @skill_command(name="member",
                   help="Another DCer's public profile by userID — the same profile shape as attendee, "
                        "chapter and profile-match results. Find userIDs via `profile-match`, "
                        "`search-profiles` or `event-attendees`. Use `profile` for your own.",
                   args={})
    def member(self, user_id):
        return self._core.member_profile(user_id)

    @skill_command(name="member-events",
                   help="Events a DCer is attending or has attended (their profile's Events tab): "
                        "upcoming, pastEvents, pastMeetups, alsoAttended.",
                   args={})
    def member_events(self, user_id):
        return self._core.member_events(user_id)

    @skill_command(name="limits",
                   help="Show your effective rate limits (per-minute / per-day) and current usage",
                   args={})
    def limits(self):
        return self._core.limits()

    # ── Membership ──────────────────────────────────────────────────

    @skill_command(name="membership",
                   help="Get your full membership state — role, trial, billing, next renewal date",
                   args={})
    def membership(self):
        return self._core.membership()

    @skill_command(name="invoices",
                   help="Your Stripe invoices (newest first) with hosted URL + PDF [--limit N]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS})
    def invoices(self, limit=20, cursor=None, **_unused):  # cursor accepted for symmetry
        return self._core.membership_invoices(limit=limit)

    # ── Notifications ───────────────────────────────────────────────

    @skill_command(name="notifications",
                   help="Read your push/email preferences + locator (Friday email) toggles",
                   args={})
    def notifications(self):
        return self._core.notifications()

    @skill_command(name="notifications-update",
                   help="Update notification preferences. Examples: "
                        "--cat-announcement-email false / --cat-reaction-push true. "
                        "Categories: account, activity, announcement, callChat, channel, chapterChat, chat, "
                        "directMessage, discussion, event, eventChat, followedCategory, mention, myReaction, "
                        "photoTag, reaction, tripChat. "
                        "Channels: push, email (email not supported for reaction/myReaction). "
                        "For the Friday email digest, use `locator-settings-update` instead.",
                   parser=_DCCore._parse_notifications_patch,
                   args={
                       "_accept_extras": {"additional": True},
                       "cat-announcement-email": {"type": "boolean", "description": "Email for announcements"},
                       "cat-announcement-push":  {"type": "boolean", "description": "Push for announcements"},
                       "cat-mention-email":      {"type": "boolean", "description": "Email for @mentions"},
                       "cat-mention-push":       {"type": "boolean", "description": "Push for @mentions"},
                   })
    def notifications_update(self, fields: dict):
        return self._core.update_notifications(fields or {})

    # ── Alerts ──────────────────────────────────────────────────────

    @skill_command(name="alerts",
                   help="List your alerts — saved searches that deliver a "
                        "digest of matching new content on a daily or weekly "
                        "cadence. Newest first, max 50.",
                   args={})
    def alerts(self):
        return self._core.alerts()

    @skill_command(name="alerts-create",
                   help="Create an alert. Describe what it should look for in "
                        "plain language; digests arrive daily, weekly, or both "
                        "(enable at least one). The server names the alert.",
                   args={
                       "description":   {"type": "string", "required": True,
                                         "description": "What the alert should look for (max 500 chars)"},
                       "notify-daily":  {"type": "boolean", "default": False,
                                         "description": "Send a daily digest"},
                       "notify-weekly": {"type": "boolean", "default": False,
                                         "description": "Send a weekly digest"},
                   })
    def alerts_create(self, description, notify_daily=False, notify_weekly=False):
        return self._core.create_alert(description, notify_daily, notify_weekly)

    @skill_command(name="alerts-update",
                   help="Update an alert. Send only the fields that change. "
                        "Use --active true to reactivate a deactivated alert.",
                   args={
                       "alert-id":      {"type": "string", "required": True,
                                         "description": "The alertID to update"},
                       "name":          {"type": "string", "description": "New alert name"},
                       "description":   {"type": "string", "description": "New alert description"},
                       "notify-daily":  {"type": "boolean", "description": "Whether daily digests are enabled"},
                       "notify-weekly": {"type": "boolean", "description": "Whether weekly digests are enabled"},
                       "active":        {"type": "boolean", "description": "Whether the alert is active"},
                   })
    def alerts_update(self, alert_id, name=None, description=None, notify_daily=None,
                      notify_weekly=None, active=None):
        fields = {
            "active":       active,
            "description":  description,
            "name":         name,
            "notifyDaily":  notify_daily,
            "notifyWeekly": notify_weekly,
        }
        return self._core.update_alert(alert_id, {k: v for k, v in fields.items() if v is not None})

    @skill_command(name="alerts-delete",
                   help="Deactivate an alert. Soft delete — past digest history "
                        "is preserved and `alerts-update --active true` brings it back.",
                   args={
                       "alert-id": {"type": "string", "required": True,
                                    "description": "The alertID to deactivate"},
                   })
    def alerts_delete(self, alert_id):
        return self._core.delete_alert(alert_id)

    # ── Interests ───────────────────────────────────────────────────

    @skill_command(name="interests",
                   help="Read your interests config — which interest tags you "
                        "are subscribed to, and when each was last changed.",
                   args={})
    def interests(self):
        return self._core.interests()

    @skill_command(name="interests-update",
                   help="Subscribe or unsubscribe interest tags. Pass repeated "
                        "--subscribe/--unsubscribe slugs; max 20 per call.",
                   args={
                       "subscribe":   {"type": "string",
                                       "description": "Comma-separated interest slugs to subscribe to",
                                       "examples": ["ai,saas"]},
                       "unsubscribe": {"type": "string",
                                       "description": "Comma-separated interest slugs to unsubscribe from",
                                       "examples": ["crypto"]},
                   })
    def interests_update(self, subscribe=None, unsubscribe=None):
        def _slugs(value):
            return [s.strip() for s in (value or "").split(",") if s.strip()]

        updates = {}
        for slug in _slugs(subscribe):
            updates[slug] = {"subscribed": True}
        # Unsubscribe wins on a slug passed to both — the safer direction.
        for slug in _slugs(unsubscribe):
            updates[slug] = {"subscribed": False}
        return self._core.update_interests(updates)

    # ── Locator (Friday email) ──────────────────────────────────────

    @skill_command(name="locator-settings",
                   help="Read your Friday locator email digest toggles",
                   args={})
    def locator_settings(self):
        return self._core.locator_settings()

    @skill_command(name="locator-settings-update",
                   help="Update Friday locator email toggles. Any subset of: "
                        "--enabled --events --tickets --trips (true|false).",
                   parser=_DCCore._parse_locator_settings_patch,
                   args={
                       "enabled": {"type": "boolean", "description": "Master toggle for the Friday digest"},
                       "events":  {"type": "boolean", "description": "Include new events"},
                       "tickets": {"type": "boolean", "description": "Include DCer tickets"},
                       "trips":   {"type": "boolean", "description": "Include trip alerts"},
                   })
    def locator_settings_update(self, fields: dict):
        return self._core.update_locator_settings(fields or {})

    # ── Calendar ────────────────────────────────────────────────────

    @skill_command(name="calendar",
                   help="Your iCalendar feed URLs + content toggles. Subscribe in any calendar app.",
                   args={})
    def calendar(self):
        return self._core.calendar()

    @skill_command(name="calendar-update",
                   help="Update calendar feed toggles. Pass any of: "
                        "--includeMyTickets, --includeEventAgenda, --includeVirtualCalls, "
                        "--includeMyTrips, --includeFlagshipEvents, --includeDCBlackEvents, "
                        "--includeHomeChapterEvents, --includeFollowedChapterEvents, "
                        "--includeOtherChapterEvents (true|false).",
                   parser=_DCCore._parse_calendar_patch,
                   args={
                       "includeMyTickets":             {"type": "boolean"},
                       "includeEventAgenda":           {"type": "boolean"},
                       "includeVirtualCalls":          {"type": "boolean"},
                       "includeMyTrips":               {"type": "boolean"},
                       "includeFlagshipEvents":        {"type": "boolean"},
                       "includeDCBlackEvents":         {"type": "boolean"},
                       "includeHomeChapterEvents":     {"type": "boolean"},
                       "includeFollowedChapterEvents": {"type": "boolean"},
                       "includeOtherChapterEvents":    {"type": "boolean"},
                   })
    def calendar_update(self, fields: dict):
        return self._core.update_calendar(fields or {})

    # ── Report Issue ────────────────────────────────────────────────

    @skill_command(name="report-issue",
                   help="Report a bug, feedback, or question to the DC team. "
                        "--text REQUIRED. --severity bug|feedback|question (default bug). "
                        "--screenshot FILE_PATH (PNG/JPEG/WebP, max 4 MB, optional). "
                        "--context JSON_STRING (optional structured debug info).",
                   parser=_DCCore._parse_report_issue,
                   args={
                       "text":       {"type": "string", "required": True,
                                      "description": "Description of the issue (1-4000 chars)"},
                       "severity":   {"type": "string", "enum": ["bug", "feedback", "question"],
                                      "default": "bug",
                                      "description": "Issue severity"},
                       "screenshot": {"type": "string",
                                      "description": "Path to a PNG/JPEG/WebP file (max 4 MB), a base64 string, or a data: URL"},
                       "context":    {"type": "string",
                                      "description": "Optional JSON object as a string — debug context for triage"},
                   })
    def report_issue(self, text="", severity="bug", screenshot=None, context=None):
        return self._core.report_issue(text=text, severity=severity, screenshot=screenshot, context=context)

    # ── Announcements ───────────────────────────────────────────────

    @skill_command(name="announcements",
                   help="Recent announcements from DC's broadcast channels [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS})
    def announcements(self, limit=10, cursor=None, **_unused):
        return self._core.announcements(limit=limit, cursor=cursor)

    @skill_command(name="announcements-latest",
                   help="One most-recent announcement per channel — quick 'what's new across DC?' overview",
                   args={})
    def announcements_latest(self):
        return self._core.announcements_latest()

    # ── Trips ───────────────────────────────────────────────────────

    @skill_command(name="trips", help="List your trips [--past] [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS, **_PAST_ARG})
    def trips(self, past=False, limit=50, cursor=None):
        return self._core.trips(past=past, limit=limit, cursor=cursor)

    @skill_command(name="trip",
                   help="CANONICAL 'who should I meet on this trip?' endpoint. Full trip + ranked top-10 "
                        "DCers to meet (mini profile + score), AI-written whyToMeet paragraphs, fullPool of "
                        "every local + visitor in town, overlapping trips, events, roomID. Prefer over "
                        "`overlaps` for match-making — `overlaps` is date-window-only and far narrower.",
                   args={})
    def trip(self, trip_id):
        return self._core.trip(trip_id)

    @skill_command(name="trip-discovery",
                   help="Same 'who should I meet?' answer as `trip` but without the trip body — top-10 "
                        "picks with AI whyToMeet paragraphs, fullPool of locals+visitors, events, "
                        "overlapping trips. Prefer this (or `trip`) over `overlaps` for match-making.",
                   args={
                       "include": {"type": "string",
                                   "description": "Optional. Comma-separated subset of `people,fullPool,whyToMeet,events,overlappingTrips`. Default = all five."},
                   })
    def trip_discovery(self, trip_id, include=None):
        return self._core.trip_discovery(trip_id, include=include)

    @skill_command(name="trip-refresh",
                   help="Owner-only: re-trigger the discovery cache rebuild for a trip "
                        "(recomputes top picks, AI paragraphs, events, overlapping trips).",
                   args={})
    def trip_refresh(self, trip_id):
        return self._core.trip_refresh(trip_id)

    @skill_command(name="overlaps",
                   help="Narrow: DCers with date-overlapping trips in the same city. For 'who should I "
                        "MEET on my trip?' use `trip` or `trip-discovery` — they include locals + AI-ranked "
                        "top-10 + whyToMeet summaries. [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args=_PAGINATION_ARGS)
    def overlaps(self, limit=10, cursor=None):
        return self._core.overlaps(limit=limit, cursor=cursor)

    @skill_command(name="trips-recent",
                   help="Recently added trips across the community (the app's Locator › New Trips), "
                        "not yet ended, newest first, each with its traveller [--limit N]",
                   parser=_DCCore._parse_list_args,
                   args={"limit": {"type": "integer", "default": 50,
                                   "description": "Max trips to return"}})
    def trips_recent(self, limit=50, cursor=None, **_unused):  # cursor accepted for symmetry
        return self._core.recent_trips(limit=limit)

    @skill_command(name="trip-create",
                   help="Create a trip (--start-date YYYY-MM-DD --end-date YYYY-MM-DD --place-id PID | --event-id EID). "
                        "Optional --note for a top-level trip caption, and --points to attach up to 20 venue/idea notes.",
                   parser=_DCCore._parse_trip_create,
                   args={
                       "start-date": {"type": "string", "format": "date", "required": True,
                                      "description": "Trip start date (YYYY-MM-DD)"},
                       "end-date":   {"type": "string", "format": "date", "required": True,
                                      "description": "Trip end date (YYYY-MM-DD)"},
                       "place-id":   {"type": "string",
                                      "description": "Google Place ID — provide either this OR event-id (not both)"},
                       "event-id":   {"type": "string",
                                      "description": "DC event ID — copies location from event. Provide either this OR place-id"},
                       "note":       {"type": "string",
                                      "description": "Optional top-level trip caption (max 2000 chars), e.g. 'DCBKK week'. Separate from per-point notes inside `points[].note`."},
                       "points":     {"type": "array",
                                      "description": "Optional. Up to 20 trip points: list of `{note?: str (max 280 chars), noteHTML?: sanitized HTML, placeID?: str}`. The optional placeID is resolved against Google Places."},
                   })
    def trip_create(self, start_date="", end_date="", place_id="", event_id="", points=None, note=""):
        return self._core.create_trip(start_date=start_date, end_date=end_date, place_id=place_id, event_id=event_id, points=points, note=note)

    @skill_command(name="trip-update",
                   help="Update a trip by ID — any subset of --start-date, --end-date, --place-id, --event-id, --note, --points. "
                        "Passing --points replaces the entire array (pass [] to clear).",
                   parser=_DCCore._parse_trip_update,
                   args={
                       "start-date": {"type": "string", "format": "date",
                                      "description": "New start date (YYYY-MM-DD)"},
                       "end-date":   {"type": "string", "format": "date",
                                      "description": "New end date (YYYY-MM-DD)"},
                       "place-id":   {"type": "string", "description": "New Google Place ID"},
                       "event-id":   {"type": "string", "description": "New DC event ID"},
                       "note":       {"type": "string",
                                      "description": "New top-level trip caption (max 2000 chars). Separate from per-point notes inside `points[].note`."},
                       "points":     {"type": "array",
                                      "description": "Optional. Replace the entire points array. Up to 20 items, same shape as `trip-create` (`note`, `noteHTML`, optional `placeID`). Pass `[]` to clear."},
                   })
    def trip_update(self, trip_id, start_date="", end_date="", place_id="", event_id="", points=None, note=""):
        return self._core.update_trip(trip_id, start_date=start_date, end_date=end_date,
                                      place_id=place_id, event_id=event_id, points=points, note=note)

    @skill_command(name="trip-delete", help="Delete a trip by ID", args={})
    def trip_delete(self, trip_id):
        return self._core.delete_trip(trip_id)

    # ── Events ──────────────────────────────────────────────────────

    @skill_command(name="events", help="List in-person events [--past] [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS, **_PAST_ARG})
    def events(self, past=False, limit=20, cursor=None):
        return self._core.events(past=past, limit=limit, cursor=cursor)

    @skill_command(name="event", help="Get a single event by ID", args={})
    def event(self, event_id):
        return self._core.event(event_id)

    @skill_command(name="event-attendees",
                   help="List attendees for an event [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_id_with_limit,
                   args=_PAGINATION_ARGS)
    def event_attendees(self, event_id, limit=100, cursor=None):
        return self._core.event_attendees(event_id, limit=limit, cursor=cursor)

    @skill_command(name="event-rsvp",
                   help="RSVP to an event: <eventID> --status yes|maybe|no",
                   parser=_DCCore._parse_rsvp,
                   args=_RSVP_STATUS_ARG)
    def event_rsvp(self, event_id, status=""):
        return self._core.event_rsvp(event_id, status)

    @skill_command(name="event-schedule",
                   help="Full event schedule (sessions, day-grouped). Public — visible to any DCer who can see the event; no ticket needed.",
                   args={})
    def event_schedule(self, event_id):
        return self._core.event_schedule(event_id)

    @skill_command(name="event-agenda",
                   help="Sessions + meetups on the agenda for an event. "
                        "By default returns YOUR agenda. Pass --user-id to view "
                        "another attendee's agenda — useful for planning together "
                        "(find coffee windows, suggest sessions to overlap). "
                        "Your OWN agenda requires your event ticket; viewing another "
                        "attendee's agenda (--user-id) is open to any DCer — only the "
                        "target must hold a ticket (else there's no agenda).",
                   args={
                       "user-id": {"type": "string", "description": "Optional. View another attendee's agenda by their userID."},
                   })
    def event_agenda(self, event_id, user_id=None):
        return self._core.event_agenda(event_id, user_id=user_id)

    @skill_command(name="event-agendas",
                   help="Bulk fetch up to 20 attendee agendas in one call. Use when comparing "
                        "schedules across several DCers (\"what sessions are Lina, Alex, and Jeff "
                        "all attending?\"). Non-attendee userIDs are silently dropped — pass a "
                        "candidate list without pre-checking each ticket. Open to any DCer.",
                   args={
                       "user-ids": {"type": "string", "required": True, "description": "Comma-separated attendee userIDs (max 20). Non-attendees silently dropped.", "examples": ["940,1673,2572"]},
                   })
    def event_agendas(self, event_id, user_ids):
        return self._core.event_agendas(event_id, user_ids)

    @skill_command(name="event-free-slots",
                   help="Find shared free time slots across event attendees — windows where they're "
                        "NOT in a bookmarked session or meetup. Ranked by overlap (most-shared "
                        "first). Use to find a coffee window with one DCer or a junto-style lunch "
                        "slot for a group. You must hold a ticket; non-attendee IDs are silently dropped.",
                   args={
                       "user-ids":          {"type": "string", "required": True, "description": "Comma-separated attendee userIDs to compare (1-20). Non-attendees silently dropped.", "examples": ["940,1673,2572"]},
                       "min-duration-mins": {"type": "number", "default": 30, "description": "Minimum slot length in minutes (15-480, default 30)."},
                       "within-day-date":   {"type": "string", "description": "Optional. Scope to a single event day (YYYY-MM-DD venue-local). Omit for the full event range.", "examples": ["2026-05-06"]},
                   })
    def event_free_slots(self, event_id, user_ids, min_duration_mins=30, within_day_date=None):
        return self._core.event_free_slots(event_id, user_ids,
                                           min_duration_mins=min_duration_mins,
                                           within_day_date=within_day_date)

    @skill_command(name="event-meetups",
                   help="Approved member-organized meetups for an event. Listing is public; RSVPing to a meetup needs an event ticket.",
                   args={})
    def event_meetups(self, event_id):
        return self._core.event_meetups(event_id)

    @skill_command(name="event-sponsors",
                   help="Event sponsors, ordered by tier. Public — visible to any DCer.",
                   args={})
    def event_sponsors(self, event_id):
        return self._core.event_sponsors(event_id)

    @skill_command(name="session-attendees",
                   help="Attendees who bookmarked a session: <eventID> <sessionID>",
                   args={})
    def session_attendees(self, event_id, session_id):
        return self._core.session_attendees(event_id, session_id)

    @skill_command(name="meetup-attendees",
                   help="Attendees who RSVPd to a meetup: <eventID> <meetupID>",
                   args={})
    def meetup_attendees(self, event_id, meetup_id):
        return self._core.meetup_attendees(event_id, meetup_id)

    @skill_command(name="session-bookmark",
                   help="Bookmark/unbookmark a session: <eventID> <sessionID> [--bookmarked true|false]",
                   args={"bookmarked": {"type": "boolean", "description": "true to add to agenda, false to remove (default true)"}})
    def session_bookmark(self, event_id, session_id, bookmarked="true"):
        # Accept "true"/"false" strings from CLI, real booleans from Python.
        is_on = str(bookmarked).strip().lower() not in {"false", "0", "no", "n"}
        return self._core.session_bookmark(event_id, session_id, bookmarked=is_on)

    @skill_command(name="meetup-rsvp",
                   help="Join/leave a meetup: <eventID> <meetupID> [--joined true|false]",
                   args={"joined": {"type": "boolean", "description": "true to join, false to leave (default true)"}})
    def meetup_rsvp(self, event_id, meetup_id, joined="true"):
        is_on = str(joined).strip().lower() not in {"false", "0", "no", "n"}
        return self._core.meetup_rsvp(event_id, meetup_id, joined=is_on)

    # ── Virtual events ─────────────────────────────────────────────

    @skill_command(name="virtual-events",
                   help="List online sessions/calls [--past] [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS, **_PAST_ARG})
    def virtual_events(self, past=False, limit=50, cursor=None):
        return self._core.virtual_events(past=past, limit=limit, cursor=cursor)

    @skill_command(name="virtual-event", help="Get a single virtual event by sessionID", args={})
    def virtual_event(self, session_id):
        return self._core.virtual_event(session_id)

    @skill_command(name="virtual-event-rsvp",
                   help="RSVP to a virtual event: <sessionID> --status yes|maybe|no",
                   parser=_DCCore._parse_rsvp,
                   args=_RSVP_STATUS_ARG)
    def virtual_event_rsvp(self, session_id, status=""):
        return self._core.virtual_event_rsvp(session_id, status)

    @skill_command(name="virtual-event-attendees",
                   help="List attendees (RSVP yes/maybe) of a Live Call: <sessionID> [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_id_with_limit,
                   args=_PAGINATION_ARGS)
    def virtual_event_attendees(self, session_id, limit=100, cursor=None):
        return self._core.virtual_event_attendees(session_id, limit=limit, cursor=cursor)

    # ── Tickets ────────────────────────────────────────────────────

    @skill_command(name="tickets",
                   help="List your tickets [--status valid|maybe|refunded|canceled] [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS,
                         "status": {"type": "string",
                                    "enum": ["valid", "maybe", "refunded", "canceled"],
                                    "description": "Filter tickets by status"}})
    def tickets(self, status="", limit=50, cursor=None):
        return self._core.tickets(status=status, limit=limit, cursor=cursor)

    # ── Invites ────────────────────────────────────────────────────

    @skill_command(name="invites", help="List your sent invites [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args=_PAGINATION_ARGS)
    def invites(self, limit=50, cursor=None):
        return self._core.invites(limit=limit, cursor=cursor)

    @skill_command(name="permacode", help="Get your permanent invite code", args={})
    def permacode(self):
        return self._core.permacode()

    @skill_command(name="invite-create",
                   help="Send a new DC invite: --email EMAIL --full-name 'NAME'",
                   parser=_DCCore._parse_invite,
                   args={
                       "email":     {"type": "string", "format": "email", "required": True,
                                     "description": "Recipient's email address"},
                       "full-name": {"type": "string", "required": True,
                                     "description": "Recipient's full name"},
                   })
    def invite_create(self, email="", full_name=""):
        return self._core.create_invite(email=email, full_name=full_name)

    # ── Inbox ──────────────────────────────────────────────────────

    @skill_command(name="inbox",
                   help="Summary of unread inbox messages [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args=_PAGINATION_ARGS)
    def inbox(self, limit=50, cursor=None):
        return self._core.inbox(limit=limit, cursor=cursor)

    # ── Rooms ──────────────────────────────────────────────────────

    @skill_command(name="rooms",
                   help="List rooms you are subscribed to [--type channel|dm|group|discussion|quick-question|event] [--filter pinned|muted|archived] [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args={**_PAGINATION_ARGS,
                         "type": {"type": "string",
                                  "enum": ["channel", "dm", "group", "discussion", "quick-question", "event"],
                                  "description": "Filter rooms by type (includes DMs and group DMs)"},
                         "filter": {"type": "string", "enum": ["pinned", "muted", "archived"],
                                    "description": "Only your pinned, muted or archived rooms (the app's Inbox filter chips)"}})
    def rooms(self, room_type="", limit=50, cursor=None, filter=None):
        return self._core.rooms(room_type=room_type, limit=limit, cursor=cursor, filter=filter)

    @skill_command(name="browse-rooms",
                   help="Browse public rooms by type (channel|discussion|quick-question) [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_id_with_limit,
                   args=_PAGINATION_ARGS)
    def browse_rooms(self, room_type, limit=50, cursor=None):
        return self._core.browse_rooms(room_type, limit=limit, cursor=cursor)

    @skill_command(name="room", help="Get one room's metadata by roomID", args={})
    def room(self, room_id):
        return self._core.room(room_id)

    @skill_command(name="room-messages",
                   help="List messages in a room (read only, newest first, cursor-paginated) [--limit N] [--before TOKEN]",
                   args={"room_id": {"type": "string", "required": True,
                                     "description": "Room ID. Discover via `rooms`, `inbox`, `trip` (roomID field), or event rooms."},
                         "limit":   {"type": "integer", "default": 50,
                                     "description": "Max messages (1-100)"},
                         "before":  {"type": "string",
                                     "description": "Cursor from a previous response's nextCursor to fetch the next older page."}})
    def room_messages(self, room_id, limit=50, before=None):
        return self._core.room_messages(room_id, limit=limit, before=before)

    @skill_command(name="room-summary",
                   help="Get the latest AI summary of a specific type for a room. Daily and weekly cover different windows — you always ask for one.",
                   args={
                       "type": {"type": "string", "required": True,
                                "enum": ["daily", "weekly"],
                                "description": "Which summary type to fetch."},
                   })
    def room_summary(self, room_id, type):
        return self._core.room_summary(room_id, type)

    @skill_command(name="room-summaries",
                   help="Paginate past AI summaries of a specific type (daily or weekly) for a room.",
                   args={
                       "type": {"type": "string", "required": True,
                                "enum": ["daily", "weekly"],
                                "description": "Which summary type to paginate."},
                       "limit": {"type": "integer", "default": 20,
                                 "description": "Max summaries (1-50)."},
                       "cursor": {"type": "string",
                                  "description": "Cursor from a previous response's nextCursor."},
                   })
    def room_summaries(self, room_id, type, limit=20, cursor=None):
        return self._core.room_summaries(room_id, type, limit=limit, cursor=cursor)

    @skill_command(name="room-subscribe",
                   help="Subscribe to a public channel/discussion/quick-question/event room.",
                   args={})
    def room_subscribe(self, room_id):
        return self._core.room_subscribe(room_id)

    @skill_command(name="room-unsubscribe",
                   help="Unsubscribe from a channel/discussion/quick-question/event room.",
                   args={})
    def room_unsubscribe(self, room_id):
        return self._core.room_unsubscribe(room_id)

    @skill_command(name="room-mute",
                   help="Mute notifications for a room (room stays in inbox).",
                   args={})
    def room_mute(self, room_id):
        return self._core.room_mute(room_id)

    @skill_command(name="room-unmute", help="Resume notifications for a muted room.", args={})
    def room_unmute(self, room_id):
        return self._core.room_unmute(room_id)

    @skill_command(name="room-archive",
                   help="Archive a room — hides from inbox sidebar without unsubscribing.",
                   args={})
    def room_archive(self, room_id):
        return self._core.room_archive(room_id)

    @skill_command(name="room-unarchive",
                   help="Restore a previously-archived room to the inbox sidebar.",
                   args={})
    def room_unarchive(self, room_id):
        return self._core.room_unarchive(room_id)

    @skill_command(name="room-pin",
                   help="Pin a room to the top of the inbox. Auto-subscribes if needed.",
                   args={})
    def room_pin(self, room_id):
        return self._core.room_pin(room_id)

    @skill_command(name="room-unpin",
                   help="Unpin a room. Returns to normal inbox sort order.",
                   args={})
    def room_unpin(self, room_id):
        return self._core.room_unpin(room_id)

    @skill_command(name="room-read",
                   help="Mark a room as read — clears the unread badge and drops it from `inbox`, "
                        "like opening it in the app. You must be a member/subscriber.",
                   args={})
    def room_read(self, room_id):
        return self._core.room_read(room_id)

    @skill_command(name="room-unread",
                   help="Mark a room as unread — the app's 'Mark as unread'. `room-read` reverses it.",
                   args={})
    def room_unread(self, room_id):
        return self._core.room_unread(room_id)

    # ── Chapters ───────────────────────────────────────────────────

    @skill_command(name="chapters", help="List DC city-based chapters [--limit N] [--cursor TOKEN]",
                   parser=_DCCore._parse_list_args,
                   args=_PAGINATION_ARGS)
    def chapters(self, limit=50, cursor=None):
        return self._core.chapters(limit=limit, cursor=cursor)

    @skill_command(name="chapter", help="Get one chapter by cityID (Google Place ID)", args={})
    def chapter(self, city_id):
        return self._core.chapter(city_id)

    # ── Places ─────────────────────────────────────────────────────

    @skill_command(name="places-search", help="Search Google Places: --q 'tokyo' [--limit N]",
                   parser=_DCCore._parse_places_search,
                   args={
                       "q":     {"type": "string", "required": True,
                                 "description": "Search query (city, place name, etc.)"},
                       "limit": {"type": "integer", "default": 10,
                                 "description": "Maximum number of results (1-20)"},
                   })
    def places_search(self, q="", limit=10):
        return self._core.places_search(q=q, limit=limit)

    @skill_command(name="place", help="Get place details by Google Place ID", args={})
    def place(self, place_id):
        return self._core.place(place_id)

    # ── Discovery ──────────────────────────────────────────────────

    @skill_command(name="profile-match",
                   help="Match DCers from a description, or recommend if no query. "
                        "Profiles only. Filters compose with AND. Each result includes "
                        "`score` (composite, sortable), `vectorScore` (pure semantic similarity), "
                        "and `keywordScore` (when reranker ran).",
                   args={
                       "query":                    {"type": "string", "description": "Free-form description ('DCers in Lisbon who run SaaS'). Omit to get recommendations from your own profile."},
                       "limit":                    {"type": "integer", "default": 50, "description": "Max results (1-50)."},
                       "location-chapter-place-id": {"type": "string", "description": "Google Place ID — DCers based here."},
                       "location-current-place-id": {"type": "string", "description": "Google Place ID — DCers currently here."},
                       "event-id":                  {"type": "string", "description": "Event ID — DCers attending this event (valid ticket only)."},
                       "is-dcb":                    {"type": "boolean", "description": "When true, narrow to DC BLACK members only."},
                       "industry":                  {"type": "string", "description": "Exact match on PrimaryBusinessIndustry. e.g. 'SaaS & Tech', 'Marketing Agency', 'Ecommerce & Amazon', 'Coaching', 'Other'."},
                       "min-team-size":             {"type": "string", "description": "'At least this team size' filter. e.g. '10-14'. Ordered None<1-2<3-5<6-9<10-14<15-19<20-34<35-49<50-74<75-99<100+. Privacy-gated to DCers who set TeamSizePrivacy to all-DCers."},
                       "min-revenue":               {"type": "string", "description": "'At least this revenue' filter. e.g. '$1M+', '$250K+'. Privacy-gated to DCers who set AnnualRevenuePrivacy to all-DCers."},
                       "gender":                    {"type": "string", "description": "Exact match. 'Man' | 'Woman' | 'Non-binary'. NOTE: gender is sparsely populated — most DCers leave it blank; use as a 'narrow if set' hint."},
                       "no-rerank":                 {"type": "boolean", "description": "Skip the keyword reranker and return results in raw vector-similarity order. Useful for fuzzy/semantic queries or A/B comparison."},
                   })
    def profile_match(self, query=None, limit=50,
                      location_chapter_place_id=None,
                      location_current_place_id=None,
                      event_id=None, is_dcb=None,
                      industry=None, min_team_size=None, min_revenue=None,
                      gender=None, no_rerank=None):
        return self._core.profile_match(
            query=query,
            limit=limit,
            location_chapter_place_id=location_chapter_place_id,
            location_current_place_id=location_current_place_id,
            event_id=event_id,
            is_dcb=is_dcb,
            industry=industry,
            min_team_size=min_team_size,
            min_revenue=min_revenue,
            gender=gender,
            no_rerank=no_rerank,
        )

    # ── Locator ────────────────────────────────────────────────────

    @skill_command(name="locator",
                   help="Weekly locator digest [--sections homeCity,favoriteCities,favoritePeople,myTrips]",
                   parser=_DCCore._parse_list_args,
                   args={
                       "sections": {"type": "string",
                                    "description": "Comma-separated list: homeCity, favoriteCities, favoritePeople, myTrips. Empty = all sections"},
                   })
    def locator(self, sections="", **_unused):
        return self._core.locator(sections=sections)

    # ── Terminal UI (optional) ─────────────────────────────────────
    #
    # `dc term` (alias `dc tui`) launches DC Terminal, the keyboard-driven
    # Textual app shipped in the sibling `dc_tui` package
    # (`pip install 'dynamitecircle[term]'`). It is
    # a CLI-only built-in, never an MCP tool, and both the package and
    # `textual` are imported lazily so the stdlib-only CLI stays that way.

    def _cli_builtins(self) -> dict:
        return {
            "term": ("DC Terminal, the interactive terminal app — inbox, events, Locator, trips, people, "
                     "notifications (needs: pip install 'dynamitecircle[term]')", self.run_tui),
            "tui": ("Same as dc term", self.run_tui),
            "doctor": ("Check the setup: API key, connection, rate limits, Python, optional extras", self.run_doctor),
            "open": ("Open DC in the browser: dc open [inbox|events|locator|trips|profile|<url>]", self.run_open),
            "watch": ("Print new unread messages as they arrive: dc watch [--every SECONDS] (Ctrl-C stops)", self.run_watch),
        }

    # ── CLI built-ins: doctor / open / watch / setup <agent> ──────────

    def run_doctor(self, argv=None) -> int:
        """Each check on one line; exit code of the first failure (or 0)."""
        import platform
        worst = EXIT_OK
        def line(ok, label, detail=""):
            print("%s %-14s %s" % ("✓" if ok else "✗", label, detail))
        py_ok = sys.version_info >= (3, 9)
        line(py_ok, "python", platform.python_version() + ("" if py_ok else " — 3.9 or newer is needed"))
        key = os.environ.get("DC_API_KEY") or ""
        line(bool(key), "api key", ("dk_…%s (from %s)" % (key[-4:], self.env_path)) if key
             else "missing — run: dc setup --api-key dk_<api-key>")
        if not key:
            worst = EXIT_AUTH
        else:
            try:
                me = self.profile()
                me = getattr(me, "data", me)
                line(True, "connection", "%s as userID[%s] %s" % (self._core._build_url("").rstrip("/"),
                                                                   me.get("userID"), me.get("displayName") or ""))
                limits = self.limits()
                limits = getattr(limits, "data", limits) or {}
                left = (limits.get("usage") or {}).get("remaining") or {}
                if limits.get("perMinute") or limits.get("perDay"):
                    line(True, "rate limits", "%s/%s a minute · %s/%s a day left" % (
                        left.get("perMinute", "?"), limits.get("perMinute", "?"), left.get("perDay", "?"), limits.get("perDay", "?")))
            except DCError as e:
                worst = exit_code_for(e)
                line(False, "connection", str(e))
        line(True, "client", "dc %s" % DC_API_VERSION)
        line(_MCP_AVAILABLE, "mcp extra", "installed" if _MCP_AVAILABLE else "not installed — pip install 'dynamitecircle[mcp]' for --mcp")
        try:
            from dc_tui import textual_problem
            problem = textual_problem()
        except ImportError:
            problem = "not installed — pip install 'dynamitecircle[term]' for dc term"
        line(not problem, "term extra", problem or "installed")
        return worst

    _OPEN_PAGES = {"inbox": "/inbox", "events": "/events", "locator": "/locator", "trips": "/locator/my-trips",
                   "profile": "/profile", "home": "/", "search": "/search", "members": "/members"}

    def run_open(self, argv=None) -> int:
        import webbrowser
        target = (list(argv or []) or ["home"])[0]
        base = "https://dc.dynamitecircle.com"
        if target.startswith("http://") or target.startswith("https://"):
            url = target
        elif target in self._OPEN_PAGES:
            url = base + self._OPEN_PAGES[target]
        else:
            print("Usage: dc open [%s|<url>]" % "|".join(sorted(self._OPEN_PAGES)), file=sys.stderr)
            return EXIT_USAGE
        print(url)
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 — the URL is printed either way
            pass
        return EXIT_OK

    def run_watch(self, argv=None) -> int:
        """Poll the unread inbox and print each room that gains new messages."""
        import time as _time
        args = list(argv or [])
        every = 60
        if "--every" in args:
            try:
                every = max(15, int(args[args.index("--every") + 1]))
            except (IndexError, ValueError):
                print("Usage: dc watch [--every SECONDS]  (15 or more)", file=sys.stderr)
                return EXIT_USAGE
        seen = {}
        first = True
        print("watching your inbox every %ds — Ctrl-C stops" % every, file=sys.stderr)
        try:
            while True:
                try:
                    data = self.inbox()
                    data = getattr(data, "data", data) or {}
                except DCError as e:
                    print("Error: %s" % e, file=sys.stderr)
                    code = exit_code_for(e)
                    if code in (EXIT_AUTH, EXIT_USAGE):
                        return code
                    _time.sleep(every)
                    continue
                current = {}                    # a room that was read drops out of the response: its count is 0
                for room in self._list_of(data) or []:
                    if not isinstance(room, dict):
                        continue
                    rid, count = room.get("roomID"), int(room.get("badgeCount") or room.get("unreadCount") or 0)
                    current[rid] = count
                    if count > seen.get(rid, 0) and not first:
                        name = _TERMINAL_CONTROL.sub("", str(room.get("roomName") or room.get("name") or rid))
                        print("%s  %s  +%d new" % (_time.strftime("%H:%M"), name, count - seen.get(rid, 0)), flush=True)
                # a room missing from a full answer was read; from a partial page it may only
                # have dropped below the cut-off, so keep its baseline
                complete = not (isinstance(data, dict) and data.get("has_more"))
                seen = current if complete else {**seen, **current}
                if first:
                    extra = data.get("extra") if isinstance(data, dict) and isinstance(data.get("extra"), dict) else {}
                    total = (data.get("totalUnread") if isinstance(data, dict) else None) or extra.get("totalUnread")
                    print("%d unread right now" % int(total if total is not None else sum(seen.values())), flush=True)
                    first = False
                _time.sleep(every)
        except KeyboardInterrupt:
            return EXIT_OK

    _AGENTS = ("claude", "codex", "gemini")

    def run_setup_agent(self, agent: str, argv=None) -> int:
        """`dc setup claude|codex|gemini [--apply]`: register the dc MCP server with an AI agent."""
        import shlex
        import shutil
        apply = "--apply" in list(argv or [])
        exe = sys.executable
        script = os.path.abspath(self.source_file)
        if agent == "claude":
            cmd = ["claude", "mcp", "add", "--scope", "user", "dc", "--", exe, script, "--mcp"]
            print("Claude Code:\n  " + " ".join(shlex.quote(c) for c in cmd))
            if apply:
                if not shutil.which("claude"):
                    print("Error: the `claude` CLI is not on PATH", file=sys.stderr)
                    return EXIT_ERROR
                import subprocess
                return EXIT_OK if subprocess.run(cmd).returncode == 0 else EXIT_ERROR
            print("\nRun it, or: dc setup claude --apply")
            return EXIT_OK
        if agent == "codex":
            path = os.path.expanduser("~/.codex/config.toml")
            snippet = "\n[mcp_servers.dc]\ncommand = %s\nargs = [%s, \"--mcp\"]\n" % (json.dumps(exe), json.dumps(script))
        else:
            path = os.path.expanduser("~/.gemini/settings.json")
            snippet = json.dumps({"mcpServers": {"dc": {"command": exe, "args": [script, "--mcp"]}}}, indent=2)
        print("%s — add to %s:\n%s" % (agent.title(), path, snippet))
        if not apply:
            print("\nOr: dc setup %s --apply" % agent)
            return EXIT_OK
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if agent == "codex":
            existing = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
            if "[mcp_servers.dc]" in existing:
                print("already registered in %s" % path)
                return EXIT_OK
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(snippet)
        else:
            settings = {}
            if os.path.exists(path):
                try:
                    settings = json.load(open(path, encoding="utf-8"))
                except ValueError:
                    print("Error: %s is not valid JSON — not touching it" % path, file=sys.stderr)
                    return EXIT_ERROR
            settings.setdefault("mcpServers", {})["dc"] = {"command": exe, "args": [script, "--mcp"]}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(settings, fh, indent=2)
        print("registered dc in %s" % path)
        return EXIT_OK

    def run_tui(self, argv=None) -> int:
        """Launch the terminal UI. Returns a process exit code."""
        try:
            import dc_tui  # noqa: WPS433 — lazy on purpose
        except ImportError:
            print(
                "dc term needs the `dc_tui` package that ships next to dc.py.\n"
                "Install the full client with: pip install 'dynamitecircle[term]'\n"
                "(A single-file copy of dc.py doesn't include the terminal UI.)",
                file=sys.stderr,
            )
            return 1
        return int(dc_tui.run(self, list(argv or [])) or 0)

    # ── MCP server (optional) ──────────────────────────────────────
    #
    # When the user runs `python3 dc.py --mcp`, the same registered
    # commands are exposed as MCP tools over stdio. The `mcp` package is
    # imported lazily — CLI and Python-import users never need it.

    def run_mcp(self) -> int:
        """Run as an MCP server over stdio. Requires `pip install mcp`."""
        if not _MCP_AVAILABLE:
            if sys.version_info < (3, 10):
                print(
                    "MCP mode needs Python 3.10 or newer (the 'mcp' package does not "
                    "support %d.%d). The CLI, library and dc term work on this Python."
                    % sys.version_info[:2],
                    file=sys.stderr,
                )
                return 1
            print(
                "MCP mode requires the optional 'mcp' package.\n"
                "Install it with: pip install -r py/requirements.txt\n"
                "    or:           pip install mcp",
                file=sys.stderr,
            )
            return 1

        import asyncio

        server = _MCPServer("dc")

        @server.list_tools()
        async def _list_tools():
            tools = []
            for name in sorted(self._commands):
                cmd = self._commands[name]
                # Derive positional names from the wrapper signature so the
                # agent gets them as named fields (`event_id`, `city_id`, …).
                sig = inspect.signature(cmd["fn"])
                positional = [
                    p.name.replace("_", "-")
                    for p in sig.parameters.values()
                    if p.name != "self"
                    and p.default is inspect.Parameter.empty
                    and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                   inspect.Parameter.POSITIONAL_ONLY)
                ]
                description = cmd["help"] or f"DC command: {name}"
                if name in _WRITE_COMMANDS:
                    description += "\n\n⚠️ Write operation: mutates your DC account data."
                tools.append(_mcp_types.Tool(
                    # MCP tool names are snake_case (e.g. `trip_create`), so a
                    # client sees `mcp__dc__trip_create`. The CLI keeps its
                    # kebab command name (`dc trip-create`).
                    name=name.replace("-", "_"),
                    description=description,
                    inputSchema=_build_input_schema(cmd.get("args"), positional=positional),
                    annotations=_mcp_types.ToolAnnotations(**_tool_annotations(name)),
                ))
            return tools

        @server.call_tool()
        async def _call_tool(name: str, arguments: dict):
            # Tool names are snake_case (`trip_create`); commands are keyed by
            # their kebab CLI name (`trip-create`). Accept either form.
            cmd = self._commands.get(name) or self._commands.get(name.replace("_", "-"))
            if not cmd:
                return [_mcp_types.TextContent(type="text", text=f"Unknown tool: {name}")]
            try:
                # Reuse each command's parser by translating MCP arguments
                # back into a CLI-style raw_args list (kebab-case flags).
                # Agents send positional args by their declared name (e.g.
                # {"event-id": "abc"} for `event-rsvp <eventID>`). Translate
                # those back into positional CLI args so each command's
                # parser sees the same shape it does from the CLI.
                fn_sig = inspect.signature(cmd["fn"])
                # Positional field names are snake_case in the MCP schema and
                # match the Python parameter names directly.
                positional_names = [
                    p.name
                    for p in fn_sig.parameters.values()
                    if p.name != "self"
                    and p.default is inspect.Parameter.empty
                    and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                   inspect.Parameter.POSITIONAL_ONLY)
                ]
                args = dict(arguments or {})
                raw_args: list = []
                # Positionals first, in declared order
                for pname in positional_names:
                    if pname in args:
                        raw_args.append(str(args.pop(pname)))
                # Then remaining values as flags. Snake field -> kebab CLI flag
                # (e.g. `user_id` -> `--user-id`).
                for k, v in args.items():
                    flag = f"--{k.replace('_', '-')}"
                    if isinstance(v, bool):
                        # An explicit false must reach the command (e.g.
                        # turning a digest off), so it is sent as a value,
                        # not dropped.
                        raw_args.append(flag if v else f"{flag}=false")
                        continue
                    raw_args.append(flag)
                    raw_args.append(str(v))
                result = self._invoke(cmd, raw_args)
            except (UsageError, DCError) as e:
                return [_mcp_types.TextContent(type="text", text=f"Error: {e}")]

            data = result.data if isinstance(result, Result) else result
            emitted = result.emitted if isinstance(result, Result) else ""

            payload = json.dumps(data, indent=2, ensure_ascii=False, default=str) \
                if isinstance(data, (dict, list)) else str(data) if data is not None else ""

            content = [_mcp_types.TextContent(type="text", text=payload)]
            # Surface any emit() output as a second TextContent so the
            # calling agent receives both the data and the follow-up
            # instructions in a single tool-call response.
            if emitted:
                content.append(_mcp_types.TextContent(
                    type="text",
                    text=f"📣 emit:\n{emitted}",
                ))
            # When the result is a JSON object (the standard list envelope
            # `{items, count, cursor, has_more}` or a single record), also
            # return it as `structuredContent` so structure-aware clients can
            # consume it without re-parsing the text. We deliberately do NOT
            # declare an `outputSchema` on the tools: the SDK would then
            # strictly validate every response (including error/edge shapes)
            # against it. Lists/scalars stay text-only. Returning a 2-tuple
            # `(content, structured)` is the SDK's combined-content contract.
            if isinstance(data, dict):
                return content, data
            return content

        async def _main():
            async with _mcp_stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())

        try:
            asyncio.run(_main())
        except KeyboardInterrupt:
            pass
        return 0


def main():
    """Entry point for the `dc` console script (PyPI install)."""
    if "--mcp" in sys.argv:
        return DC().run_mcp()
    if sys.argv[1:2] in (["term"], ["tui"]):
        # `dc term` (or the older `dc tui`) — DC Terminal (see DC.run_tui). Handled
        # before dispatch so it never becomes an MCP tool.
        return DC().run_tui(sys.argv[2:])
    return DC().dispatch()


if __name__ == "__main__":
    sys.exit(main())
