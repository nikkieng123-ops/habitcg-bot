"""Shared formatting helpers for Telegram messages (HTML parse mode)."""
from __future__ import annotations

from html import escape

from .models import Booking
from .service import PURPOSES, Service, fmt_day, fmt_time

STATUS_LABEL = {
    "pending": "⏳ Waiting for approval",
    "approved": "✅ Confirmed",
    "rejected": "❌ Rejected",
    "cancelled": "🚫 Cancelled",
}


def e(text: object) -> str:
    return escape(str(text if text is not None else ""), quote=False)


def user_link(b: Booking) -> str:
    label = e(b.name)
    if b.username:
        return f'{label} (@{e(b.username)})'
    return f'<a href="tg://user?id={b.user_id}">{label}</a>'


def booking_when(svc: Service, b: Booking) -> str:
    return f"{fmt_day(b.day)}, {fmt_time(b.start_min)}–{fmt_time(b.end_min)} · {e(svc.location_of(b))}"


def booking_summary(svc: Service, b: Booking, show_status: bool = True) -> str:
    lines = [f"<b>#{b.id}</b> · {booking_when(svc, b)}"]
    lines.append(f"Purpose: {e(PURPOSES.get(b.purpose, b.purpose))}")
    if show_status:
        lines.append(f"Status: {STATUS_LABEL.get(b.status, b.status)}")
    return "\n".join(lines)


def admin_booking_details(svc: Service, b: Booking, title: str) -> str:
    lines = [f"<b>{e(title)}</b>", "", f"Booking <b>#{b.id}</b>",
             f"🗓 {booking_when(svc, b)}",
             f"Purpose: {e(PURPOSES.get(b.purpose, b.purpose))}",
             f"Name: {user_link(b)}",
             f"Telegram ID: <code>{b.user_id}</code>"]
    if b.reference:
        lines.append(f"Reference: {e(b.reference)}")
    if b.note:
        lines.append(f"Note: {e(b.note)}")
    if b.replaces_id:
        old = svc.get_booking(b.replaces_id)
        if old:
            lines.append("")
            lines.append(f"🔁 <b>Reschedule</b> of #{old.id}: {booking_when(svc, old)}")
    return "\n".join(lines)
