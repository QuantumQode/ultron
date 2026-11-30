"""Is now a good moment to restart the bot? Used by `deploy/autodeploy.sh`.

A restart takes the bot down for about 30 seconds. Doing that just as a ritual fires
(morning brief, evening review, ...) could drop or double the message, so automatic
deploys wait until no scheduled job is within `margin` minutes. The times come from the
same settings the bot schedules with, including times changed from suggestion cards.

    python -m ultron.ops.deploy_window              exit 0 = clear, 1 = wait
    python -m ultron.ops.deploy_window --margin 20
On the server: docker exec ultron python -m ultron.ops.deploy_window
"""

import argparse
import sys
from datetime import date, datetime, time, timedelta

from ultron.config import WEEKDAYS, Settings, get_settings
from ultron.features import rituals
from ultron.state import State

DEFAULT_MARGIN = 15  # minutes either side of a scheduled job


def scheduled(settings: Settings, day: date) -> list[tuple[str, datetime]]:
    """The fixed-time jobs that run on `day`, as (label, tz-aware datetime)."""
    zone = settings.zone

    def at(t: time) -> datetime:
        return datetime.combine(day, t, zone)

    nightly = at(settings.nightly_time)
    jobs = [
        ("morning brief", at(settings.morning_brief_time)),
        ("evening review", nightly),
        ("evening nudge", nightly + timedelta(minutes=settings.nightly_nudge_minutes)),
        ("nightly backup", at(settings.backup_time)),
    ]
    if settings.midday_checkin:
        jobs.append(("midday check-in", at(settings.midday_checkin_time)))
    if WEEKDAYS[day.weekday()] == settings.weekly_review_day:
        jobs.append(("weekly review", at(settings.weekly_review_time)))
    return jobs


def blocking(settings: Settings, now: datetime, margin: int = DEFAULT_MARGIN) -> str | None:
    """The job within `margin` minutes of `now` (before or after), or None if clear.
    Looks at yesterday and tomorrow too, so a window that crosses midnight counts."""
    window = timedelta(minutes=margin)
    local = now.astimezone(settings.zone)
    for offset in (-1, 0, 1):
        for label, when in scheduled(settings, local.date() + timedelta(days=offset)):
            if abs(when - local) <= window:
                return f"{label} at {when:%H:%M}"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Exit 0 if now is clear to restart the bot.")
    parser.add_argument("--margin", type=int, default=DEFAULT_MARGIN, help="minutes (default 15)")
    args = parser.parse_args(argv)

    settings = get_settings()
    state = State(settings.db_path)
    try:
        rituals.load(settings, state)  # times changed from suggestion cards
    finally:
        state.close()
    reason = blocking(settings, datetime.now(settings.zone), args.margin)
    if reason:
        print(f"wait: {reason}")
        return 1
    print("clear")
    return 0


if __name__ == "__main__":
    sys.exit(main())
