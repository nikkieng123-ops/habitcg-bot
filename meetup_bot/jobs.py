"""Scheduled jobs: reminders and the daily admin agenda."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .service import PURPOSES
from .ui import booking_when, e

log = logging.getLogger("meetup_bot.jobs")


def _now(context) -> datetime:
    return datetime.now(context.bot_data["config"].tz).replace(tzinfo=None)


async def reminder_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = context.bot_data["svc"]
    now = _now(context)
    for b, kind in svc.due_reminders(now):
        when = "in about 1 hour" if kind == "1h" else "tomorrow" if (
            b.day == (now + timedelta(days=1)).date()) else "soon"
        text = (f"⏰ <b>Reminder: your HABITCG meetup is {when}!</b>\n\n"
                f"🗓 {booking_when(svc, b)}\n"
                f"Purpose: {e(PURPOSES.get(b.purpose, b.purpose))}\n\n"
                "Need to change? Use /mybookings. See you there!")
        try:
            await context.bot.send_message(b.user_id, text, parse_mode="HTML")
        except TelegramError:
            log.warning("Could not send %s reminder for booking %s", kind, b.id)
        # Mark as sent even if delivery failed, to avoid retry loops for users who blocked the bot.
        svc.mark_reminder(b.id, kind)


async def daily_agenda(context: ContextTypes.DEFAULT_TYPE) -> None:
    from .handlers_admin import _agenda_text
    svc = context.bot_data["svc"]
    today = _now(context).date()
    text = "☀️ <b>Good morning! Today's meetups</b>\n\n" + _agenda_text(svc, today)
    pending = len(svc.pending_bookings())
    if pending:
        text += f"\n\n⏳ {pending} booking(s) waiting for approval. /pending"
    for admin_id in sorted(context.bot_data["config"].admin_ids):
        try:
            await context.bot.send_message(admin_id, text, parse_mode="HTML")
        except TelegramError:
            log.warning("Could not send daily agenda to admin %s", admin_id)
