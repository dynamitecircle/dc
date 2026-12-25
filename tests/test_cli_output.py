"""The CLI output contract and exit codes (no network: HttpClient is stubbed).

- piped output stays plain JSON (no envelope), so existing scripts never break;
- `--count`, `--ids-only`, `--quiet` work on any list result;
- every error class has its own exit code.
"""

from __future__ import annotations
import json

import pytest

import dc


ROOMS = {"items": [{"roomID": "r1", "name": "SaaS", "type": "channel"},
                   {"roomID": "r2", "name": "AI", "type": "channel"}],
         "cursor": None}


@pytest.fixture
def stub(monkeypatch):
    """Route every GET to `responses[path-prefix]` (an API envelope or an exception)."""
    monkeypatch.setenv("DC_API_KEY", "dk_test")
    responses = {}

    def fake_get(url, headers=None):
        for prefix, value in responses.items():
            if prefix in url:
                if isinstance(value, Exception):
                    raise value
                return value
        return {"ok": True, "data": {}}

    monkeypatch.setattr(dc.HttpClient, "get", staticmethod(fake_get))
    return responses


def run(capsys, *argv):
    code = dc.DC().dispatch(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_piped_output_is_plain_json(stub, capsys):
    stub["/rooms"] = {"ok": True, "data": {"rooms": ROOMS["items"]}}
    code, out, _ = run(capsys, "rooms")
    assert code == 0
    data = json.loads(out)
    assert "ok" not in data and data["items"][0]["roomID"] == "r1"     # no envelope when piped


def test_count_and_ids_only(stub, capsys):
    stub["/rooms"] = {"ok": True, "data": {"rooms": ROOMS["items"]}}
    assert run(capsys, "rooms", "--count")[1].strip() == "2"
    assert run(capsys, "rooms", "--ids-only")[1].split() == ["r1", "r2"]


def test_count_on_a_non_list_is_a_usage_error(stub, capsys):
    stub["/profile"] = {"ok": True, "data": {"userID": "1", "displayName": "Simon"}}
    code, _, err = run(capsys, "profile", "--count")
    assert code == dc.EXIT_USAGE and "list" in err


def test_quiet_prints_nothing(stub, capsys):
    stub["/rooms"] = {"ok": True, "data": {"rooms": ROOMS["items"]}}
    code, out, err = run(capsys, "rooms", "-q")
    assert code == 0 and out == "" and err == ""


def test_table_lists_ids_names_types():
    text = dc.Runtime._table(ROOMS["items"])
    lines = text.splitlines()
    assert lines[0].split()[:3] == ["ID", "NAME", "TYPE"]
    assert "r1" in lines[1] and "SaaS" in lines[1] and "channel" in lines[1]


@pytest.mark.parametrize("error,expected", [
    ("unauthorized", dc.EXIT_AUTH),
    ("ticket_required", dc.EXIT_AUTH),
    ("profile_not_found", dc.EXIT_NOT_FOUND),
    ("rate_limited", dc.EXIT_RATE_LIMITED),
    ("validation_error", dc.EXIT_USAGE),
    ("server_error", dc.EXIT_ERROR),
])
def test_api_errors_map_to_exit_codes(stub, capsys, error, expected):
    stub["/profiles/"] = {"ok": False, "error": error, "message": "nope"}
    code, out, err = run(capsys, "member", "123")
    assert code == expected and error in err and out == ""


def test_network_error_exit_code(stub, capsys):
    stub["/profile"] = dc.NetworkError("Network error contacting x: refused")
    assert run(capsys, "profile")[0] == dc.EXIT_NETWORK


def test_missing_argument_is_a_usage_error_not_a_crash(stub, capsys):
    code, _, err = run(capsys, "member")
    assert code == dc.EXIT_USAGE and "user_id" in err


def test_missing_api_key_is_an_auth_error(monkeypatch, capsys):
    monkeypatch.delenv("DC_API_KEY", raising=False)
    monkeypatch.setattr(dc, "_load_dotenv", lambda *a, **k: None, raising=False)
    err = dc.DCError("Missing required environment variable: DC_API_KEY\nRun: …")
    assert dc.exit_code_for(err) == dc.EXIT_AUTH


def test_setup_and_self_test_name_the_env_file(monkeypatch, tmp_path):
    """Both report where the key lives; the path belongs to the runtime, not the core."""
    monkeypatch.setenv("DC_API_KEY", "dk_1_test")
    client = dc.DC()
    client.env_path = tmp_path / ".env.dc"
    client._core._get = lambda *a, **k: {"userID": "1", "displayName": "Test DCer"}
    assert client._core.setup("dk_1_test")["envFile"] == str(tmp_path / ".env.dc")
    result = client._core.self_test()
    assert result["ok"] is True
    assert str(tmp_path) in result["checks"][0]["message"]


def test_invalid_api_key_is_an_auth_error_not_usage():
    err = dc.DCError("bad key")
    err.code = "invalid_api_key"
    assert dc.exit_code_for(err) == dc.EXIT_AUTH


def test_ids_only_reads_ids_nested_in_a_profile():
    # profile-match items are {profile: {userID, …}, whyToMeet, …}
    assert dc.Runtime._id_of({"profile": {"userID": "u7", "displayName": "A"}, "score": 1}) == "u7"
    assert dc.Runtime._id_of({"roomID": "r1", "profile": {"userID": "u7"}}) == "r1"


def test_table_strips_terminal_escapes():
    out = dc.Runtime._table([{"roomID": "r1", "name": "evil\x1b[2J\x1b]0;x\x07name", "type": "channel"}])
    assert "\x1b" not in out and "\x07" not in out and "evil" in out


def test_jq_without_jq_never_makes_the_call(stub, capsys, monkeypatch):
    import shutil
    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(dc.HttpClient, "post", staticmethod(lambda *a, **k: calls.append(a) or {"ok": True, "data": {}}))
    code, _, err = run(capsys, "trip-create", "--place-id", "p1", "--start-date", "2027-01-01",
                       "--end-date", "2027-01-05", "--jq", ".")
    assert code == dc.EXIT_USAGE and calls == [] and "jq" in err


def test_watch_counts_unread_and_reports_new_messages(monkeypatch, capsys):
    import time
    monkeypatch.setenv("DC_API_KEY", "dk_test")
    polls = iter([
        {"items": [{"roomID": "a", "roomName": "SaaS", "badgeCount": 4}], "extra": {"totalUnread": 9}},
        {"items": [{"roomID": "a", "roomName": "SaaS", "badgeCount": 6}]},
        {"items": []},                                  # read: the API drops the room from the list
        {"items": [{"roomID": "a", "roomName": "Saa\x1b[2JS", "badgeCount": 1}]},
    ])
    client = dc.DC()
    monkeypatch.setattr(client, "inbox", lambda *a, **k: next(polls))

    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 4:
            raise KeyboardInterrupt
    monkeypatch.setattr(time, "sleep", fake_sleep)
    assert client.run_watch([]) == 0
    out = capsys.readouterr().out
    assert "9 unread right now" in out                 # the all-room total, not just this page
    assert "SaaS  +2 new" in out and "SaaS  +1 new" in out and "\x1b" not in out


def test_jq_preflight_skipped_when_count_or_quiet_wins(stub, capsys, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, "which", lambda name: None)
    stub["/rooms"] = {"ok": True, "data": {"rooms": ROOMS["items"]}}
    assert run(capsys, "rooms", "--count", "--jq", ".")[:2] == (0, "2\n")
    assert run(capsys, "rooms", "--quiet", "--jq", ".") == (0, "", "")


def test_table_json_fallback_strips_terminal_escapes():
    out = dc.Runtime._table([{"zzz": "a\x1b[2Jb\x9bc"}])
    assert "\x1b" not in out and "\x9b" not in out


def test_watch_keeps_a_baseline_for_rooms_past_a_partial_page(monkeypatch, capsys):
    import time
    monkeypatch.setenv("DC_API_KEY", "dk_test")
    polls = iter([
        {"items": [{"roomID": "a", "roomName": "SaaS", "badgeCount": 5}], "has_more": True},
        {"items": [{"roomID": "b", "roomName": "AI", "badgeCount": 1}], "has_more": True},   # a fell past the page
        {"items": [{"roomID": "a", "roomName": "SaaS", "badgeCount": 5}], "has_more": True},
    ])
    client = dc.DC()
    monkeypatch.setattr(client, "inbox", lambda *a, **k: next(polls))
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(time, "sleep", fake_sleep)
    assert client.run_watch([]) == 0
    out = capsys.readouterr().out
    assert "SaaS  +" not in out and "AI  +1 new" in out


def test_html_error_page_becomes_one_line():
    page = "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>Error</title>\n</head>\n<body>\n<pre>Error: 400 undefined: Getting metadata from plugin failed with error: {&quot;error&quot;:&quot;invalid_grant&quot;}</pre>\n</body>\n</html>\n"
    text = dc._error_body_text(page)
    assert "\n" not in text and "<" not in text and "&quot;" not in text
    assert text.startswith(dc.CREDENTIAL_PREFIX + ": Error: 400 undefined: Getting metadata")
    assert dc._error_body_text("<html><head><title>Bad Gateway</title></head><body></body></html>") == "Bad Gateway"
    assert len(dc._error_body_text("x" * 500)) == 200


def test_error_body_prefers_body_text_and_keeps_credential_hint():
    page = "<html><head><title>Error</title></head><body><p>" + "x" * 300 + " invalid_grant</p></body></html>"
    text = dc._error_body_text(page)
    assert text.startswith(dc.CREDENTIAL_PREFIX) and len(text) == 200
    assert dc._error_body_text("<html><head><title>Error</title></head><body>real cause</body></html>") == "real cause"
    assert dc._error_body_text("use setup --api-key dk_<api-key>") == "use setup --api-key dk_<api-key>"


def test_error_body_is_fast_on_malformed_pages():
    import time
    page = "<html>" + "<pre>" * 200000
    t = time.time()
    dc._error_body_text(page)
    assert time.time() - t < 0.5


def test_html_500_through_http_client(monkeypatch):
    import io
    from urllib import error as urlerror
    page = ("<!DOCTYPE html><html><head><title>Error</title></head><body><pre>Error: 400 undefined: "
            "Getting metadata from plugin failed with error: {&quot;error&quot;:&quot;invalid_grant&quot;}</pre></body></html>")

    def boom(req, timeout=30):
        raise urlerror.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(page.encode()))
    monkeypatch.setattr(dc.urlrequest, "urlopen", boom)
    out = dc.HttpClient.request("GET", "http://localhost:1/profile")
    msg = out.get("message", "")
    assert msg.startswith("HTTP 500: " + dc.CREDENTIAL_PREFIX)


