"""Notifications — every way DC reaches you, in one table: push and email per
kind of activity (grouped like the web app's Notification Settings), the Friday
Locator email, the discussion categories you follow, your alert digests and the
rooms you muted. Enter, Space or a click flips the highlighted switch and saves
it at once."""
from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.coordinate import Coordinate
from textual.widgets import DataTable, Static

from .data import Fetched
from .format import trunc
from .listing import dict_of, items_of, plain
from .labels import room_title
from .screens import DCScreen, WEB_APP
from .widgets import HoverTable

PUSH, EMAIL = 1, 2                     # the two switch columns

#: (category, label, what it covers), grouped and ordered like the web app.
GROUPS: List[Tuple[str, List[Tuple[str, str, str]]]] = [
    ("Chats", [
        ("channel", "Channels", "messages in channels you follow"),
        ("discussion", "Discussions", "replies to discussions you started or commented on"),
        ("followedCategory", "Followed discussion categories", "new discussions in categories you follow"),
        ("activity", "Quick Questions", "replies to quick questions you asked or follow"),
        ("chapterChat", "Chapter chats", "chats of chapters you follow"),
        ("eventChat", "Event chats", "chats of events and meetups you are going to"),
        ("tripChat", "Trip chats", "chats of trips you follow"),
        ("callChat", "Live Call chats", "chats of Live Calls"),
        ("chat", "Group chats", "new replies in your group chats"),
        ("directMessage", "Direct messages", "private messages sent to you"),
    ]),
    ("About you", [
        ("mention", "Mentions", "someone mentions you in a chat or discussion"),
        ("photoTag", "Photo tags", "someone tags you in an event photo"),
        ("reaction", "All reactions", "every reaction in rooms you follow (push only)"),
        ("myReaction", "Reactions to my messages", "only reactions to what you wrote (push only)"),
    ]),
    ("Events & news", [
        ("event", "Events", "reminders and updates about events and tickets"),
        ("announcement", "Announcements", "official DC announcement channels"),
    ]),
    ("Account", [
        ("account", "Account", "account and membership"),
    ]),
]
_KNOWN = {cat for _, rows in GROUPS for cat, _, _ in rows}

LOCATOR_ROWS = (("enabled", "Send me the Friday email", "trips, events and DCers near you, every Friday"),
                ("events", "  New events", ""), ("tickets", "  Tickets DCers bought", ""), ("trips", "  Trips to your cities", ""))


class Switch(NamedTuple):
    on: bool
    command: str
    args: tuple
    kwargs: dict
    label: str


class Row(NamedTuple):
    label: str
    about: str
    push: Optional[Switch] = None
    email: Optional[Switch] = None
    heading: bool = False


