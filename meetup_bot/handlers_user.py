"""User-facing flow: /start, booking, my bookings, cancel, reschedule."""
from __future__ import annotations

import logging
from datetime import date, datetime

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Kbd
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .service import PURPOSES, BookingError, Service, fmt_day, fmt_time
from .ui import booking_summary, e

log = logging.getLogger("meetup_bot.user")

PURPOSE_EMOJI = {"giveaway": "🎁", "pickup": "📦", "view": "👀"}


def svc_of(context: ContextTypes.DEFAULT_TYPE) -> Service:
    return context.bot_data["svc"]


def now_of(context: ContextTypes.DEFAULT_TYPE) -> datetime:
    tz = context.bot_data["config"].tz
    return datetime.now(tz).replace(tzinfo=None)


def is_admin_id(context: ContextTypes.DEFAULT_TYPE, uid: int) -> bool:
    return uid in context.bot_data["config"].admin_ids


def main_menu(admin: bool = False) -> Kbd:
    rows = [
        [Btn("📅 Book a meetup", callback_data="u:book")],
        [Btn("🗂 My bookings", callback_data="u:mine")],
        [Btn("❓ Help", callback_data="u:help")],
        [Btn("⬅️ Main menu", callback_data="u:menu")],
    ]
    if admin:
        rows.append([Btn("🛠 Admin menu", callback_data="a:menu")])
    return Kbd(rows)


def back_menu() -> Kbd:
    return Kbd([[Btn("⬅️ Main menu", callback_data="u:menu")]])


BLOCKED_MSG = "Sorry, you can't make bookings right now. Please contact @HABITCGADMIN."


def help_text(svc: Service) -> str:
    st = svc.get_settings()
    return (
        "<b>How booking works</b>\n\n"
        "1. Tap <b>Book a meetup</b> and choose what you're coming for.\n"
        "2. Pick a date and a time slot.\n"
        "3. Enter your name, and optionally an order/giveaway reference and a note.\n"
        "4. Confirm. We'll review your request and message you here once it's approved.\n\n"
        f"• You can book up to {st['booking_window_days']} days ahead.\n"
        f"• Please book at least {st['min_notice_hours']} hours before the slot.\n"
        f"• You can have up to {st['max_active_bookings']} active booking(s) at a time.\n"
        "• Use <b>My bookings</b> to cancel or reschedule.\n"
        "• We'll remind you 24 hours and 1 hour before a confirmed meetup.\n\n"
        "All times are Singapore time (SGT).\n"
        "Questions? Message @HABITCGADMIN."
    )


async def _touch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    if u:
        svc_of(context).touch_user(u.id, u.username, u.first_name, now_of(context))


def _clear_flow(context: ContextTypes.DEFAULT_TYPE) -> None:
    for k in ("flow", "await"):
        context.user_data.pop(k, None)


