"""登录意图、验证码与短期预约资格的持久状态。

四类标识互不替代：

- 登录意图 ``login_id``：一次“我要登录”的办理，可在同一浏览器里接续，
  不随浏览器的每一次重新请求而更换；
- 会话 ``session_id``：某一次具体尝试，必绑定到发起它的登录意图与终端；
- 挑战 ``challenge``：馆方的一次发码意图，对应一条待验证的消息；
- 发送 ``send``：把某个挑战交给某个投递方的一次投递，各自编号。

验证码只能在其所属会话内、且对应的挑战仍有效时兑换一次。同一会话的
重复校验不会再多给一次预约资格。不同终端发起的尝试各自持有会话，不能
互换验证结果。
"""
from dataclasses import dataclass
import hmac
import re
import secrets
import unicodedata


CODE = re.compile(r"[0-9]{6}\Z")


def normalize_code(value):
    """去除常见空白与全角数字，返回规范验证码。"""
    if not isinstance(value, str):
        raise ValueError("验证码应为文本")
    folded = unicodedata.normalize("NFKC", value).strip().replace(" ", "")
    if not CODE.fullmatch(folded):
        raise ValueError("验证码格式无效")
    return folded


def new_id(prefix):
    return f"{prefix}-{secrets.token_hex(12)}"


@dataclass
class Challenge:
    challenge: str
    visitor: str
    address: str
    generation: int
    code: str
    created: int
    expires: int
    status: str = "pending"
    delivered_via: str | None = None
    used_by: str | None = None


@dataclass
class Session:
    session_id: str
    login_id: str
    terminal: str
    challenge: str | None
    visitor: str | None
    address: str | None
    generation: int | None
    guesses: int = 0
    status: str = "pending"
    created: int = 0
    grant: str | None = None
    # 地址无法唯一确定游客时不发码，但校验答复必须与普通错误码完全一致。
    undeliverable: bool = False


@dataclass
class Grant:
    """认证成功后的短时预约资格，独立于报名记录。"""

    grant: str
    visitor: str
    programme: str
    generation: int
    login_id: str
    session_id: str
    created: int
    expires: int
    status: str = "unused"


