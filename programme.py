"""活动席位与报名记录的权威观察。

活动流只报告结果：``hold`` 是待确认的占位，``confirm`` 是已确认名额，
``release`` 说明该名额不再保留。已确认名额始终属于记录中的游客，不因
联系方式代次变化而转移；联系的变更只影响以后能否登录。
"""
from dataclasses import dataclass

STATES = frozenset({"held", "confirmed", "released", "expired"})


@dataclass(frozen=True)
class Programme:
    programme: str
    seats: int
    address_send_limit: int
    programme_send_limit: int
    window_s: int
    quiet_from: int
    quiet_to: int
    guess_limit: int

    def in_quiet(self, now):
        return self.quiet_from <= now < self.quiet_to


@dataclass
class Booking:
    programme: str
    booking: str
    visitor: str
    state: str
    expires: int | None
    seen: int
    cursor: int

    def effective_state(self, now):
        if self.state == "held" and self.expires is not None and self.expires <= now:
            return "expired"
        return self.state

    @property
    def occupies_seat(self):
        return self.state in ("held", "confirmed")


class ProgrammeBook:
    def __init__(self):
        self.programmes = {}
        self._bookings = {}

    def programme(self, programme_id):
        return self.programmes.get(programme_id)

    def booking(self, booking_id):
        return self._bookings.get(booking_id)

    def bookings(self):
        return tuple(self._bookings.values())

    def bookings_for(self, visitor, programme=None):
        return tuple(b for b in self._bookings.values()
                     if b.visitor == visitor
                     and (programme is None or b.programme == programme))

    def apply(self, kind, record, seen, cursor):
        if not isinstance(record, dict):
            raise ValueError("活动记录应为对象")
        programme_id = record.get("programme")
        if not isinstance(programme_id, str) or not programme_id:
            raise ValueError("活动标识无效")
        if kind == "event":
            try:
                settings = Programme(
                    programme=programme_id,
                    seats=int(record["seats"]),
                    address_send_limit=int(record["address_send_limit"]),
                    programme_send_limit=int(record["programme_send_limit"]),
                    window_s=int(record["window_s"]),
                    quiet_from=int(record["quiet_from"]),
                    quiet_to=int(record["quiet_to"]),
                    guess_limit=int(record["guess_limit"]),
                )
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("活动设置不完整") from error
            if (settings.seats < 0 or settings.address_send_limit < 0
                    or settings.programme_send_limit < 0 or settings.window_s <= 0
                    or settings.quiet_from > settings.quiet_to
                    or settings.guess_limit < 1):
                raise ValueError("活动设置超出范围")
            self.programmes[programme_id] = settings
            return None

        booking_id = record.get("booking")
        visitor = record.get("visitor")
        if not isinstance(booking_id, str) or not booking_id:
            raise ValueError("名额编号无效")
        if not isinstance(visitor, str) or not visitor:
            raise ValueError("名额持有人无效")
        if kind == "hold":
            expires = record.get("expires")
            if not isinstance(expires, int):
                raise ValueError("占位到期时刻无效")
            state = "held"
        elif kind == "confirm":
            expires = None
            state = "confirmed"
        elif kind == "release":
            expires = None
            state = "released"
        else:
            raise ValueError("未知活动记录")
        booking = Booking(programme_id, booking_id, visitor, state, expires,
                          int(seen), int(cursor))
        self._bookings[booking_id] = booking
        return booking

    def preferred_booking(self, visitor, programme, now):
        """返回该游客在活动上最值得关注的记录。

        已确认优先；其次为仍有效的占位；再其次为最近一次已释放或已过期
        的记录，用于告知游客需要重新办理。
        """
        candidates = list(self.bookings_for(visitor, programme))
        if not candidates:
            return None
        for booking in candidates:
            if booking.effective_state(now) == "confirmed":
                return booking
        for booking in candidates:
            if booking.effective_state(now) == "held":
                return booking
        return max(candidates, key=lambda b: (b.seen, b.cursor))

    def occupied_seats(self, programme, now):
        used = 0
        for booking in self._bookings.values():
            if booking.programme != programme:
                continue
            if booking.state == "confirmed":
                used += 1
            elif booking.state == "held" and booking.effective_state(now) == "held":
                used += 1
        return used
