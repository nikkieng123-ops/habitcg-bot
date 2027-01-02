"""Configuration loaded only from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a whole number, got {raw!r}") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be >= {minimum}, got {value}")
    return value


def parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError as exc:
            raise RuntimeError(
                f"ADMIN_IDS must be comma-separated numeric Telegram IDs, got {part!r}"
            ) from exc
    return frozenset(ids)


def normalize_database_url(url: str | None) -> str:
    """Return a SQLAlchemy URL. Falls back to local SQLite."""
    url = (url or "").strip()
    if not url:
        return "sqlite:///./data/bot.db"
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset[int]
    database_url: str
    tz_name: str
    slot_minutes: int
    default_capacity: int
    booking_window_days: int
    min_notice_hours: int
    max_active_bookings: int

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_name)


def load_config(require_token: bool = True) -> Config:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if require_token and not token:
        raise RuntimeError("BOT_TOKEN is not set. Add it in Railway > Variables.")
    tz_name = os.environ.get("TZ", "").strip() or "Asia/Singapore"
    try:
        ZoneInfo(tz_name)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"TZ is not a valid timezone: {tz_name!r}") from exc
    return Config(
        bot_token=token,
        admin_ids=parse_admin_ids(os.environ.get("ADMIN_IDS", "")),
        database_url=normalize_database_url(os.environ.get("DATABASE_URL")),
        tz_name=tz_name,
        slot_minutes=_int_env("SLOT_MINUTES", 30, 5),
        default_capacity=_int_env("DEFAULT_CAPACITY", 5, 1),
        booking_window_days=_int_env("BOOKING_WINDOW_DAYS", 14, 1),
        min_notice_hours=_int_env("MIN_NOTICE_HOURS", 3, 0),
        max_active_bookings=_int_env("MAX_ACTIVE_BOOKINGS", 2, 1),
    )
