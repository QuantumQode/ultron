import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from ultron.features import accountability, brief, catchup, focus, nightly
from ultron.features.items import ItemStore
from ultron.features.triage import EmailStore, Triaged
from ultron.integrations.mail import Email
from ultron.notify import Space
from ultron.state import State

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2026, 11, 20, 9, 0, tzinfo=LONDON)  # a Friday


class FakeNotifier:
    def __init__(self):
        self.sent, self.offers, self.asked = [], [], []

    async def send(self, text, space=Space.BRIEFS):
        self.sent.append(text)

    async def offer(self, text, topic, choices, space=Space.BRIEFS):
        self.offers.append((text, topic, choices))

    async def ask(self, text, topic, space=Space.BRIEFS, placeholder=None):
        self.asked.append(text)


@pytest.fixture
def state():
    s = State(":memory:")
    yield s
    s.close()


def log_row(state, kind, when, summary="x", detail=None):
    """An activity row at a given time (record() always stamps 'now')."""
    state.db.execute(
        "INSERT INTO activity (ts, kind, cause, summary, text, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (
            when.astimezone(UTC).isoformat(),
            kind,
            "test",
            summary,
            None,
            json.dumps(detail) if detail else None,
        ),
    )


def task(state, title, *, touched=None, **kw):
    store = ItemStore(state)
    values = dict(kind="task", details=None, project=None, area="Admin", due=None, question=None)
    item = store.add(title=title, **{**values, **kw})
    if touched is not None:
        state.db.execute(
            "UPDATE items SET updated_at = ?, created_at = ? WHERE id = ?",
            (touched.astimezone(UTC).isoformat(), touched.astimezone(UTC).isoformat(), item.id),
        )
    return store.get(item.id)


# --- away mode ---


def test_a_new_install_is_never_away(state):
    assert catchup.away_for(state, NOW) is None


def test_away_after_three_days_without_a_message_or_tap(state):
    log_row(state, "message_in", NOW - timedelta(days=5))
    assert catchup.away_for(state, NOW).days == 5
    log_row(state, "button", NOW - timedelta(days=2))  # a tap counts as being here
    assert catchup.away_for(state, NOW) is None


async def test_away_skips_checkin_callouts_and_the_paid_nightly_draft(state):
    log_row(state, "message_in", NOW - timedelta(days=4))
    notifier = FakeNotifier()
    assert not await accountability.send_checkin(state, notifier, NOW)
    ItemStore(state).add(
        kind="goal", title="Run a marathon", details=None, project=None, area="Health",
        due=None, question=None,
    )  # fmt: skip
    assert accountability.callouts(state, NOW.date()) == []
    tomorrow = (NOW + timedelta(days=1)).date().isoformat()
    nightly._save(state, nightly.Session(day=tomorrow, sent_at=NOW.isoformat()))
    drafted = []

    async def draft(days):
        drafted.append(days)

    assert not await nightly.nudge(state, notifier, NOW.replace(hour=21, minute=45), draft)
    assert drafted == [] and notifier.asked == []


async def test_back_again_brings_the_checkin_back(state):
    log_row(state, "message_in", NOW - timedelta(days=4))
    log_row(state, "message_in", NOW - timedelta(hours=1))
    assert await accountability.send_checkin(state, FakeNotifier(), NOW)


async def test_away_brief_is_short_and_needs_no_model(state):
    log_row(state, "message_in", NOW - timedelta(days=6))
    ItemStore(state).add(
        kind="schedule", title="Work", details=None, project=None, area="Career", due=None,
        question=None, days="fri", start_time="09:00", end_time="17:00",
    )  # fmt: skip
    mail = Email(1, "<1>", "sam@x.com", "Sam", "Hi", NOW - timedelta(hours=3), "")
    EmailStore(state).save([Triaged(mail, "important", "person", "Asked about Sunday", True)])
    notifier = FakeNotifier()

    def no_llm():
        raise AssertionError("away briefs make no Claude call")

    settings = SimpleNamespace(zone=LONDON, model_fast="m")
    sent = await brief.send_brief(settings, state, notifier, None, no_llm, now=NOW)
    [text] = notifier.sent
    assert sent is not None and notifier.offers == []  # no buttons to go stale
    assert "away 6 days" in text and "/catchup" in text
    assert "Work 09:00–17:00" in text and "👤 Sam: Asked about Sunday" in text
    assert await brief.send_brief(settings, state, notifier, None, no_llm, now=NOW) is None


# --- the catch-up window ---


