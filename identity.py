"""游客档案中的联系方式代次解析。

登记流中的一条 ``visitor`` 记录描述某位游客在某一代次上可以使用的
投递地址。新代次生效后，旧代次不再代表该游客，即使旧地址仍然能收到
报文也不能据此取得访问权。这里只维护“当前生效值”，登录与投递服务
在每次认证时都会重新核对代次。
"""
from dataclasses import dataclass
import re
from typing import Iterable


ADDRESS = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+\Z")
STATES = frozenset({"active", "disabled"})


def normalize_address(value):
    """返回用于匹配的规范地址；格式非法时抛出 ``ValueError``。"""
    if not isinstance(value, str):
        raise ValueError("联系方式应为文本")
    address = value.strip().casefold()
    if not address or len(address) > 254 or not ADDRESS.fullmatch(address):
        raise ValueError("联系方式格式无效")
    return address


@dataclass(frozen=True)
class Visitor:
    visitor: str
    address: str
    generation: int
    state: str
    seen: int
    cursor: int


@dataclass(frozen=True)
class Resolution:
    """一次地址解析的结果。

    ``outcome`` 对访客不可见，只用于内部处理与值班员查询：

    - ``unique``：恰好一个当前生效档案；
    - ``ambiguous``：地址由多个档案共同使用；
    - ``disabled``：地址只属于已停用的档案；
    - ``unknown``：没有档案使用该地址。
    """

    outcome: str
    visitor: Visitor | None = None
    matches: tuple[Visitor, ...] = ()

    @property
    def usable(self):
        return self.outcome == "unique" and self.visitor is not None


@dataclass(frozen=True)
class IdentityChange:
    previous: Visitor | None
    current: Visitor


class VisitorRegistry:
    """按观察顺序应用游客档案记录。

    记录以 ``generation`` 表示联系方式在档案中的生效代次。较晚观察到的
    更大代次会取代旧代次；同一代次的状态修正也会生效。登记的地址不是
    登录凭据本身，只是投递目的。
    """

    def __init__(self, visitors: Iterable[Visitor] = ()):
        self._current = {visitor.visitor: visitor for visitor in visitors}

    def get(self, visitor_id):
        return self._current.get(visitor_id)

    def all(self):
        return tuple(self._current.values())

    def apply(self, record, seen, cursor):
        """应用一条 ``visitor`` 记录，返回生效值是否发生变化的说明。"""
        if not isinstance(record, dict):
            raise ValueError("游客档案记录应为对象")
        visitor_id = record.get("visitor")
        address = normalize_address(record.get("address"))
        generation = record.get("generation")
        state = record.get("state")
        if not isinstance(visitor_id, str) or not visitor_id:
            raise ValueError("游客标识无效")
        if not isinstance(generation, int) or generation < 1:
            raise ValueError("联系方式代次无效")
        if state not in STATES:
            raise ValueError("档案状态无效")

        previous = self._current.get(visitor_id)
        candidate = Visitor(visitor_id, address, generation, state, int(seen), int(cursor))
        if previous is not None:
            # 迟到的旧代次记录不能覆盖已经生效的新代次。
            if candidate.generation < previous.generation:
                return None
            if (candidate.generation, candidate.seen, candidate.cursor) < (
                    previous.generation, previous.seen, previous.cursor):
                return None
        if previous == candidate:
            return None

        self._current[visitor_id] = candidate
        return IdentityChange(previous, candidate)

    def resolve(self, address):
        """解析地址，不在结果中向调用者暴露具体不可用原因。"""
        normalized = normalize_address(address)
        matches = tuple(v for v in self._current.values() if v.address == normalized)
        active = tuple(v for v in matches if v.state == "active")
        if len(active) == 1:
            return Resolution("unique", active[0], matches)
        if not active:
            return Resolution("disabled" if matches else "unknown", None, matches)
        # 多个当前生效档案共享同一地址，无法仅凭收件地址确定申请人。
        return Resolution("ambiguous", None, matches)