class LoginState:
    def __init__(self, guess_limit=4):
        self.guess_limit = guess_limit
        self.logins = {}
        self.sessions = {}
        self.challenges = {}
        self.grants = {}
        self._challenge_by_code = {}

    # -- 登录意图 -------------------------------------------------------
    def create_login(self):
        login_id = new_id("lg")
        self.logins[login_id] = {"login": login_id, "sessions": [], "status": "open"}
        return login_id

    def login(self, login_id):
        return self.logins.get(login_id)

    def login_open(self, login_id):
        return self.logins.get(login_id, {}).get("status") == "open"

    def close_login(self, login_id):
        entry = self.logins.get(login_id)
        if entry is not None:
            entry["status"] = "closed"

    # -- 会话 -----------------------------------------------------------
    def start_session(self, login_id, terminal):
        entry = self.logins.get(login_id)
        if entry is None or entry["status"] != "open":
            raise ValueError("登录意图不可用")
        if not isinstance(terminal, str) or not terminal:
            raise ValueError("终端标识无效")
        # 每个终端在同一登录意图内只有一条会话；重新请求接续该会话。
        for session_id in entry["sessions"]:
            session = self.sessions[session_id]
            if session.terminal == terminal:
                return session
        session = Session(new_id("ss"), login_id, terminal, None, None, None, None)
        self.sessions[session.session_id] = session
        entry["sessions"].append(session.session_id)
        return session

    def session(self, session_id):
        return self.sessions.get(session_id)

    def session_for(self, login_id, terminal):
        for session_id in self.logins.get(login_id, {}).get("sessions", ()):
            session = self.sessions[session_id]
            if session.terminal == terminal:
                return session
        return None

    def sessions_of(self, login_id):
        entry = self.logins.get(login_id)
        if entry is None:
            return ()
        return tuple(self.sessions[sid] for sid in entry["sessions"])

    # -- 挑战与验证码 ---------------------------------------------------
    def issue_challenge(self, session, visitor_id, address, generation, now, ttl):
        # 同一会话再次请求验证码时，作废之前尚未完成的挑战，避免旧码在
        # 别处继续有效。
        previous = self.challenges.get(session.challenge) if session.challenge else None
        if previous is not None and previous.status == "pending":
            self._retire(previous)
        code = self._fresh_code()
        challenge = Challenge(new_id("ch"), visitor_id, address, generation, code,
                              now, now + ttl)
        self.challenges[challenge.challenge] = challenge
        self._challenge_by_code[code] = challenge.challenge
        session.challenge = challenge.challenge
        session.visitor = visitor_id
        session.address = address
        session.generation = generation
        session.guesses = 0
        session.undeliverable = False
        session.status = "pending"
        return challenge

    def _fresh_code(self):
        for _ in range(100):
            code = f"{secrets.randbelow(1_000_000):06d}"
            if code not in self._challenge_by_code:
                return code
        raise RuntimeError("无法生成未使用的验证码")

    def _retire(self, challenge):
        challenge.status = "retired"
        self._challenge_by_code.pop(challenge.code, None)

    def verify(self, session, code, now, generation):
        """校验一次验证码。

        ``generation`` 是当前档案中的生效代次。返回 ``verified``、
        ``duplicate``（已在本会话成功过，不再产生新资格）、``guesses``
        （本次失败并消耗一次猜测）、``expired`` 或 ``stale``。
        """
        if session.status == "locked":
            return "locked"
        challenge = self.challenges.get(session.challenge)
        if challenge is None:
            return "guesses" if session.undeliverable else "stale"
        if challenge.status == "used":
            # 只有发起兑换的那次尝试能重复读到自己的成功结果；别的终端
            # 即使拿到同一验证码也不能借用。
            return "duplicate" if challenge.used_by == session.session_id else "stale"
        if challenge.status != "pending":
            return "stale"
        if session.generation != generation:
            # 联系方式代次已变更：已经投递到旧地址的凭据不能再产生访问。
            self._retire(challenge)
            return "stale"
        if now >= challenge.expires:
            challenge.status = "expired"
            self._challenge_by_code.pop(challenge.code, None)
            return "expired"
        if session.guesses >= self.guess_limit:
            session.status = "locked"
            return "locked"

        if not hmac.compare_digest(challenge.code, code):
            session.guesses += 1
            if session.guesses >= self.guess_limit:
                # 猜测次数用尽时挑战同时作废，验证码不能再被使用。
                session.status = "locked"
                challenge.status = "retired"
                self._challenge_by_code.pop(challenge.code, None)
            return "guesses"

        challenge.status = "used"
        challenge.used_by = session.session_id
        self._challenge_by_code.pop(challenge.code, None)
        session.status = "verified"
        return "verified"

    def retire_for(self, session):
        """作废会话当前的挑战；不用它来消耗猜测次数。"""
        challenge = self.challenges.get(session.challenge) if session.challenge else None
        if challenge is not None and challenge.status == "pending":
            self._retire(challenge)
        return challenge

    def reject_unidentifiable(self, session):
        """地址无法确定游客：不发码、不放行，且答复与错误码一致。"""
        self.retire_for(session)
        session.undeliverable = True
        session.visitor = None
        session.address = None
        session.generation = None
        session.status = "pending"

    def issue_grant(self, session, programme, now, ttl):
        if session.status != "verified" or session.grant is not None:
            return None
        grant = Grant(new_id("gr"), session.visitor, programme, session.generation,
                      session.login_id, session.session_id, now, now + ttl)
        self.grants[grant.grant] = grant
        session.grant = grant.grant
        return grant

    def grant(self, grant_id):
        return self.grants.get(grant_id)
