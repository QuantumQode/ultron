"""`python -m ultron.load_roadmap FILE.json [--check]`: save a roadmap (roadmap.py).

Safe to run again: steps already there keep their ticks and the owner's wording; only
notes and links are refreshed, and anything new is added. `--check` only prints what the
file holds. The 🗂 Board shows it after the next sync (or `/sync` in Telegram).

`python -m ultron.load_roadmap --retire PROJECT`: finish a roadmap after a change of goal
(roadmap.retire), so a new one can take its place. Only one roadmap is active at a time.
"""

import json
import sys
from pathlib import Path

from pydantic import ValidationError

from ultron.config import get_settings
from ultron.errors import UserFacingError
from ultron.features.roadmap import RoadmapIn, RoadmapStore, load, retire
from ultron.ops import activity
from ultron.state import State


def summary(data: RoadmapIn) -> list[str]:
    lines = [
        f"{data.title} · {data.goal}" + (f" · {data.target}" if data.target else ""),
        f"Starts {data.starts:%a %d %b %Y}: {data.daily_minutes} min a day, "
        f"{data.short_minutes} min on days with under {data.short_below} min free",
    ]
    for p in data.phases:
        steps = sum(len(s.steps) for s in p.stages)
        lines.append(
            f"  Phase {p.phase} — {p.title} ({p.span}, {p.starts:%d %b %Y}–{p.ends:%d %b %Y}): "
            f"{len(p.stages)} stage(s), {steps} step(s)"
        )
    for h in data.habits:
        start = f" from {h.starts:%d %b %Y}" if h.starts else ""
        lines.append(f"  Habit: {h.title} ({h.days or 'every day'}{start})")
    return lines


USAGE = (
    "Usage: python -m ultron.load_roadmap FILE.json [--check]\n"
    "       python -m ultron.load_roadmap --retire PROJECT"
)


def open_state() -> State:
    try:
        settings = get_settings()
    except ValidationError as exc:
        missing = ", ".join(str(err["loc"][0]).upper() for err in exc.errors())
        sys.exit(f"Fix these settings in .env first: {missing}")
    state = State(settings.db_path)
    activity.attach(state.db, settings.secret_values())
    return state


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args[:1] == ["--retire"]:
        if len(args) != 2:
            sys.exit(USAGE)
        state = open_state()
        try:
            done = retire(state, args[1])
        except UserFacingError as exc:
            sys.exit(f"❌ {exc}")
        finally:
            state.close()
        print(
            f"✅ Retired {done.roadmap.title}: {done.steps_dropped} open step(s) and "
            f"{done.habits_dropped} habit(s) dropped; done steps stay in your history. "
            "Load the new roadmap next, then send /sync in Telegram."
        )
        return
    check = "--check" in args
    files = [a for a in args if a != "--check"]
    if len(files) != 1:
        sys.exit(USAGE)
    try:
        data = RoadmapIn.model_validate(json.loads(Path(files[0]).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        sys.exit(f"❌ Can't read {files[0]}: {exc}")
    print("\n".join(summary(data)))
    if check:
        return
    state = open_state()
    try:
        result = load(state, data)
        active = RoadmapStore(state).active()
    finally:
        state.close()
    print(
        f"✅ Saved: {result.steps_added} new step(s), {result.steps_kept} already there, "
        f"{result.habits_added} new habit(s). Send /sync in Telegram to see it on the Board."
    )
    if active is not None and active.project != data.project:
        print(
            f"⚠️ {active.title} is still the active roadmap, so this one won't show yet. "
            f'Retire it first: python -m ultron.load_roadmap --retire "{active.project}"'
        )


if __name__ == "__main__":
    main()
