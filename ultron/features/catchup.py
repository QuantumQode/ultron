"""Catching up after time away, and going quiet while the owner is away.

Away mode: after AWAY_AFTER with no message or tap from the owner, the scheduled pushes
that only make sense when someone's reading (goal call-outs, the midday check-in, the
nightly auto-drafted plan) are skipped, and the morning brief shrinks to the fixed parts
of the day plus a pointer to /catchup. Any message or tap ends it.

/catchup: one summary of what happened since the owner was last here (built from the
database and the activity log, no Claude call), buttons cleared from the cards that went
unanswered meanwhile, then a fresh start offered as cards: go back to the default focus,
drop the stale to-dos (with Undo), plan today. Nothing changes until the owner taps.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from ultron.features import focus, roadmap
from ultron.features.email_report import ICONS, who
from ultron.features.items import Item, ItemStore
from ultron.features.triage import EmailStore, StoredEmail
from ultron.ops import activity
from ultron.state import State

AWAY_AFTER = timedelta(days=3)
LOOKBACK = timedelta(days=14)  # the furthest back a catch-up reaches
CARDS_KEPT = timedelta(hours=2)  # cards this fresh keep their buttons
OVERDUE_STALE = timedelta(days=7)
UNTOUCHED_STALE = timedelta(days=30)
UPCOMING = timedelta(days=7)
SHOWN = 8  # longest list shown in the summary before "and N more"

TOPIC = "catchup"
KEY_LAST = "catchup.last"  # when /catchup last ran (ISO, UTC)
KEY_DROPPED = "catchup.dropped"  # JSON ids dropped by the last fresh start, for Undo

PRESENCE = ("message_in", "button")


# --- presence and away mode ---


def last_seen(db: sqlite3.Connection, before: datetime, kinds=PRESENCE) -> datetime | None:
    """When the owner last wrote or tapped (of `kinds`) before `before`."""
    found = activity.entries(db, end=before, kinds=kinds, limit=1)
    return found[-1].ts if found else None


def away_for(state: State, now: datetime) -> timedelta | None:
    """How long the owner has been away, if it's AWAY_AFTER or more. None when they've
    been here recently, or there's no history yet (a new install isn't "away")."""
    seen = last_seen(state.db, now)
    if seen is None or now - seen < AWAY_AFTER:
        return None
    return now - seen


def is_away(state: State, now: datetime) -> bool:
    return away_for(state, now) is not None


def away_brief(day: date, away: timedelta, fixed: list[str], emails: list[StoredEmail]) -> str:
    """The short morning brief while the owner is away."""
    lines = [
        f"☀️ Good morning · {day:%a %d %b}",
        f"You've been away {away.days} days, so I'm keeping it short. "
        "Send /catchup when you're back.",
    ]
    if fixed:
        lines += ["", " · ".join(fixed)]
    if emails:
        lines += ["", "📧 Since last night:"]
        lines += [
            f"{ICONS.get(e.reason or '', '📧')} {who(e)}: {e.summary or e.subject}"
            for e in emails[:5]
        ]
    return "\n".join(lines)


# --- what happened ---


@dataclass
class CatchUp:
    since: datetime
    now: datetime
    emails: list[StoredEmail] = field(default_factory=list)  # important ones
    added: list[Item] = field(default_factory=list)  # new to-dos, still open
    ticked: int = 0  # items ticked off meanwhile
    overdue: list[Item] = field(default_factory=list)
    upcoming: list[Item] = field(default_factory=list)  # due in the next week
    behind: list[str] = field(default_factory=list)  # roadmap stages past their date
    cards: list[tuple[int, int]] = field(default_factory=list)  # (chat, message) to clear
    stale: list[Item] = field(default_factory=list)  # offered for dropping
    focus_label: str = focus.DEFAULT
    default_focus: bool = True

    @property
    def days(self) -> int:
        return max(1, round((self.now - self.since) / timedelta(days=1)))


def window_start(state: State, now: datetime, days: int | None = None) -> datetime:
    """Where a catch-up starts: `days` back if given; else the owner's last typed message
    (taps alone don't count as being back), but not before the last catch-up, and never
    more than LOOKBACK ago. The /catchup message itself is excluded."""
    floor = now - LOOKBACK
    if days:
        return max(now - timedelta(days=days), floor)
    typed = last_seen(state.db, now - timedelta(minutes=1), kinds=("message_in",))
    last = state.get(KEY_LAST)
    candidates = [t for t in (typed, datetime.fromisoformat(last) if last else None) if t]
    start = max(candidates) if candidates else now - AWAY_AFTER
    return max(start, floor).astimezone(now.tzinfo)


def live_cards(db: sqlite3.Connection, now: datetime) -> list[tuple[int, int]]:
    """Messages from the last LOOKBACK whose buttons are still showing (their latest
    send/edit had buttons), except the last CARDS_KEPT's: those may still be in use."""
    rows = activity.entries(db, start=now - LOOKBACK, kinds=["message_out"], limit=10_000)
    latest: dict[tuple[int, int], tuple[datetime, bool]] = {}
    for r in rows:
        if r.summary.startswith("FAILED") or not r.detail:
            continue
        try:
            d = json.loads(r.detail)
            key = (int(d["chat"]), int(d["message"]))
        except (ValueError, KeyError, TypeError):
            continue
        sent = latest.get(key, (r.ts, False))[0]
        latest[key] = (sent, bool(d.get("buttons")) and not r.summary.startswith("Deleted"))
    return [k for k, (sent, live) in latest.items() if live and now - sent >= CARDS_KEPT]


def _after(stamp: str | None, moment: datetime) -> bool:
    return bool(stamp) and datetime.fromisoformat(stamp) >= moment


def stale_todos(store: ItemStore, now: datetime) -> list[Item]:
    """Open to-dos that look abandoned: a week or more overdue, or untouched for a month.
    Roadmap steps are left alone (the roadmap has its own call-outs)."""
    today = now.date()
    late = (today - OVERDUE_STALE).isoformat()
    untouched = now - UNTOUCHED_STALE
    return [
        i
        for i in store.all()
        if i.kind == "task"
        and i.status == "open"
        and not i.is_step
        and (
            (i.due and i.due <= late)
            or (not (i.due and i.due >= today.isoformat()) and not _after(i.updated_at, untouched))
        )
    ]


def build(state: State, now: datetime, since: datetime) -> CatchUp:
    store = ItemStore(state)
    today = now.date()
    since_utc = since.astimezone(UTC)
    items = store.all()
    open_tasks = [i for i in items if i.kind == "task" and i.status == "open"]
    report = CatchUp(since=since, now=now)
    report.emails = [e for e in EmailStore(state).since(since) if e.category == "important"]
    report.added = [i for i in open_tasks if _after(i.created_at, since_utc)]
    report.ticked = sum(1 for i in items if i.status == "done" and _after(i.done_at, since_utc))
    report.overdue = sorted(
        (i for i in open_tasks if not i.is_step and i.due and i.due < today.isoformat()),
        key=lambda i: i.due or "",
    )
    week = (today + UPCOMING).isoformat()
    report.upcoming = sorted(
        (
            i
            for i in items
            if i.status == "open"
            and i.kind in ("task", "schedule")
            and i.due
            and today.isoformat() <= i.due <= week
        ),
        key=lambda i: (i.due or "", i.start_time or ""),
    )
    v = roadmap.view(state, today)
    if v:
        report.behind = [
            f"{s.title} (due {s.due:%a %d %b}, {len(left)} left)"
            for s, left in roadmap.overdue_stages(v, today)
        ]
    report.cards = live_cards(state.db, now)
    report.stale = stale_todos(store, now)
    current = focus.current(state)
    report.focus_label = current.label
    report.default_focus = list(current.blend) == [focus.DEFAULT] and not current.until
    return report


def _one(i: Item, with_due: bool) -> str:
    if with_due and i.due:
        when = f"{date.fromisoformat(i.due):%a %d %b}"
        if i.start_time:
            when += f" {i.start_time}"
        return f"• {when}: {i.title}"
    return f"• {i.title}"


def _titles(items: list[Item], *, with_due: bool = False) -> list[str]:
    lines = [_one(i, with_due) for i in items[:SHOWN]]
    if len(items) > SHOWN:
        lines.append(f"  …and {len(items) - SHOWN} more")
    return lines


def summary_text(r: CatchUp) -> str:
    lines = [f"🔄 Catch-up · since {r.since:%a %d %b %H:%M} ({r.days} days)"]
    if r.emails:
        lines += ["", f"📧 Important email ({len(r.emails)}):"]
        lines += [
            f"{ICONS.get(e.reason or '', '📧')} {e.sent_at.astimezone(r.now.tzinfo):%d %b} "
            f"{who(e)}: {e.summary or e.subject}"
            for e in r.emails[:SHOWN]
        ]
        if len(r.emails) > SHOWN:
            lines.append(f"  …and {len(r.emails) - SHOWN} more (/inbox has the last day)")
    if r.upcoming:
        lines += ["", "📅 Coming up this week:"] + _titles(r.upcoming, with_due=True)
    if r.overdue:
        lines += ["", f"⚠️ Overdue ({len(r.overdue)}):"] + _titles(r.overdue, with_due=True)
    if r.behind:
        lines += ["", "🚀 Roadmap behind:"] + [f"• {b}" for b in r.behind]
    if r.added:
        lines += ["", f"➕ New to-dos ({len(r.added)}):"] + _titles(r.added)
    done = f"{r.ticked} ticked off" if r.ticked else "nothing ticked off"
    lines += ["", f"✅ Meanwhile: {done}."]
    if r.cards:
        lines.append(
            f"🧹 Cleared the buttons from {len(r.cards)} old cards, so nothing stale gets tapped."
        )
    return "\n".join(lines)


# --- the fresh start ---


def focus_card(r: CatchUp) -> tuple[str, list[tuple[str, str]]] | None:
    if r.default_focus:
        return None
    return (
        f"🧭 Your focus is still {r.focus_label}. Back to {focus.DEFAULT}? "
        "(Or set another with /focus.)",
        [("focus", f"🧭 {focus.DEFAULT}"), ("keep_focus", "Keep")],
    )


def drop_card(r: CatchUp) -> tuple[str, list[tuple[str, str]]] | None:
    if not r.stale:
        return None
    lines = [
        f"🗑 {len(r.stale)} to-dos look stale (a week overdue, or untouched for a month):",
        *(_one(i, True) for i in r.stale),  # every one: the owner decides on all of them
    ]
    lines += [
        "",
        "Drop them all? You can Undo, and any one comes back by unticking it in 📓 Log.",
    ]
    return "\n".join(lines), [("drop", f"🗑 Drop {len(r.stale)}"), ("keep_todos", "Keep all")]


PLAN_CARD = (
    "📝 Then a plan for today and tomorrow?",
    [("plan", "📝 Plan"), ("no_plan", "Not now")],
)


def mark_done(state: State, now: datetime) -> None:
    state.set(KEY_LAST, now.astimezone(UTC).isoformat())


def back_to_default(state: State, today: date) -> str:
    new = focus.set_focus(state, ItemStore(state), focus.DEFAULT, today)
    return f"Focus set: {new.label}. I'll plan with this from now on."


def drop_stale(state: State, now: datetime) -> str:
    """Drop what's stale now (recomputed, so anything touched since the card stays)."""
    store = ItemStore(state)
    stale = stale_todos(store, now)
    for i in stale:
        store.set_status(i.id, "dropped")
    state.set(KEY_DROPPED, json.dumps([i.id for i in stale]))
    return f"Dropped {len(stale)} to-dos. They're in 📓 Log if you want one back."


def undo_drop(state: State) -> str:
    store = ItemStore(state)
    ids = json.loads(state.get(KEY_DROPPED) or "[]")
    back = 0
    for item_id in ids:
        item = store.get(item_id)
        if item is not None and item.status == "dropped":
            store.set_status(item_id, "open")
            back += 1
    state.set(KEY_DROPPED, "[]")
    return f"Undone: {back} to-dos are open again."