class NotificationsScreen(DCScreen):
    SECTION = "notifications"
    TITLE_TEXT = "Notifications"
    HINT = "← → pick Push or Email · Enter or Space switches it · saved at once"
    URL = WEB_APP + "/notifications"
    HAS_DETAIL = False
    AUTO_FOCUS = "#notif-table"

    BINDINGS = [Binding("space", "flip", "Switch", show=True, key_display="Space")]

    DEFAULT_CSS = """
    NotificationsScreen #notif-intro { margin: 0 1 1 1; color: $text-muted; }
    NotificationsScreen #notif-table { height: auto; max-height: 100%; }
    """

    def populate(self) -> None:
        table = HoverTable(id="notif-table", cursor_type="cell", zebra_stripes=False)
        table.add_column("Setting", key="label")
        table.add_column(Text("Push", justify="center"), key="push", width=7)
        table.add_column(Text("Email", justify="center"), key="email", width=7)
        table.add_column("What it covers", key="about")
        self.set_main(Static("How DC reaches you. [b]Enter[/b], [b]Space[/b] or a click switches one on or off; "
                             "it is saved at once.", id="notif-intro"), table)
        self.rows: List[Row] = []
        self._last = (0, PUSH)
        self._moving = False
        self.refresh_data(force=False)

    def refresh_data(self, force: bool = False) -> None:
        self._load(force)

    @work(thread=True, exclusive=True, group="notifications", exit_on_error=False)
    def _load(self, force: bool) -> None:
        data = self.app.data  # type: ignore[attr-defined]

        def fetch(f: bool) -> Dict[str, Fetched]:
            return {"notifications": data.fetch("notifications", force=f),
                    "locator": data.fetch("locator-settings", force=f),
                    "alerts": data.fetch("alerts", force=f),
                    "muted": data.fetch("rooms", "", force=f, filter="muted")}
        self.cached_first(fetch, self._paint_rows, force)
        self.app.call_from_thread(self.app.refresh_status)  # type: ignore[attr-defined]

    # ── building the rows ─────────────────────────────────────────────
    def _paint_rows(self, r: Dict[str, Fetched]) -> None:
        self.rows = build_rows(r)
        errors = [f.error for f in r.values() if getattr(f, "error", None)]
        try:
            intro = self.query_one("#notif-intro", Static)
            table = self.query_one("#notif-table", HoverTable)
        except Exception:  # noqa: BLE001
            return
        if errors:
            intro.update("[$warning]Some settings could not be read: %s[/]" % trunc(errors[0], 80))
        keep = (table.cursor_row, table.cursor_column) if table.row_count else None
        table.clear()
        for i, row in enumerate(self.rows):
            if row.heading:
                table.add_row(Text(row.label, style="bold"), "", "", "", key="h%d" % i)
            else:
                table.add_row(row.label, _cell(row.push), _cell(row.email), Text(row.about, style="dim"), key="r%d" % i)
        if keep and keep[0] < len(self.rows):
            table.move_cursor(row=keep[0], column=keep[1], animate=False)
        else:
            self._goto(self._valid()[:1] or [(0, PUSH)])

    def _valid(self) -> List[Tuple[int, int]]:
        out = []
        for i, row in enumerate(self.rows):
            for col, sw in ((PUSH, row.push), (EMAIL, row.email)):
                if sw is not None:
                    out.append((i, col))
        return out

    def _goto(self, where: List[Tuple[int, int]]) -> None:
        if not where:
            return
        table = self.query_one("#notif-table", HoverTable)
        self._moving = True
        table.move_cursor(row=where[0][0], column=where[0][1], animate=False)
        self._last = where[0]
        self.call_after_refresh(setattr, self, "_moving", False)

    def switch_at(self, row: int, col: int) -> Optional[Switch]:
        if not 0 <= row < len(self.rows):
            return None
        r = self.rows[row]
        return r.push if col == PUSH else r.email if col == EMAIL else None

    # ── the cursor only stops on a switch ─────────────────────────────
    def on_data_table_cell_highlighted(self, event: DataTable.CellHighlighted) -> None:
        if self._moving or not self.rows:
            return
        here = (event.coordinate.row, event.coordinate.column)
        if self.switch_at(*here) is not None:
            self._last = here
            return
        valid = self._valid()
        if not valid:
            return
        forward = here > self._last
        if here[0] == self._last[0] and here[1] != self._last[1]:
            # sideways off the switches: stay put (or reach the row's other switch)
            same = [v for v in valid if v[0] == here[0]]
            target = [min(same, key=lambda v: abs(v[1] - here[1]))] if same else [self._last]
        else:
            col = self._last[1] if here[1] in (PUSH, EMAIL) else self._last[1]
            rows = [v for v in valid if v[1] == col] or valid
            ahead = [v for v in rows if (v[0] > here[0] if forward else v[0] < here[0])]
            pick = (ahead[0] if forward else ahead[-1]) if ahead else self._last
            if pick[1] != col:
                pick = next((v for v in valid if v[0] == pick[0] and v[1] == col), pick)
            target = [pick]
        self._goto(target)

    # ── switching ─────────────────────────────────────────────────────
    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        event.stop()
        self._flip(event.coordinate.row, event.coordinate.column)

    def action_flip(self) -> None:
        table = self.query_one("#notif-table", HoverTable)
        self._flip(table.cursor_row, table.cursor_column)

    def _flip(self, row: int, col: int) -> None:
        sw = self.switch_at(row, col)
        if sw is None:
            return
        table = self.query_one("#notif-table", HoverTable)
        try:
            table.update_cell_at(Coordinate(row, col), Text("saving", style="italic yellow", justify="center"))
        except Exception:  # noqa: BLE001
            pass
        self._save(sw)

    @work(thread=True, group="notif-save", exit_on_error=False)
    def _save(self, sw: Switch) -> None:
        done = self.app.data.mutate(sw.command, *sw.args, **sw.kwargs)  # type: ignore[attr-defined]
        self.app.call_from_thread(self._saved, done, sw)

    def _saved(self, done: Fetched, sw: Switch) -> None:
        if done.error:
            self.notify(done.error, title="Couldn't save: %s" % sw.label, severity="warning", timeout=6)
        else:
            self.notify("%s: %s" % (sw.label, "off" if sw.on else "on"), timeout=2)
        self._load(False)                       # the save dropped those cache entries: re-read them


