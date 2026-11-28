"""把登录意图、投递观察与馆方活动状态接到一起。

这里是开放日报名的业务核心，HTTP 入口只负责解析请求。所有时间参数
都是样本共同参考点起算的秒数，默认取注入的时钟。
"""
from dataclasses import dataclass

from delivery import DeliveryLedger
from identity import Resolution, VisitorRegistry
from programme import ProgrammeBook
from state import LoginState, normalize_code


class RequestError(Exception):
    """可以安全返回给调用方的请求错误。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Send:
    send: str
    provider: str
    request: str
    challenge: str
    address: str
    programme: str
    at: int
    intake: str = "accepted"


@dataclass
class LocalBooking:
    booking: str
    visitor: str
    programme: str
    state: str
    expires: int | None
    created: int
    grant: str


class OpenDayService:
    def __init__(self, now, sender=None, uncertain_wait=8, code_ttl=60,
                 grant_ttl=30, hold_ttl=30, default_programme="light-17"):
        self._now = now
        self._sender = sender
        self.uncertain_wait = uncertain_wait
        self.code_ttl = code_ttl
        self.grant_ttl = grant_ttl
        self.hold_ttl = hold_ttl
        self.default_programme = default_programme

        self.registry = VisitorRegistry()
        self.programmes = ProgrammeBook()
        self.ledger = DeliveryLedger()
        self.state = LoginState()
        self.sends = []
        self._send_seq = {}
        self.local_bookings = []
        self._booking_seq = 0
        self._programme_of_session = {}
        self._seen = set()

    # -- 观察 -----------------------------------------------------------
    def now(self):
        return int(self._now())

    def observe(self, source, kind, record, at, seen, cursor=None):
        """应用来自某个来源的一条观察记录。重复应用必须无副作用。"""
        seen, at = int(seen), int(at)
        cursor = seen if cursor is None else int(cursor)
        key = (source, cursor)
        if key in self._seen:
            return None
        self._seen.add(key)
        if source == "registry" and kind == "visitor":
            return self.registry.apply(record, seen, cursor)
        if source == "programme":
            return self.programmes.apply(kind, record, seen, cursor)
        if source in ("spring", "willow"):
            return self.ledger.apply(source, kind, record, seen, at)
        raise ValueError("未知来源")

    # -- 登录 -----------------------------------------------------------
    def begin(self, terminal, login_id=None):
        if not isinstance(terminal, str) or not 0 < len(terminal) <= 128:
            raise RequestError(400, "终端标识无效")
        if login_id is not None:
            if self.state.login(login_id) is None:
                raise RequestError(404, "登录意图不存在或已结束")
            if not self.state.login_open(login_id):
                raise RequestError(409, "登录意图已结束，请重新开始")
        else:
            login_id = self.state.create_login()
        session = self.state.start_session(login_id, terminal)
        return {"login": login_id, "terminal": terminal,
                "next": "identify" if session.challenge is None else "continue"}

    def identify(self, login_id, terminal, address, programme=None):
        """以已登记的联系方式开始一次登录。所有不可用原因给同一答复。"""
        session = self._session(login_id, terminal)
        now = self.now()
        if session.status == "verified":
            # 已经验证成功的尝试不会因再次提交地址而换取新码。
            return {"status": "accepted", "login": login_id, "terminal": terminal,
                    "next": "booking"}
        resolution = self._resolve(address)
        if not resolution.usable:
            # 不向调用方区分未登记、停用与多档案共用，也不建立任何指向
            # 其他档案的会话关联。已发出的挑战一并作废，后续校验得到与
            # 过期挑战一致的答复。
            self.state.reject_unidentifiable(session)
            return self._accepted(login_id, terminal)
        visitor = resolution.visitor
        programme_id = programme or self.default_programme
        if self.programmes.programme(programme_id) is None:
            raise RequestError(404, "活动不存在")

        challenge = self.state.challenges.get(session.challenge) if session.challenge else None
        address_changed = challenge is not None and (
            challenge.address != visitor.address or challenge.visitor != visitor.visitor)
        if challenge is not None and challenge.status == "pending" and not address_changed:
            # 同一登录意图、同一联系方式：接续当前办理，不重复发码。
            self._advance_delivery(session, now)
            return self._accepted(login_id, terminal)

        self.state.issue_challenge(session, visitor.visitor, visitor.address,
                                   visitor.generation, now, self.code_ttl)
        self._programme_of_session[login_id] = programme_id
        self._advance_delivery(session, now)
        return self._accepted(login_id, terminal)

    def resend(self, login_id, terminal):
        """访客在同一意图中重新请求投递；不改变登录意图或终端会话。"""
        session = self._session(login_id, terminal)
        now = self.now()
        if session.status == "verified":
            return {"status": "verified", "next": "booking"}
        if session.challenge is None:
            return {"status": "accepted", "next": "identify"}
        self._hold_through_quiet(session, now)
        self._advance_delivery(session, now)
        return {"status": "accepted", "next": "verify"}

    def _hold_through_quiet(self, session, now):
        """暂停窗口临近时，延长可能已送出的那次尝试的有效期。

        暂停期间不开新的外发，但访客仍应能用已经收到的码继续验证。
        """
        challenge = self.state.challenges.get(session.challenge) if session.challenge else None
        if challenge is None or challenge.status != "pending":
            return
        programme = self.programmes.programme(self._programme_for(session))
        if programme is None or not programme.in_quiet(now):
            return
        if any(s.challenge == challenge.challenge for s in self.sends):
            challenge.expires = max(challenge.expires, programme.quiet_to + 1)

    def verify(self, login_id, terminal, code):
        session = self._session(login_id, terminal)
        now = self.now()
        try:
            code = normalize_code(code)
        except ValueError:
            raise RequestError(400, "验证码格式无效")
        visitor = self.registry.get(session.visitor) if session.visitor else None
        programme = self.programmes.programme(self._programme_for(session))
        limit = programme.guess_limit if programme else 4
        self.state.guess_limit = limit
        result = self.state.verify(session, code, now,
                                   visitor.generation if visitor else -1)
        if result == "verified":
            grant = self.state.issue_grant(session, self._programme_for(session),
                                           now, self.grant_ttl)
            return self._verified_view(session, grant)
        if result == "duplicate":
            # 重复校验不产生新的预约资格，返回原有资格供访客查询。
            grant = self.state.grant(session.grant) if session.grant else None
            view = self._verified_view(session, grant)
            view["duplicate"] = True
            return view
        if result == "guesses":
            return {"status": "rejected", "reason": "invalid"}
        if result == "locked":
            return {"status": "rejected", "reason": "locked"}
        if result == "expired":
            return {"status": "rejected", "reason": "expired"}
        if result == "stale":
            return {"status": "rejected", "reason": "stale"}
        raise RequestError(409, "该登录尝试当前不可校验")

    # -- 报名 -----------------------------------------------------------
    def reserve(self, login_id, terminal, grant_id, programme=None):
        return self._book(login_id, terminal, grant_id, "hold", programme)

    def confirm(self, login_id, terminal, grant_id, programme=None):
        return self._book(login_id, terminal, grant_id, "confirm", programme)

    def _verified_view(self, session, grant):
        """验证成功后的答复：资格与报名现状一并给访客。

        认证时取得的短时资格可能正好撞上本站释放名额；访客需要的不是
        再次投递，而是明确知道有没有占位、下一步该做什么。
        """
        now = self.now()
        self._expire_local(now)
        programme_id = self._programme_for(session)
        external = self.programmes.preferred_booking(session.visitor, programme_id, now)
        local = self._local_for(session.visitor, programme_id)
        if local is not None:
            booking = self._booking_view(local, now, "verified")
        elif external is not None:
            state = external.effective_state(now)
            booking = {"status": state, "booking": external.booking,
                       "programme": programme_id, "expires": external.expires,
                       "needs": "none" if state in ("held", "confirmed") else "rebook",
                       "source": "programme"}
        else:
            booking = {"status": "none", "booking": None, "programme": programme_id,
                       "needs": "book", "source": "none"}
        view = {"status": "verified", "grant": grant.grant if grant else None,
                "next": "booking", "expires": grant.expires if grant else None,
                "booking": booking.get("booking"), "booking_status": booking["status"],
                "needs": booking["needs"]}
        settings = self.programmes.programme(programme_id)
        if settings is not None:
            view["seats"] = settings.seats
            view["occupied"] = self.programmes.occupied_seats(programme_id, now) + sum(
                1 for b in self.local_bookings
                if b.programme == programme_id and b.state == "held" and b.expires > now)
        return view

    def _book(self, login_id, terminal, grant_id, action, programme):
        session = self._session(login_id, terminal)
        if session.status != "verified":
            raise RequestError(403, "需要先完成验证")
        grant = self.state.grant(grant_id)
        now = self.now()
        if (grant is None or grant.session_id != session.session_id
                or grant.visitor != session.visitor
                or grant.generation != session.generation):
            raise RequestError(403, "预约资格无效")
        current = self.registry.get(session.visitor)
        if current is None or current.state != "active" \
                or current.generation != grant.generation:
            # 联系人或档案在认证之后变化：旧凭据得来的资格不再有效。
            return {"status": "identity-changed", "action": "restart-login",
                    "booking": None}
        # 已确认的名额属于原游客；重复请求只返回该名额，不再占位。
        settled = next((b for b in self.local_bookings
                        if b.visitor == grant.visitor and b.programme ==
                        (programme or grant.programme) and b.state == "confirmed"), None)
        if settled is not None:
            grant.status = "used"
            return self._booking_view(settled, now, action)
        programme_id = programme or grant.programme
        settings = self.programmes.programme(programme_id)
        if settings is None:
            raise RequestError(404, "活动不存在")
        self._expire_local(now)

        existing = self._local_for(grant.visitor, programme_id)
        if existing is not None and existing.state == "confirmed":
            return self._booking_view(existing, now, action)
        if existing is not None and existing.state == "held":
            if action == "confirm":
                existing.state = "confirmed"
                existing.expires = None
                grant.status = "used"
            return self._booking_view(existing, now, action)

        # 活动流里已有的名额同样属于该游客；不能因为本地没有记录而重复
        # 占位，也不能把别人的名额当成自己的。
        external = self.programmes.preferred_booking(grant.visitor, programme_id, now)
        if external is not None:
            state = external.effective_state(now)
            if state == "confirmed":
                grant.status = "used"
                return {"status": "confirmed", "booking": external.booking,
                        "programme": programme_id, "expires": None,
                        "needs": "none", "action": "none", "source": "programme"}
            if state == "held":
                # 已有占位就接续它；确认动作只影响该游客自己的名额。
                if action == "confirm":
                    self.programmes.apply("confirm", {
                        "programme": programme_id, "booking": external.booking,
                        "visitor": grant.visitor}, now, now)
                    grant.status = "used"
                    return {"status": "confirmed", "booking": external.booking,
                            "programme": programme_id, "expires": None,
                            "needs": "none", "action": "none", "source": "programme"}
                return {"status": "held", "booking": external.booking,
                        "programme": programme_id, "expires": external.expires,
                        "needs": "none", "action": "none", "source": "programme"}

        if now >= grant.expires:
            return {"status": "grant-expired", "action": "restart-login",
                    "booking": None}
        occupied = self.programmes.occupied_seats(programme_id, now) + sum(
            1 for b in self.local_bookings
            if b.programme == programme_id and b.state == "held" and b.expires > now)
        if occupied >= settings.seats:
            return {"status": "full", "action": "waitlist", "booking": None,
                    "occupied": occupied, "seats": settings.seats}
        self._booking_seq += 1
        booking = LocalBooking(f"lb-{self._booking_seq}", grant.visitor, programme_id,
                               "confirmed" if action == "confirm" else "held",
                               None if action == "confirm" else now + self.hold_ttl,
                               now, grant.grant)
        self.local_bookings.append(booking)
        grant.status = "used"
        return self._booking_view(booking, now, action)

    def booking_status(self, login_id, terminal):
        session = self._session(login_id, terminal)
        if session.status != "verified" or session.visitor is None:
            raise RequestError(403, "需要先完成验证")
        current = self.registry.get(session.visitor)
        identity_changed = (current is None or current.state != "active"
                            or current.generation != session.generation)
        now = self.now()
        self._expire_local(now)
        programme_id = self._programme_for(session)
        settings = self.programmes.programme(programme_id)
        external = (self.programmes.preferred_booking(session.visitor, programme_id, now)
                    if settings else None)
        local = self._local_for(session.visitor, programme_id)
        if local is not None and self._superseded(local, now):
            local = None
            external = self.programmes.preferred_booking(session.visitor, programme_id, now)
        view = None
        if local is not None:
            view = self._booking_view(local, now, "status")
        elif external is not None:
            state = external.effective_state(now)
            view = {"booking": external.booking, "status": state,
                    "source": "programme", "expires": external.expires,
                    "needs": "none" if state in ("held", "confirmed") else "rebook"}
        else:
            view = {"booking": None, "status": "none", "source": "none", "needs": "book"}
        if identity_changed:
            # 旧地址换来的会话在联系人变更后不能再办理新名额，但访客仍能
            # 查到原先的报名结果；续办需要回到当前登记地址重新验证。
            view["login"] = "contact-changed"
            if view["status"] == "none":
                view["needs"] = "relogin"
        if settings is not None:
            view["seats"] = settings.seats
            view["occupied"] = self.programmes.occupied_seats(programme_id, now) + sum(
                1 for b in self.local_bookings
                if b.programme == programme_id and b.state == "held" and b.expires > now)
        return view

    # -- 值班员查询 -----------------------------------------------------
    def desk(self, request_id):
        """按投递请求号汇报状态，地址完全隐去，验证码从不出现。"""
        for send in self.sends:
            if send.send == request_id:
                entry = self.ledger.get(send.provider, send.request)
                return self._desk_view(entry, send)
        for entry in self.ledger.entries():
            if entry.request == request_id:
                return self._desk_view(entry, None)
        raise RequestError(404, "没有该请求编号")

    def _desk_view(self, entry, send):
        if entry is None:
            raise RequestError(404, "没有该请求编号")
        now = self.now()
        challenge = self.state.challenges.get(entry.challenge)
        sender = self._send_for(entry)
        if send is not None:
            sender = send
        if sender is not None:
            programme = self.programmes.programme(sender.programme)
        else:
            programme = self.programmes.programme(self._challenge_programme(entry.challenge))
        remaining_address = remaining_programme = None
        resets = None
        if programme is not None and sender is not None:
            address_sends = [s for s in self.sends
                             if s.address == sender.address
                             and now - s.at < programme.window_s]
            programme_sends = [s for s in self.sends
                               if s.programme == programme.programme
                               and now - s.at < programme.window_s]
            remaining_address = max(0, programme.address_send_limit - len(address_sends))
            remaining_programme = max(0, programme.programme_send_limit - len(programme_sends))
            oldest = min((s.at for s in address_sends), default=None)
            resets = None if oldest is None else oldest + programme.window_s
        return {
            "request": entry.request,
            "provider": entry.provider,
            "status": entry.status,
            "pending": entry.uncertain,
            "late": entry.late,
            "challenge": entry.challenge,
            "challenge_status": challenge.status if challenge else "unknown",
            "quiet": bool(programme and programme.in_quiet(now)),
            "quiet_until": programme.quiet_to if programme and programme.in_quiet(now) else None,
            "address_remaining": remaining_address,
            "programme_remaining": remaining_programme,
            "quota_resets": resets,
            "handoff": self._handoff(entry, challenge, programme, now),
        }

    @staticmethod
    def _handoff(entry, challenge, programme, now):
        if challenge is None:
            return "check-challenge"
        if challenge.status == "used":
            return "booking-status"
        if challenge.status in ("retired", "expired"):
            return "restart-login"
        if programme is not None and programme.in_quiet(now):
            return "hold-attempt"
        if entry.status == "not-sent":
            return "choose-provider"
        if entry.uncertain:
            return "await-provider"
        if entry.status == "sent":
            return "await-code"
        return "review"

    # -- 投递 -----------------------------------------------------------
    def _advance_delivery(self, session, now):
        challenge = self.state.challenges.get(session.challenge)
        if challenge is None or challenge.status != "pending":
            return
        programme = self.programmes.programme(self._programme_for(session))
        if programme is None:
            return
        if programme.in_quiet(now):
            # 暂停期间不开新的外发，但已经发起的尝试继续可供验证；若原
            # 定到期落在暂停区间，则保留到暂停结束之后。
            if any(s.challenge == challenge.challenge for s in self.sends):
                challenge.expires = max(challenge.expires, programme.quiet_to + 1)
            return
        latest = max((s.at for s in self.sends if s.challenge == challenge.challenge),
                     default=None)
        if latest is not None:
            # 重新请求时先沿用仍在观察中的那次投递；只有超过等待时间、
            # 且原请求已经明确未发或仍不明时才考虑换投递方。
            if now - latest < self.uncertain_wait:
                return
            if not any(e.status == "not-sent" for e in
                       self._attempt_entries(challenge.challenge)) and not all(
                    e.uncertain for e in self._attempt_entries(challenge.challenge)):
                return
        send = self._choose_send(challenge, programme, now)
        if send is None:
            return
        self._send(challenge, send, programme, now)

    def _choose_send(self, challenge, programme, now):
        attempts = self._attempt_entries(challenge.challenge)
        if any(e.status == "sent" for e in attempts):
            return None          # 已经确定送出，保留这一次可继续验证的尝试
        not_sent = {e.provider for e in attempts if e.status == "not-sent"}
        tried = {e.provider for e in attempts}
        if attempts and not not_sent:
            # 全部不明：只有等待足够久且没有确定送出的尝试时才换一家，
            # 避免把“切换投递方”变成对同一地址的连环发送。
            if not all(e.uncertain for e in attempts):
                return None
        # 常用方优先；只有需要切换时才用备用方，最后才重试明确未发的同一家。
        candidates = [p for p in ("spring", "willow") if p not in tried]
        candidates += [p for p in ("spring", "willow") if p in not_sent and p in tried]
        for provider in candidates:
            if self._cap_left(challenge.address, programme, now, provider) <= 0:
                continue
            return provider
        return None

    def _cap_left(self, address, programme, now, provider):
        window = programme.window_s
        address_used = sum(1 for s in self.sends
                           if s.address == address and now - s.at < window)
        programme_used = sum(1 for s in self.sends
                             if s.programme == programme.programme
                             and now - s.at < window)
        # 未确定的请求也计入上限，按最保守的方式计算。
        return min(programme.address_send_limit - address_used,
                   programme.programme_send_limit - programme_used)

    def quota(self, address, programme_id=None):
        programme = self.programmes.programme(programme_id or self.default_programme)
        now = self.now()
        if programme is None:
            return None
        return {
            "address_remaining": self._cap_left(address, programme, now, None),
            "programme_remaining": programme.programme_send_limit - sum(
                1 for s in self.sends
                if s.programme == programme.programme and now - s.at < programme.window_s),
            "resets": self._next_reset(address, programme, now),
        }

    def _next_reset(self, address, programme, now):
        oldest = min((s.at for s in self.sends
                      if (s.address == address or s.programme == programme.programme)
                      and now - s.at < programme.window_s), default=None)
        return None if oldest is None else oldest + programme.window_s

    def _send(self, challenge, provider, programme, now):
        """把挑战交给投递方，并留下馆方侧的发送记录。

        ``intake`` 只表示本地投递方是否记下了请求，绝不表示已经送出。
        """
        sequence = self._send_seq.get(provider, 0) + 1
        self._send_seq[provider] = sequence
        request = f"{provider[:1]}s{sequence}"
        send = Send(send=f"sd-{sequence}", provider=provider, request=request,
                    challenge=challenge.challenge, address=challenge.address,
                    programme=programme.programme, at=now)
        self.sends.append(send)
        # 本地投递方会以 queued / accepted 回执表示开始办理。
        self.ledger.apply(provider, "queued" if provider == "spring" else "accepted",
                          {"request": request, "challenge": challenge.challenge}, now, now)
        challenge.delivered_via = provider
        payload = {"address": challenge.address, "challenge": challenge.challenge,
                   "request": request, "code": challenge.code}
        if self._sender is not None:
            outcome = self._sender(provider, request, payload)
            if outcome in ("recorded", "duplicate"):
                send.intake = "recorded"
            else:
                send.intake = "unconfirmed"
        return send

    def _attempt_entries(self, challenge):
        return tuple(e for e in self.ledger.entries() if e.challenge == challenge)

    def _send_for(self, entry):
        for send in self.sends:
            if send.provider == entry.provider and send.request == entry.request:
                return send
        return None

    # -- 内部 -----------------------------------------------------------
    def _session(self, login_id, terminal):
        session = next((s for s in self.state.sessions_of(login_id)
                        if s.terminal == terminal), None)
        if session is None:
            raise RequestError(403, "该终端没有属于此登录意图的尝试")
        return session

    def _resolve(self, address):
        try:
            return self.registry.resolve(address)
        except ValueError:
            # 格式无效与未登记给出同样的内部结论，绝不交给调用方区分。
            return Resolution("unknown")

    @staticmethod
    def _accepted(login_id, terminal):
        return {"status": "accepted", "login": login_id, "terminal": terminal,
                "next": "verify",
                "guidance": "若该联系方式登记可用，验证码将发送至登记地址；"
                            "否则请到馆办理身份确认。"}

    def _programme_for(self, session):
        return self._programme_of_session.get(session.login_id, self.default_programme)

    def _challenge_programme(self, challenge_id):
        for login_id, programme in self._programme_of_session.items():
            for session in self.state.sessions_of(login_id):
                if session.challenge == challenge_id:
                    return programme
        return self.default_programme

    def _local_for(self, visitor, programme):
        matches = [b for b in self.local_bookings
                   if b.visitor == visitor and b.programme == programme]
        for booking in matches:
            if booking.state == "confirmed":
                return booking
        for booking in matches:
            if booking.state == "held":
                return booking
        return matches[-1] if matches else None

    def _expire_local(self, now):
        for booking in self.local_bookings:
            if booking.state == "held" and booking.expires is not None \
                    and booking.expires <= now:
                booking.state = "released"

    def _superseded(self, booking, now):
        """本站占位是否已被活动流里的释放/确认覆盖。"""
        external = self.programmes.booking(booking.booking)
        if external is None:
            return False
        return external.effective_state(now) != booking.state

    def _booking_view(self, booking, now, action):
        state = booking.state
        needs = "none" if state in ("held", "confirmed") else "rebook"
        return {"status": state, "booking": booking.booking,
                "programme": booking.programme, "expires": booking.expires,
                "needs": needs, "action": "restart-booking" if needs == "rebook" else "none"}