def test_error_body_strips_controls_and_keeps_unicode_offsets():
    assert dc._error_body_text("<html><body><pre>" + chr(27) + "[31mred" + chr(7) + " alert</pre></body></html>") == "red alert"
    page = "<html><head><title>" + chr(0x130) + "stanbul</title></head><body><pre>Bad Gateway</pre></body></html>"
    assert dc._error_body_text(page) == "Bad Gateway"


def test_tag_strip_is_linear_on_stray_brackets():
    import time
    t = time.time()
    dc._error_body_text("<html>" + "<" * 200000 + "</x")
    assert time.time() - t < 0.5


def test_non_utf8_html_error_keeps_status_and_text(monkeypatch):
    import io
    from email.message import Message
    from urllib import error as urlerror
    hdrs = Message()
    hdrs["Content-Type"] = "text/html; charset=iso-8859-1"
    cafe = "Caf" + chr(0xe9)
    page = ("<html><body><pre>" + cafe + " is down</pre></body></html>").encode("latin-1")

    def boom(req, timeout=30):
        raise urlerror.HTTPError(req.full_url, 502, "bad", hdrs, io.BytesIO(page))
    monkeypatch.setattr(dc.urlrequest, "urlopen", boom)
    out = dc.HttpClient.request("GET", "http://localhost:1/profile")
    assert out.get("message") == "HTTP 502: " + cafe + " is down"


def test_unusable_charset_falls_back(monkeypatch):
    import io
    from email.message import Message
    from urllib import error as urlerror
    hdrs = Message()
    hdrs["Content-Type"] = "text/html; charset=idna"

    def boom(req, timeout=30):
        raise urlerror.HTTPError(req.full_url, 502, "bad", hdrs, io.BytesIO(b"<html><body><pre>down</pre></body></html>"))
    monkeypatch.setattr(dc.urlrequest, "urlopen", boom)
    out = dc.HttpClient.request("GET", "http://localhost:1/profile")
    assert out.get("message") == "HTTP 502: down"
