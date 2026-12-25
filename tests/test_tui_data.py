from __future__ import annotations


def test_align_row_fits_any_width_and_ends_with_the_date():
    from dc_tui.format import align_row, display_width
    import re
    strip = lambda s: re.sub(r"\[/?[^\]]*\]", "", s)
    for width in (30, 36, 48, 80, 120):
        row = strip(align_row(width, "Chonticha Hanon", "30 Oct – 15 Dec 2026", "Chiang Mai, Thailand", prefix="   "))
        assert display_width(row) == width, (width, row)
        assert row.endswith("30 Oct – 15 Dec 2026")                        # flush right
    narrow = strip(align_row(32, "Chonticha Hanon", "01–06 Oct 2026", "a very long place name"))
    assert "place" not in narrow and narrow.endswith("01–06 Oct 2026")   # extra dropped, date kept


"""Offline tests for the `dc tui` data layer — cache, rate budget, layout maths,
and the DataClient's stale-while-revalidate behaviour with a stub client.

No Textual import here: these run on the stdlib alone, on Python 3.9+.
"""
import sys

import pytest

from dc_tui.budget import RateBudget
from dc_tui.cache import DiskCache
from dc_tui.data import DataClient, INVALIDATES
from dc_tui.layout import layout_mode, pane_widths


class _Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class _StubDC:
    """Stands in for `dc.DC`: counts calls, can be told to fail."""

    def __init__(self):
        self.calls = []
        self.fail = False

    def trips(self, past=False, limit=50, cursor=None):
        self.calls.append(("trips", past))
        if self.fail:
            raise RuntimeError("boom")
        return {"items": [{"tripID": "t1"}], "count": 1}

    def limits(self):
        self.calls.append(("limits",))
        return {"tier": "dcb", "perMinute": 60, "perDay": 3000}

    def trip_delete(self, trip_id):
        self.calls.append(("trip-delete", trip_id))
        return {"ok": True}


@pytest.fixture
def client(tmp_path):
    clock = _Clock()
    dc = _StubDC()
    cache = DiskCache(tmp_path / "cache", clock=clock)
    api = DataClient(dc, cache=cache, budget=RateBudget(clock=clock), clock=clock)
    return api, dc, clock


# ── layout ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("width,mode", [(40, "compact"), (80, "compact"), (81, "single"),
                                        (99, "single"), (100, "split"), (139, "split"), (140, "wide"), (300, "wide")])
def test_layout_mode_breakpoints(width, mode):
    assert layout_mode(width) == mode


def test_pane_widths_sum_to_width():
    for width in (20, 80, 100, 140, 231):
        left, right = pane_widths(width)
        assert left + right == width
        assert right == 0 or right >= 40


# ── cache ─────────────────────────────────────────────────────────────

def test_cache_roundtrip_and_ttl(tmp_path):
    clock = _Clock()
    cache = DiskCache(tmp_path, clock=clock)
    key = DiskCache.key("trips", past=False)
    assert cache.get(key) is None
    cache.set(key, "trips", {"items": []})
    assert cache.get_fresh(key, "trips") is not None
    clock.t += cache.ttl_for("trips") + 1
    assert cache.get_fresh(key, "trips") is None          # stale …
    assert cache.get(key) is not None                     # … but still there


def test_cache_key_is_stable_and_filename_safe():
    a = DiskCache.key("event-schedule", "ev/1", limit=5)
    b = DiskCache.key("event-schedule", "ev/1", limit=5)
    assert a == b and "/" not in a and a.startswith("event-schedule.")
    assert DiskCache.key("event-schedule", "ev/2") != a


def test_cache_invalidate_by_command(tmp_path):
    cache = DiskCache(tmp_path)
    cache.set(DiskCache.key("trips"), "trips", 1)
    cache.set(DiskCache.key("rooms"), "rooms", 2)
    assert cache.invalidate(["trips"]) >= 1
    assert cache.get(DiskCache.key("trips")) is None
    assert cache.get(DiskCache.key("rooms")) is not None


