"""Me — your profile, membership and billing, interests and calendar feed.
Notification settings (push, email, the Friday Locator email, alert digests,
muted rooms) have their own tab next to this one: notifications.py."""
from __future__ import annotations

from typing import Any, Dict, List

from textual import work
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, Static

from .data import Fetched
from .format import flag, fmt_date, guard_flags, plural, trunc
from .profile import profile_lines
from .listing import dict_of, esc, items_of, plain
from .screens import DCScreen, WEB_APP
from .widgets import Panel

COMMANDS = ("profile", "membership", "interests", "calendar")


class MeScreen(DCScreen):
    CARDS = True
    SECTION = "me"
    TITLE_TEXT = "Me"
    HINT = "r refresh · o open your profile on the web"
    URL = WEB_APP + "/profile"
    HAS_DETAIL = False

    DEFAULT_CSS = """
    MeScreen #me-actions { height: 1; margin: 0 0 1 0; }
    MeScreen #me-actions Button { height: 1; min-width: 0; border: none; padding: 0 1; margin: 0 1 0 0;
                                  background: $panel; color: $text; text-style: none; }
    MeScreen #me-actions Button:hover, MeScreen #me-actions Button:focus {
        background: $block-cursor-background; color: $block-cursor-foreground; border: none; }
    """

    def populate(self) -> None:
        self.set_main(Horizontal(Button("Refresh", id="me-refresh"), Button("Open profile on web", id="me-open"), id="me-actions"),
                      Panel("Profile", id="me-profile"), Panel("Membership", id="me-membership"),
                      Panel("Interests", id="me-interests"), Panel("Calendar feed", id="me-calendar"))
        self.refresh_data(force=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "me-refresh":
            event.button.label = "Refreshing…"           # visible on every layout, unlike a card subtitle
            event.button.disabled = True
            self._refreshing = True
            self.refresh_data(force=True)
        elif event.button.id == "me-open":
            self.app.action_open_in_browser()  # type: ignore[attr-defined]

    def refresh_data(self, force: bool = False) -> None:
        for panel in self.query(Panel):
            panel.set_loading()
        self._load(force)

    @work(thread=True, exclusive=True, group="me", exit_on_error=False)
    def _load(self, force: bool) -> None:
        data = self.app.data  # type: ignore[attr-defined]
        self.cached_first(lambda f: {cmd: data.fetch(cmd, force=f) for cmd in COMMANDS}, self._render_all, force)
        self.app.call_from_thread(self.app.refresh_status)  # type: ignore[attr-defined]
        if force:
            self.app.call_from_thread(self._refreshed)

    def _refreshed(self) -> None:
        if not getattr(self, "_refreshing", False):
            return
        self._refreshing = False
        try:
            button = self.query_one("#me-refresh", Button)
            button.label = "Refresh"
            button.disabled = False
        except Exception:  # noqa: BLE001
            pass
        self.notify("Profile and settings refreshed", timeout=3)

    def _render_all(self, r: Dict[str, Fetched]) -> None:
        self._paint("me-profile", *self._profile(r["profile"]))
        self._paint("me-membership", *self._membership(r["membership"]))
        self._paint("me-interests", *self._interests(r["interests"]))
        self._paint("me-calendar", *self._calendar(r["calendar"]))

    def _paint(self, pid: str, lines: List[Any], subtitle: str, fetched: Fetched = None) -> None:
        """`lines` are markup strings, or (markup, target) rows — a target makes the
        row pickable (the settings toggles)."""
        try:
            panel = self.query_one("#%s" % pid, Panel)
        except Exception:  # noqa: BLE001
            return
        panel.set_rows([ln if isinstance(ln, tuple) else (ln, None) for ln in lines], subtitle=subtitle)

    # ── toggles: Enter / click flips one setting, saves it, re-reads it ──
    def on_option_list_option_selected(self, event) -> None:
        card = event.option_list.parent
        target = card.target() if isinstance(card, Panel) else None
        if not (isinstance(target, tuple) and target and target[0] == "toggle"):
            return
        event.stop()
        _, command, fields, label = target
        self._save_toggle(command, fields, label)

    @work(thread=True, group="me-toggle", exit_on_error=False)
    def _save_toggle(self, command: str, fields: dict, label: str) -> None:
        done = self.app.data.mutate(command, fields)  # type: ignore[attr-defined]
        self.app.call_from_thread(self._toggle_saved, done, label)

    def _toggle_saved(self, done: Fetched, label: str) -> None:
        if done.error:
            self.notify(done.error, title="Couldn't save %s" % label, severity="warning", timeout=6)
        else:
            self.notify("Saved: %s" % label, timeout=2)
        self._load(False)                    # the update dropped those cache entries: re-read them

    # ── renderers ─────────────────────────────────────────────────────
    @staticmethod
    def _flag(f: Fetched, base: str) -> str:
        if f.error:
            return "%s · ⚠ %s" % (base, trunc(f.error, 30))
        return base + (" · stale" if f.stale else "")

    def _profile(self, f: Fetched):
        p = dict_of(f)
        chapter = p.get("chapter") if isinstance(p.get("chapter"), dict) else {}
        lines = profile_lines(p, width=max(40, self.main_pane().size.width - 8))
        return lines, guard_flags(self._flag(f, esc(("%s %s" % (flag(chapter.get("countryCode")), chapter.get("cityName") or "")).strip())))

    def _membership(self, f: Fetched):
        m = dict_of(f).get("membership")
        m = m if isinstance(m, dict) else {}
        role = m.get("role") if isinstance(m.get("role"), dict) else {}
        billing = m.get("billing") if isinstance(m.get("billing"), dict) else {}
        dcb = m.get("dcBlack") if isinstance(m.get("dcBlack"), dict) else {}
        trial = m.get("trial") if isinstance(m.get("trial"), dict) else {}
        lines = ["[b]%s[/b]%s  [dim]since %s[/dim]" % (esc(role.get("label") or ""), "  · [b]DC BLACK[/b]" if dcb.get("isMember") else "",
                                                     fmt_date(m.get("joinedDate")))]
        if trial.get("isOnTrial"):
            lines.append("trial: %s days left" % trial.get("daysLeft"))
        if billing.get("planName") or billing.get("amountFormatted"):
            lines.append("%s %s [dim]%s[/dim]" % (esc(billing.get("planName") or ""), esc(billing.get("amountFormatted") or ""),
                                                  esc(billing.get("frequency") or billing.get("interval") or "")))
        if billing.get("nextBillingDate") or billing.get("currentPeriodEnd"):
            lines.append("[dim]renews %s (%s)[/dim]" % (fmt_date(billing.get("nextBillingDate") or billing.get("currentPeriodEnd")),
                                                     plural(int(billing.get("daysTillRenewal") or 0), "day")))
        status = billing.get("status") or ("active" if m.get("isActive") else
                                            "team" if (m.get("isStaff") or m.get("isAdmin")) else "inactive")
        return lines, self._flag(f, esc(str(status)))

    def _interests(self, f: Fetched):
        raw = dict_of(f).get("tags") or {}                # {slug: {name, subscribed, …}}
        tags = [dict(t, name=t.get("name") or slug) for slug, t in raw.items() if isinstance(t, dict)] if isinstance(raw, dict) else []
        on = sorted((t["name"] for t in tags if t.get("subscribed")), key=lambda name: str(name).lower())
        lines = [esc(", ".join(str(x) for x in on if x)) if on else "[dim]no interests subscribed[/dim]"]
        return lines, self._flag(f, "%d of %d" % (len(on), len(tags)))

    def _calendar(self, f: Fetched):
        cal = dict_of(f).get("calendar")
        cal = cal if isinstance(cal, dict) else {}
        feed = cal.get("feed") if isinstance(cal.get("feed"), dict) else {}
        toggles = cal.get("toggles") if isinstance(cal.get("toggles"), dict) else {}
        on = [k for k, v in toggles.items() if v]
        lines: List[Any] = []
        if feed.get("webcalURL") or feed.get("httpsURL"):
            lines.append("[dim]feed:[/dim] %s" % esc(feed.get("webcalURL") or feed.get("httpsURL")))
        for key, value in toggles.items():
            label = _toggle_label(key)
            lines.append((_toggle_row(bool(value), label.capitalize()),
                          ("toggle", "calendar-update", {key: not value}, "calendar: " + label)))
        return lines, self._flag(f, "%d of %d included" % (len(on), len(toggles)))

def _toggle_row(on: bool, label: str, extra: str = "") -> str:
    """● on / ○ off, then the setting's name."""
    mark = "[$success]●[/]" if on else "[dim]○[/dim]"
    return "%s %s%s" % (mark, esc(label), ("  [dim]%s[/dim]" % esc(extra)) if extra else "")


def _toggle_label(key: str) -> str:
    """`includeMyTickets` → "my tickets"."""
    import re as _re
    words = _re.sub(r"([a-z])([A-Z])", r"\1 \2", str(key).replace("include", "", 1)).strip()
    return words.lower() or str(key)