def _cell(sw: Optional[Switch]) -> Text:
    if sw is None:
        return Text("–", style="dim", justify="center")
    return Text("● on", style="bold green", justify="center") if sw.on else Text("○ off", style="dim", justify="center")


def _category_switch(name: str, label: str, chans: Dict[str, Any], chan: str) -> Optional[Switch]:
    if not isinstance(chans, dict) or chans.get(chan) is None:
        return None                            # reactions have no email: the API sends null
    on = bool(chans[chan])
    return Switch(on, "notifications-update", ({"categories": {name: {chan: not on}}},), {}, "%s %s" % (label, chan))


def build_rows(r: Dict[str, Fetched]) -> List[Row]:
    """Every switch the Member API exposes, as table rows (pure: easy to test)."""
    rows: List[Row] = []
    n = dict_of(r.get("notifications")).get("notifications")
    n = n if isinstance(n, dict) else {}
    cats = n.get("categories") if isinstance(n.get("categories"), dict) else {}
    for heading, members in GROUPS:
        group = [(cat, label, about) for cat, label, about in members if cat in cats]
        if heading == "Account":                 # categories added to the API later land here, never hidden
            group += [(cat, _words(cat), "") for cat in sorted(cats) if cat not in _KNOWN]
        if not group:
            continue
        rows.append(Row(heading, "", heading=True))
        for cat, label, about in group:
            chans = cats.get(cat) or {}
            rows.append(Row(label, about, _category_switch(cat, label, chans, "push"), _category_switch(cat, label, chans, "email")))

    loc = dict_of(r.get("locator")).get("locatorSettings")
    loc = loc if isinstance(loc, dict) else {}
    if loc:
        rows.append(Row("Friday Locator email", "", heading=True))
        for key, label, about in LOCATOR_ROWS:
            if key in loc:
                on = bool(loc.get(key))
                rows.append(Row(label, about, None, Switch(on, "locator-settings-update", ({key: not on},), {},
                                                            "Friday email: " + label.strip().lower())))

    follows = n.get("categoryFollows") if isinstance(n.get("categoryFollows"), list) else []
    follows = [c for c in follows if isinstance(c, dict) and c.get("categoryID") is not None]
    if follows:
        rows.append(Row("Discussion categories you follow", "", heading=True))
        for c in follows:
            cid = str(c.get("categoryID"))
            label = str(c.get("name") or c.get("categoryName") or "Category %s" % cid)
            sw = {chan: Switch(bool(c.get(chan)), "notifications-update",
                               ({"categoryFollows": {cid: {chan: not bool(c.get(chan))}}},), {}, "%s %s" % (label, chan))
                  for chan in ("push", "email") if c.get(chan) is not None}
            rows.append(Row(label, "new discussions in this category", sw.get("push"), sw.get("email")))

    alerts = [a for a in (dict_of(r.get("alerts")).get("alerts") or (items_of(r["alerts"]) if r.get("alerts") is not None else []))
              if isinstance(a, dict) and a.get("active", True) and a.get("alertID")]
    if alerts:
        rows.append(Row("Alert digests", "", heading=True))
        for a in alerts:
            name = str(a.get("name") or "Alert")
            about = trunc(plain(a.get("description")), 50)
            for key, kw, when in (("notifyDaily", "notify_daily", "daily"), ("notifyWeekly", "notify_weekly", "weekly")):
                on = bool(a.get(key))
                rows.append(Row("%s · %s" % (name, when), about if when == "daily" else "", None,
                                Switch(on, "alerts-update", (a.get("alertID"),), {kw: not on}, "%s %s digest" % (name, when))))

    muted = [m for m in (items_of(r["muted"]) if r.get("muted") is not None else []) if isinstance(m, dict) and m.get("roomID")]
    rows.append(Row("Muted rooms", "", heading=True))
    if muted:
        for m in muted:
            title = room_title(m)
            rows.append(Row(title, "muted: no push for this room · switch on to unmute",
                            Switch(False, "room-unmute", (m.get("roomID"),), {}, title), None))
    else:
        rows.append(Row("no muted rooms", "mute a room from its Inbox detail"))
    return rows


def _words(key: str) -> str:
    import re as _re
    return _re.sub(r"([a-z])([A-Z])", r"\1 \2", key).capitalize()