def test_window_starts_at_the_last_typed_message_not_a_tap(state):
    typed = NOW - timedelta(days=9)
    log_row(state, "message_in", typed)
    log_row(state, "button", NOW - timedelta(hours=12))
    log_row(state, "message_in", NOW - timedelta(seconds=5))  # the /catchup itself
    assert catchup.window_start(state, NOW) == typed


def test_window_stops_at_the_last_catchup_and_two_weeks_back(state):
    log_row(state, "message_in", NOW - timedelta(days=30))
    assert catchup.window_start(state, NOW) == NOW - catchup.LOOKBACK
    catchup.mark_done(state, NOW - timedelta(days=2))
    assert catchup.window_start(state, NOW) == NOW - timedelta(days=2)
    assert catchup.window_start(state, NOW, days=5) == NOW - timedelta(days=5)


# --- cards left with buttons ---


def test_live_cards_are_the_ones_still_showing_buttons(state):
    old = NOW - timedelta(days=2)
    card = {"chat": 7, "message": 1, "buttons": ["✅ Approve", "⏭ Skip"]}
    log_row(state, "message_out", old, "Sent: plan", card)
    log_row(state, "message_out", old, "Sent: tapped", {**card, "message": 2})
    log_row(
        state, "message_out", old, "Changed the buttons", {**card, "message": 2, "buttons": None}
    )
    log_row(state, "message_out", old, "Sent: text", {"chat": 7, "message": 3, "buttons": None})
    log_row(state, "message_out", old, "FAILED Sent: x", {**card, "message": None})
    log_row(
        state, "message_out", NOW - timedelta(minutes=30), "Sent: fresh", {**card, "message": 4}
    )
    assert catchup.live_cards(state.db, NOW) == [(7, 1)]


# --- stale to-dos and the fresh start ---


def test_stale_todos(state):
    long_ago = NOW - timedelta(days=40)
    task(state, "A week overdue", due="2026-11-12")
    task(state, "Just overdue", due="2026-11-18")
    task(state, "Untouched for ages", touched=long_ago)
    task(state, "Untouched but due soon", due="2026-11-25", touched=long_ago)
    task(state, "Fresh")
    task(state, "Roadmap step", stage_id=1, touched=long_ago)
    stale = [i.title for i in catchup.stale_todos(ItemStore(state), NOW)]
    assert stale == ["A week overdue", "Untouched for ages"]


def test_drop_then_undo(state):
    old, keep = task(state, "Old thing", due="2026-11-01"), task(state, "Kept")
    store = ItemStore(state)

    def statuses():
        return [store.get(old.id).status, store.get(keep.id).status]

    assert "Dropped 1" in catchup.drop_stale(state, NOW)
    assert statuses() == ["dropped", "open"]
    assert "1 to-dos are open again" in catchup.undo_drop(state)
    assert statuses() == ["open", "open"]
    assert "0 to-dos" in catchup.undo_drop(state)  # a second Undo does nothing


def test_summary_and_cards(state):
    since = NOW - timedelta(days=5)
    log_row(state, "message_in", since)
    task(state, "Old thing", due="2026-11-01", touched=NOW - timedelta(days=20))
    task(state, "Shift at Oak Centre", due="2026-11-22")
    ItemStore(state).set_status(task(state, "Done meanwhile").id, "done")
    mail = Email(1, "<1>", "hr@acme.com", "Acme HR", "Offer", NOW - timedelta(days=1), "")
    EmailStore(state).save([Triaged(mail, "important", "person", "Sent an offer", True)])
    focus.set_focus(state, ItemStore(state), "health", NOW.date())
    report = catchup.build(state, NOW, since)
    text = catchup.summary_text(report)
    assert text.startswith("🔄 Catch-up · since Sun 15 Nov 09:00 (5 days)")
    assert "Acme HR: Sent an offer" in text
    assert "• Sun 22 Nov: Shift at Oak Centre" in text.split("Coming up")[1]
    assert "• Sun 01 Nov: Old thing" in text.split("Overdue")[1]
    assert "1 ticked off" in text
    focus_text, focus_choices = catchup.focus_card(report)
    assert "still Health" in focus_text and focus_choices[0] == ("focus", "🧭 Balanced")
    drop_text, _ = catchup.drop_card(report)
    assert "Old thing" in drop_text and "Shift at Oak Centre" not in drop_text
    catchup.back_to_default(state, NOW.date())
    assert catchup.focus_card(catchup.build(state, NOW, since)) is None
