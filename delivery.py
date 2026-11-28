"""将两个投递方的观察报文归并到馆方发码意图。

投递方只能证明自己收到了请求、已经送出、明确未发，或者目前不明。
``accepted`` / ``queued`` 仅表示对方开始办理，不等于送出。请求号在
每个投递方内部唯一，但两家之间的命名空间互不通用，所以必须连同投递
方一起记录。迟到的结果只能落到原请求，不会让已经失效的挑战复活。
"""
from dataclasses import dataclass, field

PROVIDERS = ("spring", "willow")
# 各投递方的原始状态到共同业务含义的映射。没有列出的状态视为不明。
STATUS = {
    "spring": {
        "queued": "accepted",
        "sent": "sent",
        "cancelled": "not-sent",
        "unknown": "unknown",
    },
    "willow": {
        "accepted": "accepted",
        "delivered-to-relay": "sent",
        "failed-before-send": "not-sent",
        "unknown": "unknown",
    },
}
# 能推进请求状态的程度；迟到的旧观察不能回退已经确定的结论。
RANK = {"accepted": 1, "unknown": 2, "sent": 3, "not-sent": 3}


@dataclass
class Delivery:
    provider: str
    request: str
    challenge: str
    status: str
    first_seen: int
    last_seen: int
    late: bool = False
    history: list = field(default_factory=list)

    @property
    def uncertain(self):
        """请求可能已经送出但尚无确定答复。"""
        return self.status in ("accepted", "unknown")

    @property
    def definitively_not_sent(self):
        return self.status == "not-sent"


class DeliveryLedger:
    """按 (投递方, 请求号) 归并状态，记录对方视角的时间顺序。"""

    def __init__(self):
        self._entries = {}
        self._last_at = {}

    def get(self, provider, request):
        return self._entries.get((provider, request))

    def entries(self):
        return tuple(self._entries.values())

    def by_challenge(self, challenge):
        return tuple(entry for entry in self._entries.values()
                     if entry.challenge == challenge)

    def apply(self, provider, kind, record, seen, at=None):
        if provider not in STATUS:
            raise ValueError("未知投递方")
        if not isinstance(record, dict):
            raise ValueError("投递记录应为对象")
        request = record.get("request")
        challenge = record.get("challenge")
        if not isinstance(request, str) or not request:
            raise ValueError("投递请求号无效")
        if not isinstance(challenge, str) or not challenge:
            raise ValueError("挑战标识无效")
        seen = int(seen)
        at = seen if at is None else int(at)
        raw = kind
        status = STATUS[provider].get(kind)
        if status is None:
            raw, status = "unknown", "unknown"

        key = (provider, request)
        entry = self._entries.get(key)
        if entry is None:
            entry = Delivery(provider, request, challenge, status, seen, seen)
            self._entries[key] = entry
            history = [(at, seen, raw, status)]
        else:
            if entry.challenge != challenge:
                raise ValueError("同一请求号引用了不同挑战")
            # 对方记录的发生时刻早于该请求已知的最新结果，说明这条结论
            # 迟到了；它只更新原请求，不能改变已经作出的决定。
            entry.late = entry.late or at < self._last_at.get(key, at)
            if RANK[status] > RANK[entry.status]:
                entry.status = status
            entry.last_seen = max(entry.last_seen, seen)
            history = entry.history + [(at, seen, raw, status)]
        entry.history = history
        self._last_at[key] = max(self._last_at.get(key, at), at)
        return entry

