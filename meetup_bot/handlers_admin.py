"""Admin commands and menus. Only Telegram IDs in ADMIN_IDS can use these."""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import date, datetime, timedelta

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Kbd
from telegram import InputFile, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError

from .models import Booking
from .service import (
    PURPOSES,
    WEEKDAY_NAMES,
    WEEKDAY_SHORT,
    BookingError,
    Service,
    fmt_day,
    fmt_day_long,
    fmt_time,
    parse_day,
    parse_hhmm,
    parse_range,
)
from .ui import admin_booking_details, booking_when, e, user_link

log = logging.getLogger("meetup_bot.admin")

SETTING_LABELS = {
    "slot_minutes": "Slot length (minutes)",
    "default_capacity": "Default people per slot",
    "booking_window_days": "Booking window (days ahead)",
    "min_notice_hours": "Minimum notice (hours)",
    "max_active_bookings": "Max active bookings per user",
}


def _svc(context) -> Service:
    return context.bot_data["svc"]


def _now(context) -> datetime:
    return datetime.now(context.bot_data["config"].tz).replace(tzinfo=None)


def is_admin(update: Update, context) -> bool:
    u = update.effective_user
    return bool(u and u.id in context.bot_data["config"].admin_ids)


async def _deny(update: Update) -> None:
    if update.callback_query:
        await update.callback_query.answer("Admins only.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("This command is for admins only.")


async def _show(update: Update, text: str, kb: Kbd | None = None, edit: bool = True) -> None:
    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return
    await update.get_bot().send_message(update.effective_chat.id, text, parse_mode=ParseMode.HTML, reply_markup=kb)


def back_admin() -> list[Btn]:
    return [Btn("⬅️ Admin menu", callback_data="a:menu")]


# ---------------- notifications to admins ----------------

def _approval_kb(bid: int) -> Kbd:
    return Kbd([[Btn("✅ Approve", callback_data=f"a:ok:{bid}"), Btn("❌ Reject", callback_data=f"a:no:{bid}")]])


async def notify_admins_new_booking(context, b: Booking) -> None:
    svc = _svc(context)
    title = "🔁 Reschedule request" if b.replaces_id else "🆕 New booking request"
    text = admin_booking_details(svc, b, title)
    refs = []
    for admin_id in sorted(context.bot_data["config"].admin_ids):
        try:
            m = await context.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML, reply_markup=_approval_kb(b.id))
            refs.append([m.chat_id, m.message_id])
        except TelegramError:
            log.warning("Could not notify admin %s (have they started the bot?)", admin_id)
    if refs:
        svc.set_admin_messages(b.id, json.dumps(refs))


async def _update_admin_messages(context, b: Booking, suffix: str) -> None:
    if not b.admin_messages:
        return
    svc = _svc(context)
    try:
        refs = json.loads(b.admin_messages)
    except ValueError:
        return
    text = admin_booking_details(svc, b, "Booking request") + f"\n\n<b>{e(suffix)}</b>"
    for chat_id, msg_id in refs:
        try:
            await context.bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass


async def notify_admins_cancel(context, cancelled: list[Booking], by_admin: bool) -> None:
    svc = _svc(context)
    b = cancelled[0]
    who = "Admin" if by_admin else "User"
    text = (f"🚫 <b>{who} cancelled a booking</b>\n\n" + admin_booking_details(svc, b, f"Booking #{b.id}")
            .split("\n", 2)[2])
    if len(cancelled) > 1:
        text += "\n(Its pending reschedule request was cancelled too.)"
    for admin_id in sorted(context.bot_data["config"].admin_ids):
        if by_admin and admin_id == context.bot_data.get("_acting_admin"):
            continue
        try:
            await context.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
        except TelegramError:
            log.warning("Could not notify admin %s", admin_id)