async def track_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remember every user (id + username) so admins can /block @username."""
    try:
        await _touch(update, context)
    except Exception:  # noqa: BLE001
        log.exception("Could not record user")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(help_text(svc_of(context)), parse_mode=ParseMode.HTML,
                                              reply_markup=back_menu())


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _clear_flow(context)
    context.user_data.pop("admin_await", None)
    await update.effective_message.reply_text(
        "Okay, cancelled.", reply_markup=main_menu(is_admin_id(context, update.effective_user.id)))


async def cmd_book(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _touch(update, context)
    await start_booking(update, context, edit=False)


async def cmd_mybookings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_my_bookings(update, context, edit=False)


async def _send(update: Update, text: str, kb: Kbd | None, edit: bool) -> None:
    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception as exc:  # noqa: BLE001
            if "not modified" in str(exc).lower():
                return
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


# ---------------- booking flow ----------------

async def start_booking(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool) -> None:
    svc = svc_of(context)
    if svc.is_blocked(update.effective_user.id):
        await _send(update, BLOCKED_MSG, back_menu(), edit)
        return
    _clear_flow(context)
    context.user_data["flow"] = {"mode": "new"}
    rows = [[Btn(f"{PURPOSE_EMOJI[k]} {v}", callback_data=f"u:pur:{k}")] for k, v in PURPOSES.items()]
    rows.append([Btn("❓ Help", callback_data="u:help"), Btn("⬅️ Main menu", callback_data="u:menu")])
    await _send(update, "<b>Book a meetup</b>\n\nWhat are you coming for?", Kbd(rows), edit)


async def show_dates(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = True) -> None:
    svc = svc_of(context)
    flow = context.user_data.get("flow") or {}
    exclude = flow.get("resched_id")
    days = svc.available_days(now_of(context), exclude)
    if flow.get("mode") == "resched" and exclude:
        old = svc.get_booking(exclude)
        if old:
            days = [d for d in days]  # keep; same-slot filtered at slot step
    if not days:
        await _send(update, "Sorry, there are no open meetup slots right now. Please check again later "
                            "or message @HABITCGADMIN.", back_menu(), edit)
        return
    rows = []
    row = []
    for d in days:
        row.append(Btn(fmt_day(d), callback_data=f"u:day:{d.isoformat()}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if flow.get("mode") == "resched":
        rows.append([Btn("⬅️ Back to my bookings", callback_data="u:mine")])
        title = "<b>Reschedule</b>\n\nPick a new date:"
    else:
        rows.append([Btn("⬅️ Back", callback_data="u:book"), Btn("🏠 Main menu", callback_data="u:menu")])
        title = f"Purpose: {e(PURPOSES.get(flow.get('purpose'), ''))}\n\nPick a date:"
    await _send(update, title, Kbd(rows), edit)


async def show_slots(update: Update, context: ContextTypes.DEFAULT_TYPE, day: date) -> None:
    svc = svc_of(context)
    flow = context.user_data.setdefault("flow", {"mode": "new"})
    slots = svc.available_slots(day, now_of(context), user_id=update.effective_user.id)
    if flow.get("mode") == "resched" and flow.get("resched_id"):
        old = svc.get_booking(flow["resched_id"])
        if old:
            slots = [x for x in slots if not (x.day == old.day and x.start_min == old.start_min)]
    if not slots:
        await update.callback_query.answer("No open slots on that day anymore.", show_alert=True)
        await show_dates(update, context)
        return
    flow["day"] = day.isoformat()
    rows = []
    for x in slots:
        label = f"{fmt_time(x.start_min)} · {x.location_name} · {x.spots_left} spot{'s' if x.spots_left != 1 else ''} left"
        rows.append([Btn(label, callback_data=f"u:slot:{day.isoformat()}:{x.start_min}")])
    rows.append([Btn("⬅️ Back to dates", callback_data="u:dates")])
    await _send(update, f"<b>{fmt_day(day)}</b>\n\nPick a time slot:", Kbd(rows), True)


def confirm_text(svc: Service, flow: dict) -> str:
    day = date.fromisoformat(flow["day"])
    slot = svc.find_slot(day, flow["start"])
    when = f"{fmt_day(day)}, {fmt_time(flow['start'])}"
    if slot:
        when += f"–{fmt_time(slot.end_min)} · {e(slot.location_name)}"
    lines = ["<b>Please check your booking</b>", "", f"🗓 {when}"]
    lines.append(f"Purpose: {e(PURPOSES.get(flow.get('purpose'), ''))}")
    lines.append(f"Name: {e(flow.get('name'))}")
    if flow.get("reference"):
        lines.append(f"Reference: {e(flow['reference'])}")
    if flow.get("note"):
        lines.append(f"Note: {e(flow['note'])}")
    if flow.get("mode") == "resched":
        lines.append("")
        lines.append("Your current booking stays until this change is approved.")
    return "\n".join(lines)


def confirm_kb() -> Kbd:
    return Kbd([[Btn("✅ Confirm", callback_data="u:confirm")],
                [Btn("✏️ Change details", callback_data="u:redo")],
                [Btn("❌ Cancel", callback_data="u:menu")]])


async def ask_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["await"] = "name"
    first = update.effective_user.first_name or ""
    rows = []
    if first:
        rows.append([Btn(f"Use “{first[:30]}”", callback_data="u:usename")])
    rows.append([Btn("❌ Cancel", callback_data="u:menu")])
    await update.effective_message.reply_text(
        "What name should we put on the booking? Please type it below.", reply_markup=Kbd(rows))


async def ask_reference(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["await"] = "reference"
    # The shop's open orders, so a customer who is picking up can tap theirs.
    orders = context.bot_data["open_orders"](update.effective_user.id) \
        if (context.user_data.get("flow") or {}).get("purpose") == "pickup" and "open_orders" in context.bot_data else []
    await update.effective_message.reply_text(
        "Any order number or giveaway reference? Type it, or tap Skip.",
        reply_markup=Kbd([*[[Btn(f"📦 {ref}", callback_data=f"u:ref:{ref}")] for ref in orders], [Btn("Skip ➡️", callback_data="u:skipref")], [Btn("❌ Cancel", callback_data="u:menu")]]))


async def ask_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["await"] = "note"
    await update.effective_message.reply_text(
        "Anything we should know? (e.g. what you're collecting). Type a note, or tap Skip.",
        reply_markup=Kbd([[Btn("Skip ➡️", callback_data="u:skipnote")], [Btn("❌ Cancel", callback_data="u:menu")]]))


async def show_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("await", None)
    flow = context.user_data.get("flow") or {}
    await update.effective_message.reply_text(confirm_text(svc_of(context), flow), parse_mode=ParseMode.HTML,
                                              reply_markup=confirm_kb())


# ---------------- my bookings ----------------

async def show_my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool) -> None:
    svc = svc_of(context)
    _clear_flow(context)
    items = svc.user_bookings(update.effective_user.id, now_of(context))
    if not items:
        await _send(update, "You have no upcoming bookings.",
                    Kbd([[Btn("📅 Book a meetup", callback_data="u:book")],
                         [Btn("⬅️ Main menu", callback_data="u:menu")]]), edit)
        return
    lines = ["<b>Your upcoming bookings</b>", ""]
    rows = []
    replaced = {b.replaces_id for b in items if b.replaces_id}
    for b in items:
        lines.append(booking_summary(svc, b))
        if b.replaces_id:
            old = svc.get_booking(b.replaces_id)
            if old:
                lines.append(f"🔁 Reschedule of #{old.id} ({fmt_day(old.day)}, {fmt_time(old.start_min)})")
        lines.append("")
        if b.replaces_id:
            rows.append([Btn(f"🚫 Cancel reschedule request #{b.id}", callback_data=f"u:cx:{b.id}")])
            continue
        row = []
        if b.id not in replaced:
            row.append(Btn(f"🔁 Reschedule #{b.id}", callback_data=f"u:rs:{b.id}"))
        else:
            lines.append(f"(#{b.id} has a reschedule request waiting for approval.)")
            lines.append("")
        row.append(Btn(f"🚫 Cancel #{b.id}", callback_data=f"u:cx:{b.id}"))
        rows.append(row)
    rows.append([Btn("📅 Book a meetup", callback_data="u:book"), Btn("⬅️ Main menu", callback_data="u:menu")])
    await _send(update, "\n".join(lines).strip(), Kbd(rows), edit)


# ---------------- callbacks ----------------

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    svc = svc_of(context)
    uid = update.effective_user.id
    await _touch(update, context)

    if action != "noop":
        await q.answer()

    if action == "help":
        await _send(update, help_text(svc), back_menu(), True)
    elif action == "book":
        await start_booking(update, context, edit=True)
    elif action == "mine":
        await show_my_bookings(update, context, edit=True)
    elif action == "pur":
        if svc.is_blocked(uid):
            await _send(update, BLOCKED_MSG, back_menu(), True)
            return
        purpose = parts[2]
        if purpose not in PURPOSES:
            return
        context.user_data["flow"] = {"mode": "new", "purpose": purpose}
        context.user_data.pop("await", None)
        await show_dates(update, context)
    elif action == "again":  # the shop cancelled this booking and asked for a new time
        b = svc.get_booking(int(parts[2]))
        if not b or b.user_id != uid:
            return
        if svc.is_blocked(uid):
            await _send(update, BLOCKED_MSG, back_menu(), True)
            return
        _clear_flow(context)
        context.user_data["flow"] = {"mode": "new", "purpose": b.purpose, "name": b.name, "reference": b.reference, "note": b.note}
        await show_dates(update, context, edit=False)
    elif action == "dates":
        await show_dates(update, context)
    elif action == "day":
        await show_slots(update, context, date.fromisoformat(parts[2]))
    elif action == "slot":
        day = date.fromisoformat(parts[2])
        start = int(parts[3])
        flow = context.user_data.get("flow")
        if not flow:
            await _send(update, "This booking session expired. Let's start again.", main_menu(is_admin_id(context, uid)), True)
            return
        slot = svc.find_slot(day, start, include_blocked=False)
        if slot is None or slot.spots_left <= 0:
            await q.answer("Sorry, that slot just filled up.", show_alert=True)
            await show_slots(update, context, day)
            return
        flow["day"] = day.isoformat()
        flow["start"] = start
        if flow.get("mode") == "resched":
            old = svc.get_booking(flow["resched_id"])
            if old:
                flow["purpose"] = old.purpose
                flow["name"] = old.name
                flow["reference"] = old.reference
                flow["note"] = old.note
            await _send(update, confirm_text(svc, flow), confirm_kb(), True)
        elif flow.get("name"):  # details kept from the booking that the shop cancelled
            await _send(update, confirm_text(svc, flow), confirm_kb(), True)
        else:
            await q.edit_message_text(
                f"🗓 {fmt_day(day)}, {fmt_time(start)} · {e(slot.location_name)}\n\nAlmost done! Next, a few details.")
            await ask_name(update, context)
    elif action == "usename":
        flow = context.user_data.get("flow")
        if not flow or context.user_data.get("await") != "name":
            return
        flow["name"] = (update.effective_user.first_name or "Guest")[:100]
        await ask_reference(update, context)
    elif action == "ref":
        flow = context.user_data.get("flow")
        if not flow or context.user_data.get("await") != "reference":
            return
        flow["reference"] = parts[2][:200]
        await ask_note(update, context)
    elif action == "skipref":
        flow = context.user_data.get("flow")
        if not flow:
            return
        flow["reference"] = None
        await ask_note(update, context)
    elif action == "skipnote":
        flow = context.user_data.get("flow")
        if not flow:
            return
        flow["note"] = None
        await show_confirm(update, context)
    elif action == "redo":
        flow = context.user_data.get("flow")
        if not flow:
            return
        if flow.get("mode") == "resched":
            await show_dates(update, context)
        else:
            await ask_name(update, context)
    elif action == "confirm":
        await do_confirm(update, context)
    elif action == "cx":
        bid = int(parts[2])
        b = svc.get_booking(bid)
        if not b or b.user_id != uid:
            return
        await _send(update, f"Cancel this booking?\n\n{booking_summary(svc, b)}",
                    Kbd([[Btn("Yes, cancel it", callback_data=f"u:cxy:{bid}")],
                         [Btn("No, keep it", callback_data="u:mine")]]), True)
    elif action == "cxy":
        await do_cancel(update, context, int(parts[2]))
    elif action == "rs":
        bid = int(parts[2])
        b = svc.get_booking(bid)
        if not b or b.user_id != uid or b.status not in ("pending", "approved"):
            await _send(update, "That booking can no longer be rescheduled.", back_menu(), True)
            return
        if svc.is_blocked(uid):
            await _send(update, BLOCKED_MSG, back_menu(), True)
            return
        if svc.pending_reschedule_for(bid):
            await _send(update, "You already have a reschedule request waiting for approval for this booking.",
                        back_menu(), True)
            return
        _clear_flow(context)
        context.user_data["flow"] = {"mode": "resched", "resched_id": bid}
        await show_dates(update, context)


async def do_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = svc_of(context)
    flow = context.user_data.get("flow")
    uid = update.effective_user.id
    if not flow or "start" not in flow or (flow.get("mode") != "resched" and not flow.get("name")):
        await _send(update, "This booking session expired. Let's start again.",
                    main_menu(is_admin_id(context, uid)), True)
        return
    day = date.fromisoformat(flow["day"])
    now = now_of(context)
    try:
        if flow.get("mode") == "resched":
            b = svc.request_reschedule(flow["resched_id"], uid, day, flow["start"], now)
        else:
            b = svc.create_booking(user_id=uid, username=update.effective_user.username,
                                   purpose=flow["purpose"], name=flow["name"],
                                   reference=flow.get("reference"), note=flow.get("note"),
                                   day=day, start_min=flow["start"], now=now)
    except BookingError as exc:
        _clear_flow(context)
        await _send(update, e(str(exc)),
                    Kbd([[Btn("📅 Book a meetup", callback_data="u:book")],
                         [Btn("🗂 My bookings", callback_data="u:mine")]]), True)
        return
    _clear_flow(context)
    from .handlers_admin import notify_admins_new_booking
    await notify_admins_new_booking(context, b)
    msg = ("✅ <b>Request sent, waiting for approval.</b>\n\n" + booking_summary(svc, b) +
           "\n\nWe'll message you here once it's approved. You can check it under My bookings.")
    await _send(update, msg, Kbd([[Btn("🗂 My bookings", callback_data="u:mine")],
                                  [Btn("⬅️ Main menu", callback_data="u:menu")]]), True)


async def do_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, bid: int) -> None:
    svc = svc_of(context)
    uid = update.effective_user.id
    b = svc.get_booking(bid)
    try:
        cancelled = svc.cancel(bid, now_of(context), by_user_id=uid)
    except BookingError as exc:
        await _send(update, e(str(exc)), back_menu(), True)
        return
    from .handlers_admin import notify_admins_cancel
    await notify_admins_cancel(context, cancelled, by_admin=False)
    text = "🚫 Your booking has been cancelled.\n\n" + booking_summary(svc, b, show_status=False)
    if len(cancelled) > 1:
        text += "\n\nYour pending reschedule request was cancelled too."
    await _send(update, text, Kbd([[Btn("📅 Book a meetup", callback_data="u:book")],
                                   [Btn("⬅️ Main menu", callback_data="u:menu")]]), True)


# ---------------- text input ----------------

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    waiting = context.user_data.get("await")
    flow = context.user_data.get("flow")
    text = (update.effective_message.text or "").strip()
    if not waiting or not flow:
        await update.effective_message.reply_text(
            "Use the menu below, or send /start.",
            reply_markup=main_menu(is_admin_id(context, update.effective_user.id)))
        return
    if waiting == "name":
        if not text:
            await update.effective_message.reply_text("Please type your name.")
            return
        flow["name"] = text[:100]
        await ask_reference(update, context)
    elif waiting == "reference":
        flow["reference"] = text[:200] or None
        await ask_note(update, context)
    elif waiting == "note":
        flow["note"] = text[:500] or None
        await show_confirm(update, context)
