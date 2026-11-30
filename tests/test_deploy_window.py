from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from conftest import make_settings

from ultron.features import rituals
from ultron.ops import deploy_window
from ultron.ops.deploy_window import blocking
from ultron.state import State

LONDON = ZoneInfo("Europe/London")
MONDAY = date(2026, 11, 30)
TIMES = dict(
    morning_brief_time=time(8, 0),
    nightly_time=time(20, 0),
    nightly_nudge_minutes=30,
    midday_checkin_time=time(12, 30),
    weekly_review_day="sun",
    weekly_review_time=time(18, 0),
    backup_time=time(0, 5),
)


def at(days: int, hh: int, mm: int) -> datetime:
    """`days` after Monday 30 Nov 2026 (6 = Sunday), at hh:mm London time."""
    return datetime.combine(MONDAY + timedelta(days=days), time(hh, mm), LONDON)


def test_clear_away_from_every_job():
    assert blocking(make_settings(**TIMES), at(0, 10, 0)) is None


def test_blocked_either_side_of_a_ritual():
    settings = make_settings(**TIMES)
    assert blocking(settings, at(0, 7, 45)) == "morning brief at 08:00"
    assert blocking(settings, at(0, 8, 15)) == "morning brief at 08:00"
    assert blocking(settings, at(0, 8, 16)) is None
    assert blocking(settings, at(0, 12, 40)) == "midday check-in at 12:30"


def test_evening_nudge_follows_the_review():
    assert blocking(make_settings(**TIMES), at(0, 20, 35)) == "evening nudge at 20:30"


def test_margin_is_an_argument():
    settings = make_settings(**TIMES)
    assert blocking(settings, at(0, 7, 30), margin=30) == "morning brief at 08:00"
    assert blocking(settings, at(0, 7, 55), margin=0) is None


def test_window_crosses_midnight():
    # The 00:05 backup blocks 23:55 the night before
    assert blocking(make_settings(**TIMES), at(0, 23, 55)) == "nightly backup at 00:05"


def test_weekly_review_only_on_its_day():
    settings = make_settings(**TIMES)
    assert blocking(settings, at(0, 18, 0)) is None  # Monday
    assert blocking(settings, at(6, 18, 0)) == "weekly review at 18:00"  # Sunday


def test_checkin_turned_off_does_not_block():
    settings = make_settings(**TIMES, midday_checkin=False)
    assert blocking(settings, at(0, 12, 30)) is None


def test_main_uses_times_changed_from_cards(tmp_path, monkeypatch, capsys):
    db = tmp_path / "ultron.db"
    settings = make_settings(**TIMES, db_path=db)
    state = State(db)
    rituals.set_time(settings, state, "morning_brief", "10:00")
    state.close()
    fresh = make_settings(**TIMES, db_path=db)  # what a new process reads from .env
    monkeypatch.setattr(deploy_window, "get_settings", lambda: fresh)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(0, 10, 5)

    monkeypatch.setattr(deploy_window, "datetime", Fixed)
    assert deploy_window.main([]) == 1
    assert "morning brief at 10:00" in capsys.readouterr().out