async def _tell_user(context, user_id: int, text: str, kb: Kbd | None = None) -> bool:
    try:
        await context.bot.send_message(user_id, text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return True
    except Forbidden:
        log.info("User %s blocked the bot", user_id)
    except TelegramError:
        log.exception("Could not message user %s", user_id)
    return False


# ---------------- menus ----------------

def admin_menu_kb(svc: Service) -> Kbd:
    n = len(svc.pending_bookings())
    return Kbd([
        [Btn(f"⏳ Pending approvals ({n})", callback_data="a:pending")],
        [Btn("📋 Agenda", callback_data="a:agenda")],
        [Btn("🗓 Weekly schedule", callback_data="a:week")],
        [Btn("➕ One-off slot", callback_data="a:oneoff"), Btn("⛔ Block / unblock", callback_data="a:blocks")],
        [Btn("👥 Slot capacity", callback_data="a:cap"), Btn("📍 Locations", callback_data="a:locs")],
        [Btn("📣 Broadcast to a slot", callback_data="a:bc"), Btn("📤 Export CSV", callback_data="a:csv")],
        [Btn("🚫 Blocked users", callback_data="a:users"), Btn("⚙️ Settings", callback_data="a:settings")],
        [Btn("⬅️ Main menu", callback_data="u:menu")],
    ])


ADMIN_HELP = (
    "<b>HABITCG meetup admin</b>\n\n"
    "Commands: /admin\n"
    "Agenda: /agenda (today), /agenda tomorrow, /agenda 2027-01-18\n"
    "Pending: /pending\n"
    "Export: /export\n"
    "Block a user: /block 123456789 or /block @username · Unblock: /unblock ...\n\n"
    "Tip: each admin must open this bot and press Start once, otherwise the bot can't send you booking alerts."
)


async def cmd_admin(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    context.user_data.pop("admin_await", None)
    await update.effective_message.reply_text(ADMIN_HELP, parse_mode=ParseMode.HTML,
                                              reply_markup=admin_menu_kb(_svc(context)))


def _agenda_text(svc: Service, day: date, with_ids: bool = True) -> str:
    slots = svc.slots_for_day(day, include_blocked=True)
    bookings = svc.bookings_for_day(day)
    lines = [f"<b>Agenda · {fmt_day_long(day)}</b>", ""]
    seen = set()
    if not slots and not bookings:
        lines.append("No slots and no bookings.")
    for x in slots:
        seen.add(x.start_min)
        people = [b for b in bookings if b.start_min == x.start_min]
        flag = " ⛔ BLOCKED" if x.blocked else ""
        lines.append(f"<b>{fmt_time(x.start_min)}–{fmt_time(x.end_min)}</b> · {e(x.location_name)} · "
                     f"{len(people)}/{x.capacity}{flag}")
        for b in people:
            st = "⏳" if b.status == "pending" else "✅"
            extra = f" · {e(PURPOSES.get(b.purpose, b.purpose))}"
            ref = f" · ref: {e(b.reference)}" if b.reference else ""
            lines.append(f"   {st} #{b.id} {user_link(b)}{extra}{ref}")
        if not people:
            lines.append("   (nobody yet)")
        lines.append("")
    orphans = [b for b in bookings if b.start_min not in seen]
    if orphans:
        lines.append("<b>Bookings outside the current schedule</b>")
        for b in orphans:
            st = "⏳" if b.status == "pending" else "✅"
            lines.append(f"   {st} #{b.id} {fmt_time(b.start_min)} {user_link(b)}")
    return "\n".join(lines).strip()


def _agenda_kb(svc: Service, day: date, today: date) -> Kbd:
    """Day buttons, after one button per approved booking that can still be cancelled."""
    people = [b for b in svc.bookings_for_day(day, ("approved",)) if day >= today]
    return Kbd([
        *[[Btn(f"🚫 Cancel / reschedule #{b.id} {b.name[:20]}", callback_data=f"a:cx:{b.id}")] for b in people[:60]],
        [Btn("◀️ Prev day", callback_data=f"a:ag:{(day - timedelta(days=1)).isoformat()}"),
         Btn("Next day ▶️", callback_data=f"a:ag:{(day + timedelta(days=1)).isoformat()}")],
        [Btn("Today", callback_data="a:ag:today"), Btn("Tomorrow", callback_data="a:ag:tomorrow"),
         Btn("📆 Pick date", callback_data="a:agpick")],
        back_admin(),
    ])


def _pending_view(svc: Service) -> tuple[str, Kbd]:
    items = svc.pending_bookings()
    if not items:
        return "No pending approvals 🎉", Kbd([back_admin()])
    lines = [f"<b>Pending approvals ({len(items)})</b>", ""]
    rows = []
    for b in items[:20]:
        tag = " 🔁 reschedule" if b.replaces_id else ""
        lines.append(f"<b>#{b.id}</b>{tag} · {booking_when(svc, b)}")
        lines.append(f"   {user_link(b)} · {e(PURPOSES.get(b.purpose, b.purpose))}"
                     + (f" · ref: {e(b.reference)}" if b.reference else ""))
        rows.append([Btn(f"✅ Approve #{b.id}", callback_data=f"a:ok:{b.id}"),
                     Btn(f"❌ Reject #{b.id}", callback_data=f"a:no:{b.id}")])
    if len(items) > 20:
        lines.append(f"...and {len(items) - 20} more.")
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _week_view(svc: Service) -> tuple[str, Kbd]:
    ranges = svc.list_weekly()
    locs = {l.id: l.name for l in svc.list_locations(include_inactive=True)}
    st = svc.get_settings()
    lines = ["<b>Weekly schedule</b>",
             f"Default slot length: {st['slot_minutes']} min · Default capacity: {st['default_capacity']}", ""]
    rows = []
    for wd in range(7):
        rs = [r for r in ranges if r.weekday == wd]
        if rs:
            for r in rs:
                extra = []
                if r.slot_minutes:
                    extra.append(f"{r.slot_minutes} min slots")
                if r.capacity is not None:
                    extra.append(f"cap {r.capacity}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                lines.append(f"<b>{WEEKDAY_SHORT[wd]}</b> {fmt_time(r.start_min)}–{fmt_time(r.end_min)} · "
                             f"{e(locs.get(r.location_id, '?'))}{suffix}")
                rows.append([Btn(f"🗑 Remove {WEEKDAY_SHORT[wd]} {fmt_time(r.start_min)}–{fmt_time(r.end_min)}",
                                 callback_data=f"a:wkdel:{r.id}")])
        else:
            lines.append(f"<b>{WEEKDAY_SHORT[wd]}</b> —")
    if not ranges:
        lines += ["", "No weekly hours yet. Tap a day below to add hours."]
    day_row = [Btn(f"➕ {WEEKDAY_SHORT[wd]}", callback_data=f"a:wkadd:{wd}") for wd in range(7)]
    rows.append(day_row[:4])
    rows.append(day_row[4:])
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _locations_view(svc: Service) -> tuple[str, Kbd]:
    locs = svc.list_locations(include_inactive=True)
    lines = ["<b>Locations</b>", ""]
    rows = []
    for l in locs:
        state = "" if l.active else " (hidden)"
        lines.append(f"• {e(l.name)}{state}")
        toggle = Btn(f"Hide {l.name[:20]}", callback_data=f"a:lochide:{l.id}") if l.active \
            else Btn(f"Show {l.name[:20]}", callback_data=f"a:locshow:{l.id}")
        rows.append([toggle, Btn(f"✏️ Rename {l.name[:15]}", callback_data=f"a:locren:{l.id}")])
    lines += ["", "Hidden locations stop producing new weekly slots. Existing bookings keep their location name."]
    rows.append([Btn("➕ Add location", callback_data="a:locadd")])
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _blocks_view(svc: Service, today: date) -> tuple[str, Kbd]:
    blocks = svc.list_blocks(today)
    lines = ["<b>Blocked dates / slots</b>", ""]
    rows = []
    if not blocks:
        lines.append("Nothing blocked.")
    for o in blocks[:30]:
        what = "whole day" if o.start_min is None else fmt_time(o.start_min)
        lines.append(f"⛔ {fmt_day(o.day)} · {what}")
        rows.append([Btn(f"Unblock {fmt_day(o.day)} {what}", callback_data=f"a:unblock:{o.id}")])
    lines += ["", "Blocking stops new bookings. People already booked are not cancelled automatically; "
                  "cancel them from the Agenda, or use Broadcast to tell them."]
    rows.append([Btn("⛔ Block a whole day", callback_data="a:blockday"),
                 Btn("⛔ Block one slot", callback_data="a:blockslot")])
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _oneoff_view(svc: Service, today: date) -> tuple[str, Kbd]:
    items = svc.list_one_offs(today)
    locs = {l.id: l.name for l in svc.list_locations(include_inactive=True)}
    lines = ["<b>One-off slots</b>", ""]
    rows = []
    if not items:
        lines.append("No upcoming one-off slots.")
    for o in items[:30]:
        cap = f" · cap {o.capacity}" if o.capacity is not None else ""
        lines.append(f"➕ {fmt_day(o.day)} {fmt_time(o.start_min)}–{fmt_time(o.end_min)} · "
                     f"{e(locs.get(o.location_id, '?'))}{cap}")
        rows.append([Btn(f"🗑 Remove {fmt_day(o.day)} {fmt_time(o.start_min)}", callback_data=f"a:oodel:{o.id}")])
    rows.append([Btn("➕ Add one-off slot", callback_data="a:ooadd")])
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _settings_view(svc: Service) -> tuple[str, Kbd]:
    st = svc.get_settings()
    lines = ["<b>Settings</b>", ""]
    rows = []
    for k, label in SETTING_LABELS.items():
        lines.append(f"• {label}: <b>{st[k]}</b>")
        rows.append([Btn(f"Change: {label}", callback_data=f"a:set:{k}")])
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _users_view(svc: Service) -> tuple[str, Kbd]:
    blocked = svc.list_blocked()
    lines = ["<b>Blocked users</b>", ""]
    rows = []
    if not blocked:
        lines.append("Nobody is blocked.")
    for u in blocked:
        label = f"@{u.username}" if u.username else (u.first_name or str(u.telegram_id))
        lines.append(f"• {e(label)} (<code>{u.telegram_id}</code>)")
        rows.append([Btn(f"Unblock {label[:25]}", callback_data=f"a:unblockuser:{u.telegram_id}")])
    lines += ["", "To block someone, send /block followed by their Telegram ID or @username.",
              "Blocked users can't make new bookings."]
    rows.append(back_admin())
    return "\n".join(lines), Kbd(rows)


def _pick_days_kb(today: date, prefix: str, n: int = 21) -> Kbd:
    rows, row = [], []
    for i in range(n):
        d = today + timedelta(days=i)
        row.append(Btn(fmt_day(d), callback_data=f"{prefix}:{d.isoformat()}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(back_admin())
    return Kbd(rows)


def _slot_pick_kb(svc: Service, day: date, prefix: str) -> Kbd:
    rows = []
    for x in svc.slots_for_day(day, include_blocked=True):
        flag = " ⛔" if x.blocked else ""
        rows.append([Btn(f"{fmt_time(x.start_min)} · {x.location_name} · {x.booked}/{x.capacity}{flag}",
                         callback_data=f"{prefix}:{day.isoformat()}:{x.start_min}")])
    rows.append(back_admin())
    return Kbd(rows)


# ---------------- commands ----------------

async def cmd_agenda(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    today = _now(context).date()
    day = today
    if context.args:
        try:
            day = parse_day(" ".join(context.args), today)
        except ValueError as exc:
            await update.effective_message.reply_text(str(exc))
            return
    await update.effective_message.reply_text(_agenda_text(_svc(context), day), parse_mode=ParseMode.HTML,
                                              reply_markup=_agenda_kb(_svc(context), day, today))


async def cmd_pending(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    text, kb = _pending_view(_svc(context))
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def build_csv(svc: Service) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["booking_id", "status", "date", "start", "end", "location", "purpose", "name",
                "telegram_username", "telegram_id", "reference", "note", "reschedule_of",
                "reject_reason", "created_at", "approved_at"])
    for b in svc.all_bookings():
        w.writerow([b.id, b.status, b.day.isoformat(), fmt_time(b.start_min), fmt_time(b.end_min),
                    svc.location_of(b), PURPOSES.get(b.purpose, b.purpose), b.name,
                    f"@{b.username}" if b.username else "", b.user_id, b.reference or "", b.note or "",
                    b.replaces_id or "", b.reject_reason or "",
                    b.created_at.isoformat(sep=" ", timespec="minutes") if b.created_at else "",
                    b.approved_at.isoformat(sep=" ", timespec="minutes") if b.approved_at else ""])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


async def send_csv(update: Update, context) -> None:
    data = build_csv(_svc(context))
    stamp = _now(context).strftime("%Y-%m-%d")
    await context.bot.send_document(update.effective_chat.id, InputFile(io.BytesIO(data), filename=f"habitcg_bookings_{stamp}.csv"),
                                              caption="All bookings (times in SGT).")


async def cmd_export(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    await send_csv(update, context)


def _resolve_user(svc: Service, arg: str) -> int | None:
    arg = arg.strip()
    if arg.lstrip("-").isdigit():
        return int(arg)
    u = svc.find_user_by_username(arg)
    return u.telegram_id if u else None


async def cmd_block(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /block 123456789 or /block @username")
        return
    uid = _resolve_user(_svc(context), context.args[0])
    if uid is None:
        await update.effective_message.reply_text("I couldn't find that user. Use their numeric Telegram ID.")
        return
    _svc(context).set_blocked(uid, True, _now(context))
    await update.effective_message.reply_text(f"🚫 Blocked user {uid}.")


async def cmd_unblock(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /unblock 123456789 or /unblock @username")
        return
    uid = _resolve_user(_svc(context), context.args[0])
    if uid is None:
        await update.effective_message.reply_text("I couldn't find that user. Use their numeric Telegram ID.")
        return
    _svc(context).set_blocked(uid, False, _now(context))
    await update.effective_message.reply_text(f"✅ Unblocked user {uid}.")


# ---------------- approve / reject ----------------

async def _do_approve(update: Update, context, bid: int) -> None:
    svc = _svc(context)
    try:
        b, old = svc.approve(bid, _now(context))
    except BookingError as exc:
        if update.callback_query:
            await update.callback_query.answer(str(exc), show_alert=True)
        return
    if old:
        text = ("✅ <b>Your reschedule is confirmed!</b>\n\n" + f"🗓 {booking_when(svc, b)}" +
                f"\n\nYour earlier booking (#{old.id}, {fmt_day(old.day)}, {fmt_time(old.start_min)}) is cancelled.")
    else:
        text = ("✅ <b>Your meetup is confirmed!</b>\n\n" + f"🗓 {booking_when(svc, b)}" +
                f"\nPurpose: {e(PURPOSES.get(b.purpose, b.purpose))}" +
                "\n\nWe'll remind you 24 hours and 1 hour before. Need to change? Use /mybookings.")
    await _tell_user(context, b.user_id, text)
    who = update.effective_user.first_name or "admin"
    await _update_admin_messages(context, b, f"✅ Approved by {who}")
    if update.callback_query and update.callback_query.message:
        try:
            await update.callback_query.edit_message_reply_markup(None)
        except TelegramError:
            pass
    await context.bot.send_message(update.effective_chat.id, f"✅ Approved booking #{b.id}.",
                                   reply_markup=Kbd([[Btn("🚫 Cancel / reschedule", callback_data=f"a:cx:{b.id}")]]))


async def _finish_reject(context, chat_send, bid: int, reason: str | None, admin_name: str) -> None:
    svc = _svc(context)
    try:
        b = svc.reject(bid, _now(context), reason)
    except BookingError as exc:
        await chat_send(str(exc))
        return
    text = f"❌ <b>Sorry, your booking request wasn't approved.</b>\n\n🗓 {booking_when(svc, b)}"
    if reason:
        text += f"\nReason: {e(reason)}"
    if b.replaces_id:
        old = svc.get_booking(b.replaces_id)
        if old and old.status in ("pending", "approved"):
            text += f"\n\nYour current booking (#{old.id}, {fmt_day(old.day)}, {fmt_time(old.start_min)}) stays as it is."
    text += "\n\nYou can book another slot with /book."
    await _tell_user(context, b.user_id, text)
    await _update_admin_messages(context, b, f"❌ Rejected by {admin_name}" + (f": {reason}" if reason else ""))
    await chat_send(f"❌ Rejected booking #{b.id}.")


# ---------------- cancel an approved booking ----------------

async def _finish_cancel(context, chat_send, admin_id: int, bid: int, rebook: bool, reason: str | None) -> None:
    svc = _svc(context)
    b = svc.get_booking(bid)
    if not b or b.status != "approved":
        await chat_send(f"Booking #{bid} is already {b.status if b else 'gone'}. Nothing was changed.")
        return
    cancelled = svc.cancel(bid, _now(context))
    text = f"🚫 <b>Sorry, we had to cancel your meetup.</b>\n\n🗓 {booking_when(svc, b)}"
    if reason:
        text += f"\nReason: {e(reason)}"
    text += "\n\n" + ("Please pick a new time that suits you." if rebook else "You can book another slot with /book.")
    told = await _tell_user(context, b.user_id, text,
                            Kbd([[Btn("📅 Pick a new time", callback_data=f"u:again:{bid}")]]) if rebook else None)
    context.bot_data["_acting_admin"] = admin_id
    await notify_admins_cancel(context, cancelled, by_admin=True)
    await chat_send(f"🚫 Cancelled booking #{bid}. " + (
        "I couldn't message the customer, so please contact them yourself." if not told else
        "The customer was asked to pick a new time. Their choice comes to you for approval." if rebook else "The customer was told."))


# ---------------- callback router ----------------

async def on_callback(update: Update, context) -> None:
    if not is_admin(update, context):
        await _deny(update)
        return
    q = update.callback_query
    await q.answer()
    svc = _svc(context)
    parts = (q.data or "").split(":")
    a = parts[1] if len(parts) > 1 else ""
    today = _now(context).date()

    if a == "menu":
        context.user_data.pop("admin_await", None)
        await _show(update, ADMIN_HELP, admin_menu_kb(svc))
    elif a == "pending":
        text, kb = _pending_view(svc)
        await _show(update, text, kb)
    elif a == "ok":
        await _do_approve(update, context, int(parts[2]))
    elif a == "no":
        bid = int(parts[2])
        b = svc.get_booking(bid)
        if not b or b.status != "pending":
            await q.answer(f"Booking #{bid} is already {b.status if b else 'gone'}.", show_alert=True)
            return
        await _show(update, f"Reject booking #{bid}?\n\nYou can add a reason for the user, or reject without one.",
                    Kbd([[Btn("✍️ Reject with a reason", callback_data=f"a:noreason:{bid}")],
                         [Btn("❌ Reject without reason", callback_data=f"a:noskip:{bid}")],
                         [Btn("⬅️ Back", callback_data="a:pending")]]))
    elif a == "noreason":
        bid = int(parts[2])
        context.user_data["admin_await"] = {"kind": "reject_reason", "bid": bid}
        await _show(update, f"Type the reason for rejecting booking #{bid}, or send /cancel.", None)
    elif a == "noskip":
        bid = int(parts[2])
        await _finish_reject(context, lambda t: context.bot.send_message(update.effective_chat.id, t), bid, None,
                             update.effective_user.first_name or "admin")
    elif a in ("cx", "cxw"):
        bid = int(parts[2])
        b = svc.get_booking(bid)
        if not b or b.status != "approved":
            await _show(update, f"Booking #{bid} is already {b.status if b else 'gone'}.", Kbd([back_admin()]))
            return
        back = [Btn("⬅️ Keep this booking", callback_data=f"a:ag:{b.day.isoformat()}")]
        if a == "cx":
            context.user_data.pop("admin_await", None)
            await _show(update, admin_booking_details(svc, b, "Cancel this booking?"), Kbd([
                [Btn("🔁 Cancel and ask for a new time", callback_data=f"a:cxw:{bid}:1")],
                [Btn("🚫 Just cancel", callback_data=f"a:cxw:{bid}:0")], back]))
        else:
            context.user_data["admin_await"] = {"kind": "cancel_reason", "bid": bid, "rebook": parts[3] == "1"}
            await _show(update, f"Type a reason for {user_link(b)}, and booking #{bid} will be cancelled. Or cancel without one.", Kbd([
                [Btn("🚫 Cancel without a reason", callback_data=f"a:cxgo:{bid}:{parts[3]}")], back]))
    elif a == "cxgo":
        context.user_data.pop("admin_await", None)
        await _finish_cancel(context, lambda t: _show(update, t, Kbd([back_admin()])), update.effective_user.id,
                             int(parts[2]), parts[3] == "1", None)
    elif a == "agenda":
        await _show(update, "Which day?", Kbd([[Btn("Today", callback_data="a:ag:today"),
                                                Btn("Tomorrow", callback_data="a:ag:tomorrow")],
                                               [Btn("📆 Pick a date", callback_data="a:agpick")],
                                               back_admin()]))
    elif a == "ag":
        v = parts[2]
        context.user_data.pop("admin_await", None)
        day = today if v == "today" else today + timedelta(days=1) if v == "tomorrow" else date.fromisoformat(v)
        await _show(update, _agenda_text(svc, day), _agenda_kb(svc, day, today))
    elif a == "agpick":
        context.user_data["admin_await"] = {"kind": "agenda_date"}
        await _show(update, "Pick a date, or type one like 2027-01-18:", _pick_days_kb(today, "a:ag"))
    elif a == "week":
        text, kb = _week_view(svc)
        await _show(update, text, kb)
    elif a == "wkdel":
        svc.delete_weekly(int(parts[2]))
        text, kb = _week_view(svc)
        await _show(update, text, kb)
    elif a == "wkadd":
        wd = int(parts[2])
        locs = svc.list_locations()
        if not locs:
            await _show(update, "Add a location first (Locations menu).", Kbd([back_admin()]))
            return
        context.user_data["admin_await"] = {"kind": "weekly_range", "weekday": wd}
        names = ", ".join(l.name for l in locs)
        await _show(update,
                    f"<b>{WEEKDAY_NAMES[wd]}</b>: type the time range, e.g. <code>19:00-22:00</code>\n\n"
                    f"Optional extras on the same line:\n"
                    f"• location: <code>@ Tampines East</code> (locations: {e(names)})\n"
                    f"• capacity: <code>cap 3</code>\n"
                    f"• slot length: <code>len 30</code>\n\n"
                    f"Example: <code>12:00-18:00 @ Tampines East cap 5</code>\n"
                    f"Send several lines to add several ranges. /cancel to stop.", None)
    elif a == "locs":
        text, kb = _locations_view(svc)
        await _show(update, text, kb)
    elif a == "locadd":
        context.user_data["admin_await"] = {"kind": "loc_add"}
        await _show(update, "Type the new location name, e.g. <code>Tampines East MRT</code>. /cancel to stop.", None)
    elif a == "locren":
        lid = int(parts[2])
        context.user_data["admin_await"] = {"kind": "loc_rename", "lid": lid}
        await _show(update, "Type the new name for this location. /cancel to stop.", None)
    elif a in ("lochide", "locshow"):
        svc.set_location_active(int(parts[2]), a == "locshow")
        text, kb = _locations_view(svc)
        await _show(update, text, kb)
    elif a == "blocks":
        text, kb = _blocks_view(svc, today)
        await _show(update, text, kb)
    elif a == "blockday":
        context.user_data["admin_await"] = {"kind": "block_day"}
        await _show(update, "Pick the day to block, or type a date like 2027-01-18:", _pick_days_kb(today, "a:bd"))
    elif a == "bd":
        day = date.fromisoformat(parts[2])
        svc.block(day)
        context.user_data.pop("admin_await", None)
        text, kb = _blocks_view(svc, today)
        await _show(update, f"⛔ Blocked {fmt_day_long(day)}.\n\n" + text, kb)
    elif a == "blockslot":
        await _show(update, "Which day is the slot on?", _pick_days_kb(today, "a:bsday"))
    elif a == "bsday":
        day = date.fromisoformat(parts[2])
        await _show(update, f"Which slot on {fmt_day(day)} should be blocked?", _slot_pick_kb(svc, day, "a:bs"))
    elif a == "bs":
        day, start = date.fromisoformat(parts[2]), int(parts[3])
        svc.block(day, start)
        text, kb = _blocks_view(svc, today)
        await _show(update, f"⛔ Blocked {fmt_day(day)} {fmt_time(start)}.\n\n" + text, kb)
    elif a == "unblock":
        svc.delete_override(int(parts[2]))
        text, kb = _blocks_view(svc, today)
        await _show(update, text, kb)
    elif a == "oneoff":
        text, kb = _oneoff_view(svc, today)
        await _show(update, text, kb)
    elif a == "oodel":
        svc.delete_override(int(parts[2]))
        text, kb = _oneoff_view(svc, today)
        await _show(update, text, kb)
    elif a == "ooadd":
        context.user_data["admin_await"] = {"kind": "oneoff"}
        await _show(update,
                    "Type the one-off slot: date and time (or range).\n\n"
                    "Examples:\n<code>2027-01-20 19:00</code> (one slot)\n"
                    "<code>2027-01-20 14:00-17:00</code> (split into slots)\n"
                    "<code>20/01 2pm-5pm @ Tampines East cap 3</code>\n\n/cancel to stop.", None)
    elif a == "cap":
        await _show(update, "Change capacity for one slot. Which day?", _pick_days_kb(today, "a:capday"))
    elif a == "capday":
        day = date.fromisoformat(parts[2])
        await _show(update, f"Which slot on {fmt_day(day)}?", _slot_pick_kb(svc, day, "a:capslot"))
    elif a == "capslot":
        day, start = date.fromisoformat(parts[2]), int(parts[3])
        context.user_data["admin_await"] = {"kind": "capacity", "day": day.isoformat(), "start": start}
        x = svc.find_slot(day, start)
        cur = f" It currently holds {x.capacity}." if x else ""
        await _show(update, f"Type the new capacity for {fmt_day(day)} {fmt_time(start)}.{cur} /cancel to stop.", None)
    elif a == "bc":
        await _show(update, "Broadcast to everyone booked on a slot. Which day?", _pick_days_kb(today, "a:bcday"))
    elif a == "bcday":
        day = date.fromisoformat(parts[2])
        await _show(update, f"Which slot on {fmt_day(day)}?", _slot_pick_kb(svc, day, "a:bcslot"))
    elif a == "bcslot":
        day, start = date.fromisoformat(parts[2]), int(parts[3])
        people = svc.bookings_for_slot(day, start)
        if not people:
            await _show(update, f"Nobody is booked on {fmt_day(day)} {fmt_time(start)}.", Kbd([back_admin()]))
            return
        context.user_data["admin_await"] = {"kind": "broadcast", "day": day.isoformat(), "start": start}
        await _show(update, f"{len(people)} booking(s) on {fmt_day(day)} {fmt_time(start)}.\n\n"
                            "Type the message to send them, e.g. <i>Running 10 mins late, sorry!</i> /cancel to stop.", None)
    elif a == "bcsend":
        bc = context.user_data.pop("pending_broadcast", None)
        if not bc:
            await _show(update, "Nothing to send.", Kbd([back_admin()]))
            return
        day, start = date.fromisoformat(bc["day"]), bc["start"]
        people = svc.bookings_for_slot(day, start)
        sent, failed = 0, 0
        seen = set()
        for b in people:
            if b.user_id in seen:
                continue
            seen.add(b.user_id)
            try:
                await context.bot.send_message(
                    b.user_id, f"📣 <b>Message from HABITCG about your meetup</b>\n"
                               f"🗓 {fmt_day(day)}, {fmt_time(start)}\n\n{e(bc['text'])}",
                    parse_mode=ParseMode.HTML)
                sent += 1
            except TelegramError:
                failed += 1
        await _show(update, f"📣 Sent to {sent} person(s)." + (f" Failed: {failed}." if failed else ""),
                    Kbd([back_admin()]))
    elif a == "csv":
        await send_csv(update, context)
    elif a == "users":
        text, kb = _users_view(svc)
        await _show(update, text, kb)
    elif a == "unblockuser":
        svc.set_blocked(int(parts[2]), False, _now(context))
        text, kb = _users_view(svc)
        await _show(update, text, kb)
    elif a == "settings":
        text, kb = _settings_view(svc)
        await _show(update, text, kb)
    elif a == "set":
        key = parts[2]
        context.user_data["admin_await"] = {"kind": "setting", "key": key}
        await _show(update, f"Type the new value for <b>{e(SETTING_LABELS.get(key, key))}</b>. /cancel to stop.", None)


# ---------------- admin text input ----------------

def _parse_extras(tokens: list[str], svc: Service) -> tuple[int | None, int | None, int | None]:
    """Parse optional '@ location', 'cap N', 'len N'. Returns (location_id, capacity, slot_minutes)."""
    loc_id, cap, length = None, None, None
    locs = svc.list_locations(include_inactive=True)
    i = 0
    loc_words: list[str] = []
    mode = None
    while i < len(tokens):
        t = tokens[i]
        low = t.lower()
        if t == "@":
            mode = "loc"
        elif low == "cap":
            mode = "cap"
        elif low.startswith("cap") and low[3:].isdigit():
            cap = int(low[3:])
            mode = None
        elif low in ("len", "length"):
            mode = "len"
        elif mode == "cap" and t.isdigit():
            cap = int(t)
            mode = None
        elif mode == "len" and t.isdigit():
            length = int(t)
            mode = None
        elif mode == "loc" or mode is None:
            mode = "loc"
            loc_words.append(t)
        i += 1
    if loc_words:
        name = " ".join(loc_words).lower()
        match = next((l for l in locs if l.name.lower() == name), None)
        if match is None:
            raise ValueError(f"Unknown location '{' '.join(loc_words)}'. Locations: " + ", ".join(l.name for l in locs))
        loc_id = match.id
    if length is not None and length < 5:
        raise ValueError("Slot length must be at least 5 minutes.")
    if cap is not None and cap < 1:
        raise ValueError("Capacity must be at least 1.")
    return loc_id, cap, length


def _default_location(svc: Service) -> int:
    locs = svc.list_locations()
    if not locs:
        raise ValueError("No active locations. Add one first.")
    return locs[0].id


async def on_admin_text(update: Update, context) -> None:
    svc = _svc(context)
    state = context.user_data.get("admin_await") or {}
    kind = state.get("kind")
    text = (update.effective_message.text or "").strip()
    msg = update.effective_message
    today = _now(context).date()

    try:
        if kind == "reject_reason":
            context.user_data.pop("admin_await", None)
            await _finish_reject(context, msg.reply_text, state["bid"], text[:500] or None,
                                 update.effective_user.first_name or "admin")
        elif kind == "cancel_reason":
            context.user_data.pop("admin_await", None)
            await _finish_cancel(context, msg.reply_text, update.effective_user.id, state["bid"], state["rebook"], text[:500] or None)
        elif kind == "agenda_date":
            day = parse_day(text, today)
            context.user_data.pop("admin_await", None)
            await msg.reply_text(_agenda_text(svc, day), parse_mode=ParseMode.HTML, reply_markup=_agenda_kb(_svc(context), day, today))
        elif kind == "block_day":
            day = parse_day(text, today)
            svc.block(day)
            context.user_data.pop("admin_await", None)
            t, kb = _blocks_view(svc, today)
            await msg.reply_text(f"⛔ Blocked {fmt_day_long(day)}.\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif kind == "weekly_range":
            wd = state["weekday"]
            added = []
            for line in [l for l in text.splitlines() if l.strip()]:
                pieces = line.replace("|", " ").split()
                rng = pieces[0]
                # allow "7pm - 10pm"
                idx = 1
                if len(pieces) > 2 and pieces[1] == "-":
                    rng = pieces[0] + "-" + pieces[2]
                    idx = 3
                elif "-" not in rng and len(pieces) > 1:
                    rng = rng + pieces[1]
                    idx = 2
                start, end = parse_range(rng)
                loc_id, cap, length = _parse_extras(pieces[idx:], svc)
                svc.add_weekly(wd, start, end, loc_id or _default_location(svc), length, cap)
                added.append(f"{fmt_time(start)}–{fmt_time(end)}")
            context.user_data.pop("admin_await", None)
            t, kb = _week_view(svc)
            await msg.reply_text(f"✅ Added {WEEKDAY_NAMES[wd]}: {', '.join(added)}\n\n" + t,
                                 parse_mode=ParseMode.HTML, reply_markup=kb)
        elif kind == "loc_add":
            loc = svc.add_location(text)
            context.user_data.pop("admin_await", None)
            t, kb = _locations_view(svc)
            await msg.reply_text(f"✅ Location “{e(loc.name)}” saved.\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif kind == "loc_rename":
            svc.rename_location(state["lid"], text)
            context.user_data.pop("admin_await", None)
            t, kb = _locations_view(svc)
            await msg.reply_text("✅ Renamed.\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif kind == "oneoff":
            pieces = text.replace("|", " ").split()
            if len(pieces) < 2:
                raise ValueError("Use: date time, e.g. 2027-01-20 19:00")
            day = parse_day(pieces[0], today)
            rest = pieces[1:]
            idx = 1
            rng = rest[0]
            if "-" not in rng and len(rest) > 2 and rest[1] == "-":
                rng = rest[0] + "-" + rest[2]
                idx = 3
            if "-" in rng:
                start, end = parse_range(rng)
            else:
                start = parse_hhmm(rng)
                end = start + svc.get_settings()["slot_minutes"]
            loc_id, cap, length = _parse_extras(rest[idx:], svc)
            svc.add_one_off(day, start, end, loc_id or _default_location(svc), cap, length)
            context.user_data.pop("admin_await", None)
            t, kb = _oneoff_view(svc, today)
            await msg.reply_text("✅ One-off slot added.\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
        elif kind == "capacity":
            if not text.isdigit():
                raise ValueError("Please type a whole number, e.g. 3.")
            day, start = date.fromisoformat(state["day"]), state["start"]
            svc.set_slot_capacity(day, start, int(text))
            context.user_data.pop("admin_await", None)
            x = svc.find_slot(day, start)
            await msg.reply_text(
                f"✅ Capacity for {fmt_day(day)} {fmt_time(start)} is now {text}."
                + (f" Currently booked: {x.booked}." if x and x.booked > int(text) else ""),
                reply_markup=Kbd([back_admin()]))
        elif kind == "broadcast":
            context.user_data.pop("admin_await", None)
            context.user_data["pending_broadcast"] = {"day": state["day"], "start": state["start"], "text": text[:3000]}
            day, start = date.fromisoformat(state["day"]), state["start"]
            n = len({b.user_id for b in svc.bookings_for_slot(day, start)})
            await msg.reply_text(
                f"Send this to {n} person(s) booked on {fmt_day(day)} {fmt_time(start)}?\n\n{e(text)}",
                parse_mode=ParseMode.HTML,
                reply_markup=Kbd([[Btn("📣 Send", callback_data="a:bcsend")], back_admin()]))
        elif kind == "setting":
            key = state["key"]
            if not text.isdigit():
                raise ValueError("Please type a whole number.")
            val = int(text)
            if key in ("slot_minutes",) and val < 5:
                raise ValueError("Slot length must be at least 5 minutes.")
            if key in ("default_capacity", "booking_window_days", "max_active_bookings") and val < 1:
                raise ValueError("Must be at least 1.")
            svc.set_setting(key, val)
            context.user_data.pop("admin_await", None)
            t, kb = _settings_view(svc)
            await msg.reply_text("✅ Saved.\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
        else:
            context.user_data.pop("admin_await", None)
    except ValueError as exc:
        await msg.reply_text(f"⚠️ {exc}\nPlease try again, or send /cancel.")
