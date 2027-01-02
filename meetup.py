"""Joins the meetup booking package (meetup_bot/) to the shop bot: same Telegram bot, same process.

The shop reads Telegram's updates and hands over the ones about meetups. Bookings are kept in meetup.db, next to shop.db.
"""
import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ExtBot, MessageHandler, filters
from telegram.request import HTTPXRequest

from meetup_bot import handlers_admin as admin
from meetup_bot import handlers_user as user
from meetup_bot.config import Config
from meetup_bot.jobs import daily_agenda, reminder_tick
from meetup_bot.models import init_db, make_engine, make_session_factory
from meetup_bot.service import Service

log = logging.getLogger("meetup")
logging.getLogger("httpx").setLevel(logging.WARNING)  # its info lines contain the bot token

COMMANDS = {"book": user.cmd_book, "mybookings": user.cmd_mybookings, "help": user.cmd_help, "cancel": user.cmd_cancel,
            "admin": admin.cmd_admin, "agenda": admin.cmd_agenda, "pending": admin.cmd_pending, "export": admin.cmd_export,
            "block": admin.cmd_block, "unblock": admin.cmd_unblock}


class TranslatingBot(ExtBot):
    """Sends customers' booking messages in the language they chose in the shop."""

    __slots__ = ("_words",)

    async def _post(self, endpoint, data=None, **kwargs):
        if data and endpoint in ("sendMessage", "editMessageText") and data.get("chat_id"):
            markup = data.get("reply_markup")
            data["text"], markup = self._words(data["chat_id"], data["text"], markup.to_dict() if hasattr(markup, "to_dict") else markup)
            if markup:
                data["reply_markup"] = markup
        return await super()._post(endpoint, data, **kwargs)


async def on_text(update, context):
    if context.user_data.get("admin_await") and admin.is_admin(update, context):
        await admin.on_admin_text(update, context)
    else:
        await user.on_text(update, context)


async def on_error(update, context):
    log.error("Meetup booking failed", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await context.bot.send_message(update.effective_chat.id, "Something went wrong. Please try again.")
        except Exception as err:
            log.warning("Could not send the error message: %s", type(err).__name__)


class Meetups:
    def __init__(self, token, api, admins, folder, words, open_orders, setting, save_setting):
        """words(chat, text, markup) translates, open_orders(user) lists order numbers, and the last two are the shop's settings."""
        self.config = Config(bot_token=token, admin_ids=frozenset(admins), database_url=f"sqlite:///{folder / 'meetup.db'}",
                             tz_name="Asia/Singapore", slot_minutes=30, default_capacity=5, booking_window_days=14,
                             min_notice_hours=3, max_active_bookings=2)
        self.setting, self.save_setting = setting, save_setting
        engine = make_engine(self.config.database_url)
        init_db(engine)
        self.service = Service(make_session_factory(engine), {
            k: getattr(self.config, k) for k in ("slot_minutes", "default_capacity", "booking_window_days", "min_notice_hours",
                                                 "max_active_bookings")}, self.config.tz_name)
        self.service.ensure_defaults()
        bot = TranslatingBot(token, base_url=f"{api}/bot", request=HTTPXRequest(connection_pool_size=8))
        bot._words = words
        self.app = Application.builder().bot(bot).updater(None).job_queue(None).build()
        self.app.bot_data.update(config=self.config, svc=self.service, open_orders=open_orders)
        self.app.add_handler(MessageHandler(filters.ALL, user.track_user), group=-1)
        self.app.add_handler(CallbackQueryHandler(user.track_user), group=-1)
        for name, handler in COMMANDS.items():
            self.app.add_handler(CommandHandler(name, handler))
        self.app.add_handler(CallbackQueryHandler(admin.on_callback, pattern="^a:"))
        self.app.add_handler(CallbackQueryHandler(user.on_callback, pattern="^u:"))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
        self.app.add_error_handler(on_error)
        self.ready = False

    async def start(self):
        if not self.ready:
            await self.app.initialize()
            self.ready = True

    async def stop(self):
        if self.ready:
            await self.app.shutdown()

    def forget(self, user_id):
        """Leave a half-finished booking or admin question."""
        for key in ("flow", "await", "admin_await"):
            self.app.user_data[user_id].pop(key, None)

    async def take(self, update):
        """Handle one Telegram update if it is about meetups. False means it belongs to the shop."""
        query, message = update.get("callback_query"), update.get("message") or {}
        sender = ((query or message).get("from") or {}).get("id")
        if query:
            mine = query.get("data", "").startswith(("u:", "a:")) and query.get("data") != "u:menu"
            if query.get("data") == "u:menu":
                self.forget(sender)
        elif (message.get("chat") or {}).get("type") != "private" or not sender:
            return False
        else:
            text = message.get("text") or ""
            if text.startswith("/"):
                mine = text[1:].split()[:1] and text[1:].split()[0].split("@")[0].lower() in COMMANDS
                if not mine:
                    self.forget(sender)
            else:
                state = self.app.user_data[sender]
                mine = text and (state.get("await") or state.get("admin_await"))
        if not mine:
            return False
        await self.start()
        await self.app.process_update(Update.de_json(update, self.app.bot))
        return True

    async def loop(self):
        """Reminders every minute, and the day's agenda for the owner at 9am Singapore time."""
        context = SimpleNamespace(bot=self.app.bot, bot_data=self.app.bot_data)
        while True:
            try:
                await self.start()
                await reminder_tick(context)
                now = datetime.now(self.config.tz)
                today = now.date().isoformat()
                if now.hour >= 9 and self.setting("agenda_day") != today:
                    if self.setting("agenda_day") and (self.service.slots_for_day(now.date()) or self.service.bookings_for_day(now.date())
                                                       or self.service.pending_bookings()):
                        await daily_agenda(context)
                    self.save_setting("agenda_day", today)
            except Exception as err:
                log.warning("Meetup reminders: %s", type(err).__name__)
            await asyncio.sleep(60)
