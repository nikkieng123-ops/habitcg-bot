"""Core scheduling and booking logic. No Telegram code here, so it is easy to test.

All datetimes are naive local times in the configured timezone (Asia/Singapore).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .models import (
    ACTIVE_STATUSES,
    Booking,
    Location,
    Setting,
    SlotLock,
    SlotOverride,
    User,
    WeeklyRange,
)

PURPOSES = {
    "giveaway": "Giveaway prize collection",
    "pickup": "Order pickup",
    "view": "View stock / buy on the spot",
}

SETTING_KEYS = (
    "slot_minutes",
    "default_capacity",
    "booking_window_days",
    "min_notice_hours",
    "max_active_bookings",
)

WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
WEEKDAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class BookingError(Exception):
    """A booking could not be made. The message is safe to show to the user."""


@dataclass
class Slot:
    day: date
    start_min: int
    end_min: int
    location_id: int
    location_name: str
    capacity: int
    booked: int = 0
    blocked: bool = False
    one_off: bool = False
    bookings: list[Booking] = field(default_factory=list)

    @property
    def spots_left(self) -> int:
        return max(0, self.capacity - self.booked)

    def start_dt(self) -> datetime:
        return datetime.combine(self.day, time(0)) + timedelta(minutes=self.start_min)


def fmt_time(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d}{suffix}"


def fmt_day(d: date) -> str:
    return f"{WEEKDAY_SHORT[d.weekday()]} {d.day} {d.strftime('%b')}"


def fmt_day_long(d: date) -> str:
    return f"{WEEKDAY_NAMES[d.weekday()]}, {d.day} {d.strftime('%b %Y')}"


def parse_hhmm(text: str) -> int:
    """Parse '19:00', '1900', '7pm', '7:30pm', '7.30 pm' into minutes from midnight."""
    t = text.strip().lower().replace(".", ":").replace(" ", "")
    suffix = None
    if t.endswith("am") or t.endswith("pm"):
        suffix = t[-2:]
        t = t[:-2]
    if ":" in t:
        hh, mm = t.split(":", 1)
    elif len(t) in (3, 4) and t.isdigit():
        hh, mm = t[:-2], t[-2:]
    else:
        hh, mm = t, "0"
    if not hh.isdigit() or not mm.isdigit():
        raise ValueError(f"Could not read the time {text!r}. Use e.g. 19:00 or 7pm.")
    h, m = int(hh), int(mm)
    if suffix:
        if not 1 <= h <= 12:
            raise ValueError(f"Invalid hour in {text!r}.")
        h = h % 12 + (12 if suffix == "pm" else 0)
    if h == 24 and m == 0:
        return 24 * 60
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Invalid time {text!r}.")
    return h * 60 + m


def parse_range(text: str) -> tuple[int, int]:
    """Parse '19:00-22:00' or '7pm-10pm'."""
    cleaned = text.strip().replace("–", "-").replace("—", "-").replace(" to ", "-")
    if "-" not in cleaned:
        raise ValueError("Use a range like 19:00-22:00.")
    a, b = cleaned.split("-", 1)
    start, end = parse_hhmm(a), parse_hhmm(b)
    if end <= start:
        raise ValueError("The end time must be after the start time.")
    return start, end


def parse_day(text: str, today: date) -> date:
    """Parse YYYY-MM-DD, DD/MM/YYYY, DD/MM, or 'today' / 'tomorrow'."""
    t = text.strip().lower()
    if t == "today":
        return today
    if t in ("tomorrow", "tmr", "tmrw"):
        return today + timedelta(days=1)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    for fmt in ("%d/%m", "%d-%m"):
        try:
            d = datetime.strptime(t, fmt).date().replace(year=today.year)
            if d < today - timedelta(days=180):
                d = d.replace(year=today.year + 1)
            return d
        except ValueError:
            pass
    raise ValueError("Use a date like 2027-01-18 or 18/01.")


class Service:
    def __init__(self, session_factory: sessionmaker, defaults: dict[str, int], tz_name: str = "Asia/Singapore"):
        self.sf = session_factory
        self.defaults = defaults
        self.tz_name = tz_name
        self._write_lock = threading.RLock()

    # ---------- settings ----------
    def get_settings(self, s: Session | None = None) -> dict[str, int]:
        own = s is None
        s = s or self.sf()
        try:
            out = dict(self.defaults)
            for row in s.scalars(select(Setting)):
                if row.key in SETTING_KEYS:
                    try:
                        out[row.key] = int(row.value)
                    except ValueError:
                        pass
            return out
        finally:
            if own:
                s.close()

    def set_setting(self, key: str, value: int) -> None:
        if key not in SETTING_KEYS:
            raise ValueError(f"Unknown setting {key}")
        with self._write_lock, self.sf() as s, s.begin():
            row = s.get(Setting, key)
            if row:
                row.value = str(value)
            else:
                s.add(Setting(key=key, value=str(value)))

    # ---------- locations ----------
    def ensure_defaults(self) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            if not s.scalar(select(func.count()).select_from(Location)):
                s.add(Location(name="Tampines East", active=True))

    def list_locations(self, include_inactive: bool = False) -> list[Location]:
        with self.sf() as s:
            q = select(Location).order_by(Location.id)
            if not include_inactive:
                q = q.where(Location.active.is_(True))
            return list(s.scalars(q))

    def add_location(self, name: str) -> Location:
        name = " ".join(name.split())[:100]
        if not name:
            raise ValueError("Location name is empty.")
        with self._write_lock, self.sf() as s, s.begin():
            existing = s.scalar(select(Location).where(func.lower(Location.name) == name.lower()))
            if existing:
                existing.active = True
                return existing
            loc = Location(name=name, active=True)
            s.add(loc)
            s.flush()
            return loc

    def set_location_active(self, location_id: int, active: bool) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            loc = s.get(Location, location_id)
            if loc:
                loc.active = active

    def rename_location(self, location_id: int, name: str) -> None:
        name = " ".join(name.split())[:100]
        if not name:
            raise ValueError("Location name is empty.")
        with self._write_lock, self.sf() as s, s.begin():
            loc = s.get(Location, location_id)
            if loc:
                loc.name = name

    def location_name(self, s: Session, location_id: int) -> str:
        loc = s.get(Location, location_id)
        return loc.name if loc else "Unknown location"

    # ---------- weekly schedule ----------
    def list_weekly(self) -> list[WeeklyRange]:
        with self.sf() as s:
            return list(s.scalars(select(WeeklyRange).order_by(WeeklyRange.weekday, WeeklyRange.start_min)))

    def add_weekly(self, weekday: int, start_min: int, end_min: int, location_id: int,
                   slot_minutes: int | None = None, capacity: int | None = None) -> WeeklyRange:
        if not 0 <= weekday <= 6:
            raise ValueError("Weekday must be 0-6.")
        if end_min <= start_min:
            raise ValueError("End must be after start.")
        with self._write_lock, self.sf() as s, s.begin():
            for r in s.scalars(select(WeeklyRange).where(WeeklyRange.weekday == weekday)):
                if start_min < r.end_min and r.start_min < end_min:
                    raise ValueError(
                        f"This overlaps an existing {WEEKDAY_NAMES[weekday]} range "
                        f"{fmt_time(r.start_min)}-{fmt_time(r.end_min)}. Remove it first."
                    )
            row = WeeklyRange(weekday=weekday, start_min=start_min, end_min=end_min,
                              location_id=location_id, slot_minutes=slot_minutes, capacity=capacity)
            s.add(row)
            s.flush()
            return row

    def delete_weekly(self, range_id: int) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            s.execute(delete(WeeklyRange).where(WeeklyRange.id == range_id))

    def clear_weekly_day(self, weekday: int) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            s.execute(delete(WeeklyRange).where(WeeklyRange.weekday == weekday))

    # ---------- overrides ----------
    def add_one_off(self, day: date, start_min: int, end_min: int, location_id: int,
                    capacity: int | None = None, slot_minutes: int | None = None) -> None:
        if end_min <= start_min:
            raise ValueError("End must be after start.")
        with self._write_lock, self.sf() as s, s.begin():
            s.add(SlotOverride(day=day, kind="add", start_min=start_min, end_min=end_min,
                               location_id=location_id, capacity=capacity, slot_minutes=slot_minutes))

    def block(self, day: date, start_min: int | None = None) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            exists = s.scalar(select(SlotOverride).where(
                SlotOverride.day == day, SlotOverride.kind == "block",
                SlotOverride.start_min.is_(None) if start_min is None else SlotOverride.start_min == start_min))
            if not exists:
                s.add(SlotOverride(day=day, kind="block", start_min=start_min))

    def unblock(self, day: date, start_min: int | None = None) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            q = delete(SlotOverride).where(SlotOverride.day == day, SlotOverride.kind == "block")
            q = q.where(SlotOverride.start_min.is_(None) if start_min is None else SlotOverride.start_min == start_min)
            s.execute(q)

    def list_blocks(self, from_day: date) -> list[SlotOverride]:
        with self.sf() as s:
            return list(s.scalars(select(SlotOverride).where(
                SlotOverride.kind == "block", SlotOverride.day >= from_day).order_by(SlotOverride.day)))

    def list_one_offs(self, from_day: date) -> list[SlotOverride]:
        with self.sf() as s:
            return list(s.scalars(select(SlotOverride).where(
                SlotOverride.kind == "add", SlotOverride.day >= from_day).order_by(SlotOverride.day, SlotOverride.start_min)))

    def delete_override(self, override_id: int) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            s.execute(delete(SlotOverride).where(SlotOverride.id == override_id))

    def set_slot_capacity(self, day: date, start_min: int, capacity: int) -> None:
        if capacity < 0:
            raise ValueError("Capacity cannot be negative.")
        with self._write_lock, self.sf() as s, s.begin():
            s.execute(delete(SlotOverride).where(
                SlotOverride.day == day, SlotOverride.kind == "capacity", SlotOverride.start_min == start_min))
            s.add(SlotOverride(day=day, kind="capacity", start_min=start_min, capacity=capacity))

    # ---------- slot generation ----------
    def _slots_for_day(self, s: Session, day: date, settings: dict[str, int]) -> list[Slot]:
        locs = {l.id: l for l in s.scalars(select(Location))}
        overrides = list(s.scalars(select(SlotOverride).where(SlotOverride.day == day).order_by(SlotOverride.id)))
        day_blocked = any(o.kind == "block" and o.start_min is None for o in overrides)
        blocked_starts = {o.start_min for o in overrides if o.kind == "block" and o.start_min is not None}
        caps = {o.start_min: o.capacity for o in overrides if o.kind == "capacity"}
        slots: dict[int, Slot] = {}

        def expand(start: int, end: int, loc_id: int, length: int | None, cap: int | None, one_off: bool) -> None:
            length = length or settings["slot_minutes"]
            cap = settings["default_capacity"] if cap is None else cap
            loc = locs.get(loc_id)
            t = start
            while t + length <= end:
                slots[t] = Slot(day=day, start_min=t, end_min=t + length, location_id=loc_id,
                                location_name=loc.name if loc else "Unknown location",
                                capacity=cap, one_off=one_off)
                t += length

        for r in s.scalars(select(WeeklyRange).where(WeeklyRange.weekday == day.weekday()).order_by(WeeklyRange.start_min)):
            loc = locs.get(r.location_id)
            if loc is not None and not loc.active:
                continue
            expand(r.start_min, r.end_min, r.location_id, r.slot_minutes, r.capacity, False)
        for o in overrides:
            if o.kind == "add" and o.start_min is not None and o.end_min is not None and o.location_id is not None:
                expand(o.start_min, o.end_min, o.location_id, o.slot_minutes, o.capacity, True)

        for start, slot in slots.items():
            if start in caps and caps[start] is not None:
                slot.capacity = caps[start]
            slot.blocked = day_blocked or start in blocked_starts

        counts = dict(s.execute(
            select(Booking.start_min, func.count()).where(
                Booking.day == day, Booking.status.in_(ACTIVE_STATUSES)).group_by(Booking.start_min)).all())
        for start, slot in slots.items():
            slot.booked = counts.get(start, 0)
        return [slots[k] for k in sorted(slots)]

    def slots_for_day(self, day: date, include_blocked: bool = False) -> list[Slot]:
        with self.sf() as s:
            settings = self.get_settings(s)
            slots = self._slots_for_day(s, day, settings)
        return slots if include_blocked else [x for x in slots if not x.blocked]

    def _bookable(self, slot: Slot, now: datetime, settings: dict[str, int]) -> bool:
        if slot.blocked or slot.spots_left <= 0:
            return False
        if slot.start_dt() <= now or slot.start_dt() < now + timedelta(hours=settings["min_notice_hours"]):
            return False
        if slot.day > now.date() + timedelta(days=settings["booking_window_days"]):
            return False
        return True

    def available_days(self, now: datetime, exclude_booking_id: int | None = None) -> list[date]:
        settings = self.get_settings()
        out = []
        for i in range(settings["booking_window_days"] + 1):
            d = now.date() + timedelta(days=i)
            if self.available_slots(d, now, exclude_booking_id):
                out.append(d)
        return out

    def available_slots(self, day: date, now: datetime, exclude_booking_id: int | None = None,
                        user_id: int | None = None) -> list[Slot]:
        settings = self.get_settings()
        slots = [x for x in self.slots_for_day(day) if self._bookable(x, now, settings)]
        if user_id is not None:
            mine = self._user_slot_keys(user_id, exclude_booking_id)
            slots = [x for x in slots if (x.day, x.start_min) not in mine]
        return slots

    def _user_slot_keys(self, user_id: int, exclude_booking_id: int | None = None) -> set[tuple[date, int]]:
        with self.sf() as s:
            rows = s.scalars(select(Booking).where(Booking.user_id == user_id, Booking.status.in_(ACTIVE_STATUSES)))
            keys = set()
            skip = set()
            if exclude_booking_id:
                skip.add(exclude_booking_id)
            for b in rows:
                if b.id in skip:
                    continue
                keys.add((b.day, b.start_min))
            return keys

    def find_slot(self, day: date, start_min: int, include_blocked: bool = True) -> Slot | None:
        for x in self.slots_for_day(day, include_blocked=include_blocked):
            if x.start_min == start_min:
                return x
        return None

    # ---------- users ----------
    def touch_user(self, telegram_id: int, username: str | None, first_name: str | None, now: datetime) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            u = s.get(User, telegram_id)
            if u is None:
                s.add(User(telegram_id=telegram_id, username=username, first_name=first_name, created_at=now))
            else:
                u.username = username
                u.first_name = first_name

    def is_blocked(self, telegram_id: int) -> bool:
        with self.sf() as s:
            u = s.get(User, telegram_id)
            return bool(u and u.blocked)

    def set_blocked(self, telegram_id: int, blocked: bool, now: datetime) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            u = s.get(User, telegram_id)
            if u is None:
                u = User(telegram_id=telegram_id, created_at=now)
                s.add(u)
            u.blocked = blocked

    def list_blocked(self) -> list[User]:
        with self.sf() as s:
            return list(s.scalars(select(User).where(User.blocked.is_(True))))

    def find_user_by_username(self, username: str) -> User | None:
        uname = username.strip().lstrip("@").lower()
        with self.sf() as s:
            return s.scalar(select(User).where(func.lower(User.username) == uname))

    # ---------- bookings ----------
    def _lock_slot(self, s: Session, day: date, start_min: int) -> None:
        """Serialise seat changes for one slot. Postgres: row lock. SQLite: write lock via UPDATE."""
        dialect = s.get_bind().dialect.name
        exists = s.get(SlotLock, (day, start_min))
        if exists is None:
            try:
                with s.begin_nested():
                    s.add(SlotLock(day=day, start_min=start_min))
                    s.flush()
            except IntegrityError:
                pass
        if dialect == "sqlite":
            # Forces SQLite to take its RESERVED write lock before we count seats.
            s.connection().exec_driver_sql(
                "UPDATE slot_locks SET start_min = start_min WHERE day = ? AND start_min = ?",
                (day.isoformat(), start_min),
            )
        else:
            s.execute(select(SlotLock).where(SlotLock.day == day, SlotLock.start_min == start_min).with_for_update())

    def _seat_count(self, s: Session, day: date, start_min: int, ignore_ids: set[int] | None = None) -> int:
        q = select(func.count()).select_from(Booking).where(
            Booking.day == day, Booking.start_min == start_min, Booking.status.in_(ACTIVE_STATUSES))
        if ignore_ids:
            q = q.where(Booking.id.notin_(ignore_ids))
        return int(s.scalar(q) or 0)

    def _check_slot_open(self, s: Session, day: date, start_min: int, now: datetime,
                         ignore_ids: set[int] | None = None) -> Slot:
        settings = self.get_settings(s)
        slot = next((x for x in self._slots_for_day(s, day, settings) if x.start_min == start_min), None)
        if slot is None or slot.blocked:
            raise BookingError("Sorry, that slot is no longer available. Please pick another time.")
        if slot.start_dt() <= now or slot.start_dt() < now + timedelta(hours=settings["min_notice_hours"]):
            raise BookingError(
                f"Sorry, bookings need at least {settings['min_notice_hours']} hours' notice. Please pick a later slot.")
        if day > now.date() + timedelta(days=settings["booking_window_days"]):
            raise BookingError(f"Sorry, you can only book up to {settings['booking_window_days']} days ahead.")
        taken = self._seat_count(s, day, start_min, ignore_ids)
        if taken >= slot.capacity:
            raise BookingError("Sorry, that slot just filled up. Please pick another time.")
        slot.booked = taken
        return slot

    def active_count(self, s: Session, user_id: int) -> int:
        """Active bookings, counting a pending reschedule together with the booking it replaces."""
        rows = list(s.scalars(select(Booking).where(Booking.user_id == user_id, Booking.status.in_(ACTIVE_STATUSES))))
        ids = {b.id for b in rows}
        return sum(1 for b in rows if not (b.replaces_id and b.replaces_id in ids))

    def create_booking(self, *, user_id: int, username: str | None, purpose: str, name: str,
                       reference: str | None, note: str | None, day: date, start_min: int,
                       now: datetime) -> Booking:
        if purpose not in PURPOSES:
            raise BookingError("Unknown purpose.")
        with self._write_lock, self.sf() as s, s.begin():
            u = s.get(User, user_id)
            if u and u.blocked:
                raise BookingError("Sorry, you can't make bookings right now. Please contact @HABITCGADMIN.")
            settings = self.get_settings(s)
            if self.active_count(s, user_id) >= settings["max_active_bookings"]:
                raise BookingError(
                    f"You already have {settings['max_active_bookings']} active booking(s). "
                    "Cancel one under My bookings first.")
            dup = s.scalar(select(Booking).where(
                Booking.user_id == user_id, Booking.day == day, Booking.start_min == start_min,
                Booking.status.in_(ACTIVE_STATUSES)))
            if dup:
                raise BookingError("You already have a booking for that slot.")
            self._lock_slot(s, day, start_min)
            slot = self._check_slot_open(s, day, start_min, now)
            b = Booking(user_id=user_id, username=username, purpose=purpose, name=name[:100],
                        reference=(reference or None), note=(note or None), day=day, start_min=start_min,
                        end_min=slot.end_min, location_id=slot.location_id, status="pending",
                        created_at=now, updated_at=now, reminder_24_sent=False, reminder_1_sent=False)
            s.add(b)
            s.flush()
            return b

    def request_reschedule(self, booking_id: int, user_id: int, day: date, start_min: int, now: datetime) -> Booking:
        """Create a pending booking for the new slot. The old booking stays until the new one is approved."""
        with self._write_lock, self.sf() as s, s.begin():
            old = s.get(Booking, booking_id)
            if old is None or old.user_id != user_id or old.status not in ACTIVE_STATUSES:
                raise BookingError("That booking can no longer be rescheduled.")
            if old.replaces_id:
                raise BookingError("This reschedule request is still waiting for approval.")
            existing = s.scalar(select(Booking).where(
                Booking.replaces_id == old.id, Booking.status == "pending"))
            if existing:
                raise BookingError("You already have a reschedule request waiting for approval for this booking.")
            if (old.day, old.start_min) == (day, start_min):
                raise BookingError("That's the same slot as your current booking.")
            dup = s.scalar(select(Booking).where(
                Booking.user_id == user_id, Booking.day == day, Booking.start_min == start_min,
                Booking.status.in_(ACTIVE_STATUSES)))
            if dup:
                raise BookingError("You already have a booking for that slot.")
            self._lock_slot(s, day, start_min)
            slot = self._check_slot_open(s, day, start_min, now)
            b = Booking(user_id=user_id, username=old.username, purpose=old.purpose, name=old.name,
                        reference=old.reference, note=old.note, day=day, start_min=start_min,
                        end_min=slot.end_min, location_id=slot.location_id, status="pending",
                        replaces_id=old.id, created_at=now, updated_at=now,
                        reminder_24_sent=False, reminder_1_sent=False)
            s.add(b)
            s.flush()
            return b

    def approve(self, booking_id: int, now: datetime) -> tuple[Booking, Booking | None]:
        """Approve a pending booking. Returns (booking, old booking cancelled by a reschedule or None)."""
        with self._write_lock, self.sf() as s, s.begin():
            b = s.get(Booking, booking_id)
            if b is None:
                raise BookingError("Booking not found.")
            if b.status != "pending":
                raise BookingError(f"Booking #{b.id} is already {b.status}.")
            b.status = "approved"
            b.approved_at = now
            b.updated_at = now
            start = datetime.combine(b.day, time(0)) + timedelta(minutes=b.start_min)
            # Don't send reminders whose time already passed before approval.
            b.reminder_24_sent = now >= start - timedelta(hours=24)
            b.reminder_1_sent = now >= start - timedelta(hours=1)
            old = None
            if b.replaces_id:
                old = s.get(Booking, b.replaces_id)
                if old and old.status in ACTIVE_STATUSES:
                    old.status = "cancelled"
                    old.updated_at = now
                elif old:
                    old = None
            s.flush()
            return b, old

    def reject(self, booking_id: int, now: datetime, reason: str | None = None) -> Booking:
        with self._write_lock, self.sf() as s, s.begin():
            b = s.get(Booking, booking_id)
            if b is None:
                raise BookingError("Booking not found.")
            if b.status != "pending":
                raise BookingError(f"Booking #{b.id} is already {b.status}.")
            b.status = "rejected"
            b.reject_reason = reason or None
            b.updated_at = now
            s.flush()
            return b

    def cancel(self, booking_id: int, now: datetime, by_user_id: int | None = None) -> list[Booking]:
        """Cancel a booking (and any pending reschedule of it). Returns the cancelled bookings."""
        with self._write_lock, self.sf() as s, s.begin():
            b = s.get(Booking, booking_id)
            if b is None or (by_user_id is not None and b.user_id != by_user_id):
                raise BookingError("Booking not found.")
            if b.status not in ACTIVE_STATUSES:
                raise BookingError(f"Booking #{b.id} is already {b.status}.")
            cancelled = [b]
            b.status = "cancelled"
            b.updated_at = now
            for r in s.scalars(select(Booking).where(Booking.replaces_id == b.id, Booking.status == "pending")):
                r.status = "cancelled"
                r.updated_at = now
                cancelled.append(r)
            s.flush()
            return cancelled

    def get_booking(self, booking_id: int) -> Booking | None:
        with self.sf() as s:
            return s.get(Booking, booking_id)

    def user_bookings(self, user_id: int, now: datetime) -> list[Booking]:
        with self.sf() as s:
            rows = list(s.scalars(select(Booking).where(
                Booking.user_id == user_id, Booking.status.in_(ACTIVE_STATUSES)).order_by(Booking.day, Booking.start_min)))
            return [b for b in rows if datetime.combine(b.day, time(0)) + timedelta(minutes=b.end_min) >= now]

    def pending_bookings(self) -> list[Booking]:
        with self.sf() as s:
            return list(s.scalars(select(Booking).where(Booking.status == "pending").order_by(Booking.created_at)))

    def pending_reschedule_for(self, booking_id: int) -> Booking | None:
        with self.sf() as s:
            return s.scalar(select(Booking).where(Booking.replaces_id == booking_id, Booking.status == "pending"))

    def bookings_for_slot(self, day: date, start_min: int, statuses: tuple[str, ...] = ACTIVE_STATUSES) -> list[Booking]:
        with self.sf() as s:
            return list(s.scalars(select(Booking).where(
                Booking.day == day, Booking.start_min == start_min, Booking.status.in_(statuses)).order_by(Booking.created_at)))

    def bookings_for_day(self, day: date, statuses: tuple[str, ...] = ACTIVE_STATUSES) -> list[Booking]:
        with self.sf() as s:
            return list(s.scalars(select(Booking).where(
                Booking.day == day, Booking.status.in_(statuses)).order_by(Booking.start_min, Booking.created_at)))

    def all_bookings(self) -> list[Booking]:
        with self.sf() as s:
            return list(s.scalars(select(Booking).order_by(Booking.day, Booking.start_min, Booking.id)))

    def set_admin_messages(self, booking_id: int, value: str) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            b = s.get(Booking, booking_id)
            if b:
                b.admin_messages = value

    def location_of(self, booking: Booking) -> str:
        with self.sf() as s:
            return self.location_name(s, booking.location_id)

    # ---------- reminders ----------
    def due_reminders(self, now: datetime) -> list[tuple[Booking, str]]:
        """Approved bookings whose 24h or 1h reminder is due and not yet sent."""
        out: list[tuple[Booking, str]] = []
        with self.sf() as s:
            rows = s.scalars(select(Booking).where(
                Booking.status == "approved",
                Booking.day >= now.date() - timedelta(days=1),
                Booking.day <= now.date() + timedelta(days=2)))
            for b in rows:
                start = datetime.combine(b.day, time(0)) + timedelta(minutes=b.start_min)
                if start <= now:
                    continue
                if not b.reminder_1_sent and now >= start - timedelta(hours=1):
                    out.append((b, "1h"))
                elif not b.reminder_24_sent and now >= start - timedelta(hours=24):
                    out.append((b, "24h"))
        return out

    def mark_reminder(self, booking_id: int, kind: str) -> None:
        with self._write_lock, self.sf() as s, s.begin():
            b = s.get(Booking, booking_id)
            if not b:
                return
            if kind == "1h":
                b.reminder_1_sent = True
                b.reminder_24_sent = True
            else:
                b.reminder_24_sent = True
