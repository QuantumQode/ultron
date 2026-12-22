"""Turn core reports into Telegram message text (plain text, no markup to escape)."""

from datetime import datetime
from zoneinfo import ZoneInfo

from ultron.features.email_report import ICONS, InboxDigest, who
from ultron.notify import Space
from ultron.ops.status import StatusReport, UsageReport

# Every command, grouped for /help. The same list fills Telegram's / menu (set on startup).
COMMAND_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "📅 Your day",
        (
            ("brief", "This morning's brief now (it also comes by itself)"),
            ("plan", "Draft a two-day plan (/plan today … for one day)"),
            ("replan", "Reshuffle the rest of today, e.g. /replan meeting overran"),
            ("review", "Today's evening review now (it also starts by itself)"),
            ("weekly", "This week's review now (it also comes on Sunday)"),
            ("easy", "No call-outs or check-ins for the rest of today"),
        ),
    ),
    (
        "🔄 Catching up",
        (
            ("catchup", "What happened while you were away, then a fresh start"),
            ("sync", "Check email, sort new notes and update the Board now"),
            ("inbox", "Summary of the last 24 hours of email"),
        ),
    ),
    (
        "🧭 Settings",
        (
            ("focus", "Show or change your focus, e.g. /focus health 2w"),
            ("schedule", "Set up or redo your fixed schedule"),
        ),
    ),
    (
        "🧠 Coaching",
        (
            ("reflect", "Talk through your thoughts and life with a coach"),
            ("done", "Close the Reflect session and write its journal entry"),
        ),
    ),
    (
        "⚙️ Ultron",
        (
            ("status", "Integrations, job health and this chat's ids"),
            ("usage", "Claude API spend this month"),
            ("help", "All commands"),
        ),
    ),
)
COMMANDS: tuple[tuple[str, str], ...] = tuple(c for _, group in COMMAND_GROUPS for c in group)

HELP = (
    "Ultron — your personal assistant. Tap / next to the text box for this list any time.\n\n"
    + "\n\n".join(
        title + "\n" + "\n".join(f"/{name} — {about}" for name, about in group)
        for title, group in COMMAND_GROUPS
    )
    + "\n\nOr just write to me. I can look things up, tick off or add to-dos, and remember "
    "things about you. Start a message with ! for a more thoughtful answer. After /reflect "
    "I'm a thinking partner instead, until /done or 30 minutes of quiet. Your notes still go "
    "in your Notion Inbox."
)

SPACE_LABELS = {Space.CHAT: "💬 Chat", Space.REFLECT: "🧠 Reflect", Space.BRIEFS: "📋 Briefs"}


def _when(moment: datetime | None, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%d %b %H:%M") if moment else "never"


def format_status(
    report: StatusReport,
    zone: ZoneInfo,
    *,
    chat_id: int,
    thread_id: int | None,
    space: Space | None,
) -> str:
    lines = ["Integrations"]
    for item in report.integrations:
        mark = "✅" if item.configured else f"⚪ not set up (phase {item.phase})"
        lines.append(f"  {item.name}: {mark}")

    lines += ["", "Jobs"]
    if not report.jobs:
        lines.append("  none have run yet")
    for job in report.jobs:
        health = "✅" if job.consecutive_failures == 0 else f"❌ ×{job.consecutive_failures}"
        lines.append(f"  {job.job}: {health} · last ok {_when(job.last_success, zone)}")
        if job.consecutive_failures and job.last_error:
            lines.append(f"    {job.last_error}")

    lines += [
        "",
        f"API spend: ${report.spent_usd:.2f} of ${report.cap_usd:.2f} this month",
        "",
        "This chat (for .env)",
        f"  chat id: {chat_id}",
        f"  topic id: {thread_id if thread_id is not None else '— (General / no topic)'}",
        f"  treated as: {SPACE_LABELS[space] if space else 'ignored'}",
    ]
    return "\n".join(lines)


def format_usage(report: UsageReport) -> str:
    lines = [
        f"Claude spend for {report.month:%B %Y}",
        f"${report.spent_usd:.2f} of ${report.cap_usd:.2f} ({report.fraction:.0%})",
    ]
    if report.by_purpose:
        lines.append("")
        lines += [f"  {purpose}: ${cost:.2f}" for purpose, cost in report.by_purpose.items()]
    return "\n".join(lines)


def format_inbox(digest: InboxDigest, zone: ZoneInfo) -> str:
    if digest.empty:
        return f"No new email in the last {digest.hours} hours."
    lines = [f"Email, last {digest.hours} hours"]
    if digest.important:
        lines += ["", "Important"]
        for e in digest.important:
            reply = " (waiting for your reply)" if e.needs_reply else ""
            lines.append(
                f"  {ICONS.get(e.reason or '', '📧')} {who(e)}: {e.summary or e.subject}{reply}"
            )
    if digest.fyi:
        lines += ["", "FYI"]
        lines += [f"  {who(e)}: {e.summary or e.subject}" for e in digest.fyi]
    rest = []
    if digest.promos:
        rest.append(f"{digest.promos} promotion{'s' if digest.promos != 1 else ''}")
    if digest.ignored:
        rest.append(f"{digest.ignored} automated")
    if rest:
        lines += ["", "…and " + ", ".join(rest) + " (not shown)."]
    return "\n".join(lines)