# ── budget ────────────────────────────────────────────────────────────

def test_budget_reads_headers_case_insensitively():
    clock = _Clock()
    b = RateBudget(clock=clock)
    b.observe_headers({"x-ratelimit-limit": "60", "X-RateLimit-Remaining": "12",
                       "X-RateLimit-Reset": str(int(clock.t) + 30), "X-RateLimit-Daily-Remaining": "2500"})
    snap = b.snapshot()
    assert snap["minute"]["limit"] == 60 and snap["minute"]["remaining"] == 12
    assert snap["day"]["remaining"] == 2500
    assert "12/60 a min" in b.summary()


def test_budget_reserve_blocks_background_not_foreground():
    b = RateBudget(clock=_Clock())
    b.observe_headers({"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "2"})
    assert not b.can_spend(1, background=True)      # 20% reserve of 10 = 2
    assert b.can_spend(1, background=False)


def test_budget_poll_interval_slower_for_dcc_than_dcb():
    dcc, dcb = RateBudget(clock=_Clock()), RateBudget(clock=_Clock())
    dcc.observe_limits({"tier": "dcc", "perMinute": 10, "perDay": 300})
    dcb.observe_limits({"tier": "dcb", "perMinute": 60, "perDay": 3000})
    assert dcc.poll_interval() > dcb.poll_interval()
    assert dcb.poll_interval(idle_seconds=1200) > dcb.poll_interval()


# ── data client ───────────────────────────────────────────────────────

def test_fetch_uses_cache_then_refetches_when_stale(client):
    api, dc, clock = client
    first = api.fetch("trips")
    assert not first.from_cache and first.ok and first.data["count"] == 1
    second = api.fetch("trips")
    assert second.from_cache and not second.stale
    assert dc.calls.count(("trips", False)) == 1
    clock.t += api.cache.ttl_for("trips") + 1
    third = api.fetch("trips")
    assert not third.from_cache and dc.calls.count(("trips", False)) == 2


def test_fetch_falls_back_to_stale_on_error(client):
    api, dc, clock = client
    api.fetch("trips")
    clock.t += 10_000
    dc.fail = True
    fetched = api.fetch("trips")
    assert fetched.stale and fetched.error and fetched.data["count"] == 1


def test_fetch_error_without_cache_has_no_data(client):
    api, dc, _ = client
    dc.fail = True
    fetched = api.fetch("trips")
    assert fetched.data is None and not fetched.ok


def test_limits_feed_the_budget(client):
    api, _, _ = client
    api.fetch("limits")
    assert api.budget.snapshot()["tier"] == "dcb"
    assert api.budget.snapshot()["day"]["limit"] == 3000


def test_mutate_invalidates_dependent_reads(client):
    api, dc, _ = client
    api.fetch("trips")
    result = api.mutate("trip-delete", "t1")
    assert result.ok and ("trip-delete", "t1") in dc.calls
    assert "trips" in INVALIDATES["trip-delete"]
    assert api.fetch("trips").from_cache is False        # cache was dropped


def test_unknown_command_is_an_error_not_a_crash(client):
    api, _, _ = client
    fetched = api.fetch("no-such-command")
    assert not fetched.ok and "no command" in fetched.error


# ── entry point ───────────────────────────────────────────────────────

def test_run_tui_prints_install_hint_without_textual(monkeypatch, capsys):
    import dc
    monkeypatch.setitem(sys.modules, "textual", None)      # make `import textual` fail
    import dc_tui
    assert dc_tui.run(dc.DC, []) == 1
    assert "dynamitecircle[term]" in capsys.readouterr().err


@pytest.mark.parametrize("version,ok", [("1.0.0", False), ("5.9.1", False), ("6.0.0", True), ("8.2.8", True), ("10.0", True)])
def test_old_textual_is_refused_by_tui_and_doctor(monkeypatch, capsys, version, ok):
    import types
    import dc
    import dc_tui
    monkeypatch.setitem(sys.modules, "textual", types.SimpleNamespace(__version__=version))
    monkeypatch.setenv("DC_API_KEY", "")
    assert (dc_tui.textual_problem() == "") is ok
    dc.DC().run_doctor()
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "term extra" in ln)
    assert line.startswith("✓" if ok else "✗") and (ok or version in line)
    if not ok:
        assert dc_tui.run(dc.DC, []) == 1
        assert "too old" in capsys.readouterr().err


def test_textual_floor_matches_the_tui_extra():
    import pathlib
    import re
    import dc_tui
    text = (pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'"textual>=(\d+)\.(\d+)"', text).groups() == tuple(str(n) for n in dc_tui._MIN_TEXTUAL)


def test_dc_main_routes_tui_subcommand(monkeypatch):
    import dc
    seen = {}
    monkeypatch.setattr(dc.DC, "run_tui", lambda self, argv=None: (seen.__setitem__("argv", list(argv)), 0)[1])
    for name in ("term", "tui"):                   # dc term, and the older dc tui
        monkeypatch.setattr(sys, "argv", ["dc", name, "--clear-cache"])
        assert dc.main() == 0 and seen["argv"] == ["--clear-cache"]


def test_tui_is_not_an_mcp_tool():
    """`tui` is a CLI-only built-in — it must never be registered as a command."""
    import dc
    assert "tui" not in dc.DC()._commands and "term" not in dc.DC()._commands


# ── formatting ────────────────────────────────────────────────────────

def test_strip_markdown_flattens_announcement_bodies():
    from dc_tui.format import strip_markdown
    raw = "**Traveling soon? Post Your Trip!**\n[![](https://dc.mba/x)](https://dc.mba/x)\n_Add_ your [trip](https://dc.mba/t) `now`"
    assert strip_markdown(raw) == "Traveling soon? Post Your Trip! Add your trip now"
    assert strip_markdown(None) == ""


def test_run_help_and_clear_cache_paths(monkeypatch, capsys, tmp_path):
    """The entry point's non-app paths must import cleanly (the app itself needs a terminal)."""
    import dc
    import dc_tui
    monkeypatch.setenv("DC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(dc_tui, "textual_problem", lambda: "")   # --help needs no Textual
    assert dc_tui.run(dc.DC, ["--help"]) == 0
    assert "usage: dc term" in capsys.readouterr().out
    dc_tui.clear_cache()
    assert "cleared" in capsys.readouterr().err


# ── screen helpers (pure functions, no Textual app needed) ────────────

def test_listing_plain_strips_html_and_collapses_whitespace():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.listing import plain
    assert plain("<p>Hello&nbsp;<b>world</b></p>\n\n  again", True) == "Hello world again"
    assert plain("  a   b ") == "a b"


def test_events_time_and_day_helpers():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.events import _day_label, _hhmm, _is_global
    assert _hhmm("2026-10-22T09:30:00+07:00") == "09:30"
    assert _hhmm("14:05") == "14:05"
    assert _hhmm(None) == ""
    assert _day_label("2026-10-22") == "Thursday Oct 22"
    assert _day_label("") == "Date TBD"


def test_people_flatten_search_hit():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.people import _flatten
    assert _flatten({"profile": {"userID": "1", "displayName": "A"}, "score": 0.9})["_score"] == 0.9
    assert _flatten({"userID": "2"})["userID"] == "2"


def test_every_section_has_a_real_screen():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.app import SCREEN_CLASSES
    from dc_tui.screens import SECTIONS
    assert {s.id for s in SECTIONS} == set(SCREEN_CLASSES)


def test_events_global_vs_local_split():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.events import _is_global
    assert _is_global({"eventType": "dcbkk"}) and _is_global({"eventType": "dc-black"})
    assert _is_global({"eventType": "dc-chapter-event"})                  # GlobalEventList in shared/enum.ts
    assert not _is_global({"eventType": "junto"}) and not _is_global({"eventType": "dinner"})


def test_trunc_and_pad_are_cell_aware():
    from dc_tui.format import display_width, pad, rpad, trunc
    assert display_width("👤 Trip") == 7                      # emoji = 2 columns + space + 4
    assert display_width("★ ✈ 🎟") == 5                       # text-presentation symbols are 1, as Rich lays them out
    assert display_width(trunc("👤 Traveling soon", 8)) <= 8
    assert display_width(pad("日本", 6)) == 6 and rpad("Sep 29", 8) == "  Sep 29"


def test_dates_are_zero_padded_with_year():
    from dc_tui.format import date_range, fmt_date
    assert fmt_date("2026-10-06") == "06 Oct 2026" and fmt_date("2026-09-28T10:00:00Z") == "28 Sep 2026"
    assert date_range("2026-10-22", "2026-10-25") == "22–25 Oct 2026"
    assert date_range("2027-03-02", "2027-03-04") == "02–04 Mar 2027"
    assert date_range("2026-09-30", "2026-10-02") == "30 Sep – 02 Oct 2026"
    assert date_range("2026-12-21", "2027-01-06") == "21 Dec 2026 – 06 Jan 2027"


def test_locator_grouping_helpers():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.locator import _group_by_event, _group_by_member, _name_list
    a, b = {"userID": "1", "displayName": "Ann"}, {"userID": "2", "displayName": "Bo"}
    groups = _group_by_member([{"tripID": "t2", "member": a, "startDate": "2026-11-01"},
                               {"tripID": "t1", "member": a, "startDate": "2026-10-01"},
                               {"tripID": "t3", "member": b, "startDate": "2026-09-15"},
                               {"tripID": "t1", "member": a, "startDate": "2026-10-01"}])   # duplicate tripID dropped
    assert [g["member"]["userID"] for g in groups] == ["2", "1"]            # earliest trip first
    assert [t["tripID"] for t in groups[1]["trips"]] == ["t1", "t2"]
    ev = _group_by_event([{"eventID": "e", "eventName": "DCBKK", "member": a}, {"eventID": "e", "eventName": "DCBKK", "member": b},
                          {"eventID": "e", "eventName": "DCBKK", "member": a}])
    assert ev[0]["count"] == 2
    assert _name_list(["A"]) == "A" and _name_list(["A", "B"]) == "A and B"
    assert _name_list(list("ABCDEFGH")) == "A, B, C, D, E and 3 others"


def test_announcement_channel_resolves_from_url():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.screens import _announcement_channel
    a = {"announcementURL": "https://dc.dynamitecircle.com/channel/yUoLEhfJb4JSJptyZ1O6/message/TBK"}
    assert _announcement_channel(a, {"yUoLEhfJb4JSJptyZ1O6": "DC Announcements"}) == "DC Announcements"
    assert _announcement_channel(a, {}) == "Announcements"
    assert _announcement_channel({"channelName": "DCBKK Announcements"}, {}) == "DCBKK Announcements"


def test_reply_prefix_is_split_out():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.rooms import _split_reply
    assert _split_reply("▌ Replying to Sharif ElKomi in SaaS The app generates reports") == ("The app generates reports", "Sharif ElKomi")
    assert _split_reply("plain message") == ("plain message", None)
    assert _split_reply("▌ Replying to Simon Payne in DC Early Adopters Thanks Simon!", "DC Early Adopters") == ("Thanks Simon!", "Simon Payne")




def test_flag_from_country_code():
    from dc_tui.format import flag
    assert flag("JP") == "\U0001F1EF\U0001F1F5" and flag("th") == "\U0001F1F9\U0001F1ED"
    assert flag("") == "" and flag("X1") == "" and flag(None) == ""


def test_unconfirmed_event_dates_show_month_only():
    from dc_tui.format import event_dates
    assert event_dates({"startDate": "2027-07-26", "endDate": "2027-07-30", "isDateConfirmed": False}) == "Jul 2027"
    assert event_dates({"startDate": "2027-07-26", "endDate": "2027-07-30", "isDateConfirmed": True}) == "26–30 Jul 2027"
    assert event_dates({"startDate": "2027-07-26", "endDate": "2027-07-30"}) == "26–30 Jul 2027"


def test_labels_and_global_set_follow_the_web_enum():
    from dc_tui.labels import call_kind_label, event_type_label, is_global_event, room_type_label
    assert is_global_event({"eventType": "dc-chapter-event"}) and is_global_event({"eventType": "dc-x"})
    assert not is_global_event({"eventType": "junto"}) and not is_global_event({"eventType": "mastermind-meetup"})
    assert event_type_label("mastermind-meetup") == "Mastermind" and event_type_label("dc-black") == "DC BLACK"
    assert room_type_label("quick-question") == "Quick Question" and call_kind_label("welcome") == "Community Welcome Call"


def test_date_range_edge_cases_match_formatdates():
    from dc_tui.format import date_range
    assert date_range("2026-10-08", "2026-10-06") == "06–08 Oct 2026"     # reversed endpoints swapped
    assert date_range(None, "2026-10-08") == "08 Oct 2026"                # end-only


def test_profile_lines_follow_web_order():
    from dc_tui.profile import profile_lines
    lines = profile_lines({"displayName": "A", "userName": "a", "businessName": "Acme", "chapter": {"cityName": "Osaka", "countryCode": "JP"},
                           "hobbies": "chess"}, width=80)
    text = "\n".join(lines)
    assert text.index("Location") < text.index("Primary Business") < text.index("About Me")
    assert "Home Chapter:" in text and "Business Name:" in text and "Non-Business Hobbies:" in text


def test_flags_are_wrapped_in_a_default_foreground_span():
    from dc_tui.format import align_row, flag, guard_flags
    assert guard_flags("x " + flag("JP") + " y") == "x [default]" + flag("JP") + "[/default] y"
    row = align_row(60, flag("IT") + " Bologna", "01–06 Oct 2026", prefix="    ", name_markup="%s")
    assert "[default]" + flag("IT") + "[/default]" in row


def test_date_cells_right_align_in_every_format_but_names_do_not():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.listing import _DATE_CELL
    for text in ("05 Oct 2026", "22–25 Oct 2026", "30 Sep – 02 Oct 2026", "Jul 2027", "08 Oct 2026 15:00"):
        assert _DATE_CELL.match(text), text
    for text in ("Bar", "Rio", "SaaS", "DCBKK 2026"):
        assert not _DATE_CELL.match(text), text


def test_button_rows_wrap_to_width():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.listing import _wrap_buttons
    labels = ["Mark read", "Mute", "Pin", "Archive", "Unsubscribe", "Open on web"]
    rows = _wrap_buttons(labels, 50)
    assert sum(len(r) for r in rows) == len(labels) and len(rows) == 2
    assert _wrap_buttons(labels, 200) == [list(range(6))]
    assert _wrap_buttons(["A very long button label"], 5) == [[0]]     # never an empty row


def test_room_title_follows_the_app_rule():
    from dc_tui.labels import room_title
    assert room_title({"roomID": "dm_1_940", "type": "dm", "name": "", "displayName": "Peter Moriarty"}) == "Peter Moriarty"
    assert room_title({"roomID": "dm_1_940", "type": "dm", "name": "Matt Graham & Simon Payne"}, "Simon Payne") == "Matt Graham"
    assert room_title({"roomID": "dm_1_940", "type": "dm", "name": "Simon Payne & Vera Nguyenova"}, "Simon Payne") == "Vera Nguyenova"
    assert room_title({"roomID": "dm_1_940", "type": "dm", "name": ""}, "Simon Payne") == "Direct message"
    assert room_title({"roomID": "dm_940_v", "type": "dm", "name": "Direct message dm_940_v"}, "Simon Payne") == "Direct message"
    assert room_title({"roomID": "r2", "roomType": "channel", "roomName": "SaaS"}) == "SaaS"
    assert room_title({"roomID": "g1", "type": "group", "name": "Beatriz, Simon, Alex"}, "Simon Payne") == "Beatriz, Simon, Alex"


def test_say_count_matches_the_web_str_helper():
    from dc_tui.format import say_count, say_count_title
    assert [say_count(n) for n in (0, 1, 5, 10, 11, 250)] == ["zero", "one", "five", "ten", "11", "250"]
    assert say_count_title(5) == "Five" and say_count_title(12) == "12"


def test_locator_dates_follow_the_event_not_the_ticket_copy():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui import locator
    locator._EVENTS.clear()
    locator._EVENTS["bcn"] = {"eventID": "bcn", "startDate": "2027-07-26", "endDate": "2027-07-30", "isDateConfirmed": False}
    locator._EVENTS["mex"] = {"eventID": "mex", "startDate": "2027-04-06", "endDate": "2027-04-09", "isDateConfirmed": True}
    assert locator._dates_for("bcn", "2027-07-26", "2027-07-30") == "Jul 2027"          # unconfirmed → month only
    assert locator._dates_for("mex", "2027-04-05", "2027-04-09") == "06–09 Apr 2027"    # stale ticket copy ignored
    assert locator._dates_for("other", "2026-10-22", "2026-10-25") == "22–25 Oct 2026"
    locator._EVENTS.clear()


def test_profile_fields_strip_editor_html():
    from dc_tui.format import html_to_text
    from dc_tui.profile import profile_lines
    assert html_to_text("<ul><li><p>Osaka</p></li><li><p>Tokyo</p></li></ul>") == "Osaka, Tokyo"
    assert html_to_text("<p>I am building a new version of DC.</p>") == "I am building a new version of DC."
    assert html_to_text('<p><a class="text-link" href="http://x.com">RemoteFirst.com</a></p><p><a href="http://y.com">DynamiteJobs.com</a></p>') == "RemoteFirst.com DynamiteJobs.com"
    assert html_to_text("<ul><li><p>Software &amp; Web</p></li></ul>") == "Software & Web"
    lines = "\n".join(profile_lines({"displayName": "S", "relevantLocations": "<ul><li><p>Osaka</p></li><li><p>Prague</p></li></ul>",
                                     "expertise": "<ul><li><p>SAAS</p></li></ul>"}, width=80))
    assert "<" not in lines and "Osaka, Prague" in lines


def test_search_message_titles_drop_the_reply_quote():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.search import _title
    hit = {"_kind": "messages", "roomName": "International Tax & Finance",
           "body": "▌ Replying to Gert Jan van Hardeveld in International Tax & Finance Thanks, that helps"}
    assert _title(hit) == "Thanks, that helps"
    assert _title({"_kind": "messages", "roomName": "SEO", "body": "▌ Replying to Simon Payne in SEO What works very well"}) == "What works very well"
    assert _title({"_kind": "messages", "roomName": "SEO", "body": "plain text"}) == "plain text"


def test_attachments_say_what_they_are():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.rooms import attachment_label
    assert attachment_label("image", "") == "📷 Image"
    assert attachment_label("video", "clip") == "🎬 Video"
    assert attachment_label("file", "") == "📎 File"
    assert attachment_label("text", '<p>look <img src="x.png"></p>') == "📷 Image"
    assert attachment_label("text", "clip: https://www.youtube.com/watch?v=aqz") == "🎬 Video"
    assert attachment_label("text", "plain words") == ""


def test_attachment_links_come_from_the_api_or_the_html():
    pytest.importorskip("textual", minversion="6.0")
    from dc_tui.rooms import attachment_url
    assert attachment_url({"attachment": {"url": "https://cdn/x.jpg"}}, "") == "https://cdn/x.jpg"
    assert attachment_url({}, '<p><img src="https://cdn/y.png"></p>') == "https://cdn/y.png"
    assert attachment_url({"attachment": {"url": None, "videoStatus": "processing"}}, "") == ""
    raw = "see https://cdn.dynamitecircle.com/videos/9b1/video.mp4 and https://www.youtube.com/watch?v=aqz"
    assert attachment_url({}, raw) == "https://cdn.dynamitecircle.com/videos/9b1/video.mp4"


def test_flags_become_country_codes_under_tmux(monkeypatch):
    from dc_tui.format import flag
    monkeypatch.delenv("DC_TUI_FLAGS", raising=False)
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    assert flag("jp") == "JP"
    monkeypatch.delenv("TMUX")
    assert flag("jp") == "🇯🇵"
    monkeypatch.setenv("TMUX", "x"); monkeypatch.setenv("DC_TUI_FLAGS", "1")
    assert flag("jp") == "🇯🇵"


def test_room_icon_follows_the_apps():
    from dc_tui.labels import room_icon
    assert room_icon({"type": "channel"}) == " #"
    assert room_icon({"type": "group"}) == "👥"
    assert room_icon({"type": "dm"}) == "👤" and room_icon({"roomID": "dm_1_2"}) == "👤"
    assert room_icon({"type": "quick-question"}) == "❓"
    assert room_icon({"type": "group", "eventID": "e1"}) == "📅"           # themed beats type
    assert room_icon({"type": "channel", "sessionID": "s", "eventID": "e"}) == "🎥"   # a call first
    assert room_icon({"roomID": "trip_9", "type": "group"}) == "🛫"
    assert room_icon({"type": "channel", "cityID": "c"}) == "🏢"


def test_disk_cache_is_sealed_with_the_api_key(tmp_path):
    cache = DiskCache(tmp_path, secret="dk_one")
    cache.set(DiskCache.key("profile"), "profile", {"displayName": "Simon Payne"})
    files = list(tmp_path.glob("*.bin"))
    assert files and b"Simon" not in files[0].read_bytes()            # not plain text, not even compressed JSON
    assert DiskCache(tmp_path, secret="dk_one").get(DiskCache.key("profile")).data == {"displayName": "Simon Payne"}
    assert DiskCache(tmp_path, secret="dk_two").get(DiskCache.key("profile")) is None   # another key: a miss
    cache.set(DiskCache.key("profile"), "profile", {"displayName": "Simon Payne"})
    path = next(tmp_path.glob("*.bin"))
    blob = bytearray(path.read_bytes()); blob[-1] ^= 1; path.write_bytes(bytes(blob))
    assert DiskCache(tmp_path, secret="dk_one").get(DiskCache.key("profile")) is None   # tampered: a miss


def test_cache_only_answers_from_the_cache_without_the_network(tmp_path):
    calls = []

    class Fake:
        def trips(self, **kw):
            calls.append(kw)
            return {"items": [{"tripID": "t1"}]}

    data = DataClient(Fake(), cache=DiskCache(tmp_path))
    with data.cache_only():
        assert data.fetch("trips").data is None and not calls           # nothing cached: no request either
    data.fetch("trips")
    with data.cache_only():
        assert data.fetch("trips", force=True).data == {"items": [{"tripID": "t1"}]} and len(calls) == 1


def test_cache_start_never_deletes_files_it_did_not_write(tmp_path):
    (tmp_path / "notes.json").write_text("{}")
    (tmp_path / "manifest.0123456789abcdef.json").write_text("{}")    # even one shaped like a cache name
    DiskCache(tmp_path).clear()
    assert (tmp_path / "notes.json").exists() and (tmp_path / "manifest.0123456789abcdef.json").exists()


def test_a_read_in_flight_during_a_write_is_not_cached(tmp_path):
    holder = {}

    class Client:
        def trips(self, **kw):
            holder["data"].mutate("trip-delete", "t1")          # the delete lands while this read runs
            return {"items": [{"tripID": "t1"}]}

        def trip_delete(self, trip_id):
            return {"deleted": True}

    data = DataClient(Client(), cache=DiskCache(tmp_path))
    holder["data"] = data
    first = data.fetch("trips")
    assert first.data["items"][0]["tripID"] == "t1"
    assert data.cache.get(DiskCache.key("trips")) is None              # the stale answer was not stored


def test_clear_cache_clears_the_api_url_servers_own_cache(tmp_path, monkeypatch):
    import dc_tui
    from dc_tui.cache import DiskCache as DC_
    default, other = DC_(tmp_path / "default"), DC_(tmp_path / "api-x")
    default.set(DC_.key("profile"), "profile", {"a": 1})
    other.set(DC_.key("profile"), "profile", {"b": 2})
    dc_tui.clear_cache(tmp_path / "api-x")
    assert DC_(tmp_path / "api-x").get(DC_.key("profile")) is None
    assert DC_(tmp_path / "default").get(DC_.key("profile")) is not None


def test_trip_form_keeps_the_picked_place_when_the_box_echoes_its_name():
    pytest.importorskip("textual", minversion="6.0")
    from types import SimpleNamespace
    from dc_tui.forms import TripForm
    form = TripForm.__new__(TripForm)
    form.place_id, form.place_name = "p1", "Lisbon"
    TripForm.on_input_changed(form, SimpleNamespace(input=SimpleNamespace(id="place"), value="Lisbon"))
    assert form.place_id == "p1"                                   # typed "Lis", picked "Lisbon": still picked


def test_api_cache_names_never_collide():
    from dc_tui import api_cache_name
    names = {api_cache_name(u) for u in ("https://api-dev.example.com", "https://api.dev.example.com",
                                         "http://localhost:21003", "http://localhost:21004")}
    assert len(names) == 4
    assert api_cache_name("http://localhost:21003/") == api_cache_name("http://localhost:21003")


def test_clean_error_never_shows_markup_or_lines():
    from dc_tui.data import clean_error
    page = "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n<title>Error</title>\n</head>\n<body>\n<pre>Error: 400 undefined: Getting metadata from plugin failed with error: {&quot;error&quot;:&quot;invalid_grant&quot;}</pre>\n</body>\n</html>\n"
    msg = clean_error("http_error: HTTP 500: " + page)
    assert "\n" not in msg and "<" not in msg
    assert "Google credentials" in msg and "HTTP 500" in msg
    plain = clean_error("http_error: HTTP 502: <html><body><h1>Bad</h1>\n<p>gateway &amp; proxy</p></body></html>")
    assert plain == "http_error: HTTP 502: Bad gateway & proxy"
    assert len(clean_error("y" * 400)) == 160
    assert clean_error("") == "request failed"


def test_fetch_error_is_cleaned(tmp_path):
    from dc_tui.data import DataClient
    from dc_tui.cache import DiskCache

    class Broken:
        def profile(self):
            raise RuntimeError("http_error: HTTP 500: <html>\n<pre>boom\nagain</pre></html>")

    f = DataClient(Broken(), cache=DiskCache(tmp_path)).fetch("profile")
    assert f.data is None and f.error == "http_error: HTTP 500: boom again"


def test_clean_error_keeps_plain_angle_brackets_and_write_hint():
    from dc_tui.data import clean_error
    assert clean_error("run: setup --api-key dk_<api-key>") == "run: setup --api-key dk_<api-key>"
    assert "make the change again" in clean_error("HTTP 500: server credentials failed: x", write=True)
    assert "r to retry" in clean_error("HTTP 500: server credentials failed: x")


def test_failed_write_gets_write_hint(tmp_path):
    from dc_tui.data import DataClient
    from dc_tui.cache import DiskCache

    class Broken:
        def event_rsvp(self, *a, **k):
            raise RuntimeError("http_error: HTTP 500: server credentials failed: invalid_grant")

    f = DataClient(Broken(), cache=DiskCache(tmp_path)).mutate("event-rsvp", "e1")
    assert f.error and "make the change again" in f.error


def test_empty_html_error_is_still_an_error(tmp_path):
    from dc_tui.data import DataClient, clean_error
    from dc_tui.cache import DiskCache
    assert clean_error("<html><body></body></html>") == "request failed"

    class Broken:
        def inbox(self):
            raise RuntimeError("<html><body></body></html>")

    f = DataClient(Broken(), cache=DiskCache(tmp_path)).fetch("inbox")
    assert f.data is None and f.error == "request failed"
