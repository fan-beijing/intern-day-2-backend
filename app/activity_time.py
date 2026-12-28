"""活动安排的时间工具与排程算法。

时间统一表示成「当天第几分钟」（0—1439），所有比较都在同一坐标系里做，
不引入时区库：这是一个只服务单一本地时区的练习应用，排程只关心墙上时间。

本模块不碰数据库、不读环境变量，纯函数便于单测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MINUTES_PER_DAY = 24 * 60
_MINUTES_PER_HOUR = 60
HHMM_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class TimeFormatError(ValueError):
    """时间字符串不是 HH:MM 时抛出，交给调用方转成可读的 4xx。"""


def parse_hhmm(value: str) -> int:
    """把 'HH:MM' 解析成分钟数；格式不对直接抛错，不做宽松兜底。"""
    matched = HHMM_PATTERN.match((value or "").strip())
    if not matched:
        raise TimeFormatError(f"时间格式应为 HH:MM（例如 09:30），收到 {value!r}")
    return int(matched.group(1)) * _MINUTES_PER_HOUR + int(matched.group(2))


def fmt_hhmm(minute: int) -> str:
    safe = max(0, min(MINUTES_PER_DAY - 1, int(minute)))
    return f"{safe // _MINUTES_PER_HOUR:02d}:{safe % _MINUTES_PER_HOUR:02d}"


@dataclass(frozen=True)
class Window:
    """一个可活动时段，左闭右开：10:00—12:00 表示 10:00 到 11:59。"""

    label: str
    start: int
    end: int

    @property
    def length(self) -> int:
        return max(0, self.end - self.start)

    def contains(self, minute: int) -> bool:
        return self.start <= minute < self.end


def ranges_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """判断两个不跨零点的区间是否重叠（端点相接不算重叠）。"""
    return a_start < b_end and b_start < a_end


@dataclass(frozen=True)
class DayRules:
    """某一天的全部排程约束，由用户设置换算而来。"""

    work_start: int
    work_end: int
    morning: tuple[int, int]
    afternoon: tuple[int, int]
    quiet_enabled: bool
    quiet: tuple[int, int]
    daily_target: int

    @classmethod
    def from_settings(cls, settings: object) -> "DayRules":
        """从 ORM 设置对象或任意同名属性对象构造；字段非法时抛 TimeFormatError。"""
        return cls(
            work_start=parse_hhmm(getattr(settings, "work_start")),
            work_end=parse_hhmm(getattr(settings, "work_end")),
            morning=(
                parse_hhmm(getattr(settings, "morning_start")),
                parse_hhmm(getattr(settings, "morning_end")),
            ),
            afternoon=(
                parse_hhmm(getattr(settings, "afternoon_start")),
                parse_hhmm(getattr(settings, "afternoon_end")),
            ),
            quiet_enabled=bool(getattr(settings, "quiet_enabled")),
            quiet=(
                parse_hhmm(getattr(settings, "quiet_start")),
                parse_hhmm(getattr(settings, "quiet_end")),
            ),
            daily_target=int(getattr(settings, "daily_target")),
        )

    def windows(self) -> list[Window]:
        """返回真正可排的时段：必须有正长度，且与工作时段有交集。"""
        candidates = [
            Window("上午", *self.morning),
            Window("下午", *self.afternoon),
        ]
        result: list[Window] = []
        for window in candidates:
            if window.length <= 0:
                continue
            start = max(window.start, self.work_start)
            end = min(window.end, self.work_end)
            if end - start >= 15:
                result.append(Window(window.label, start, end))
        return result

    def is_quiet(self, minute: int) -> bool:
        if not self.quiet_enabled:
            return False
        start, end = self.quiet
        if start == end:
            # 起止相同视为「没有免打扰」，避免把一整天都判成免打扰
            return False
        if start < end:
            return start <= minute < end
        # 跨零点，例如 22:00—08:00
        return minute >= start or minute < end

    def in_work_hours(self, minute: int) -> bool:
        return self.work_start <= minute < self.work_end

    def in_activity_window(self, minute: int) -> bool:
        return any(window.contains(minute) for window in self.windows())

    def is_allowed(self, minute: int) -> bool:
        """同时满足：在工作时段内、不在免打扰内、落在某个可活动时段内。"""
        return (
            self.in_work_hours(minute)
            and not self.is_quiet(minute)
            and self.in_activity_window(minute)
        )


ACTIVITY_CATALOG: tuple[dict[str, str], ...] = (
    {
        "type": "walk",
        "title": "站起来走动",
        "description": "离开座位走动一会儿，再回来继续工作。",
    },
    {
        "type": "water",
        "title": "接水或去洗手间",
        "description": "起身接杯水，顺路活动一下。",
    },
    {
        "type": "stretch",
        "title": "肩颈放松",
        "description": "缓慢转动肩颈几组，幅度以舒适为准。",
    },
    {
        "type": "stand",
        "title": "短暂站立伸展",
        "description": "站起来伸展背部和手臂，保持自然呼吸。",
    },
)

ACTIVITY_TYPES: tuple[str, ...] = tuple(item["type"] for item in ACTIVITY_CATALOG)
CATALOG_BY_TYPE = {item["type"]: item for item in ACTIVITY_CATALOG}


@dataclass(frozen=True)
class ProposedItem:
    minute: int
    activity_type: str
    title: str
    description: str
    window_label: str


def _snap(minute: int, step: int) -> int:
    """向下取整到 step 的整数倍，让建议时间落在整 5 分钟上。"""
    return (minute // step) * step


def _fits(
    minute: int,
    window: Window,
    rules: DayRules,
    occupied: set[int],
    min_gap: int,
    not_before: int | None,
    step: int,
) -> int | None:
    """从 minute 起向后找窗口内第一个可用时刻；找不到返回 None。"""
    cursor = max(minute, window.start)
    if not_before is not None:
        cursor = max(cursor, not_before)
    while cursor + 1 <= window.end:
        if rules.is_allowed(cursor) and all(abs(cursor - other) >= min_gap for other in occupied):
            return cursor
        cursor += step
    return None


def _spread_window(
    window: Window,
    count: int,
    rules: DayRules,
    occupied: set[int],
    min_gap: int,
    not_before: int | None,
    step: int,
) -> list[int]:
    """在一个窗口内均匀放 count 个点：取每个等分区间中点，冲突则顺延。"""
    if count <= 0 or window.length < 15:
        return []

    picked: list[int] = []
    span = window.end - window.start
    for index in range(count):
        raw = window.start + int(span * (index + 0.5) / count)
        target = _snap(raw, step)
        slot = _fits(target, window, rules, occupied | set(picked), min_gap, not_before, step)
        if slot is not None:
            picked.append(slot)
    return picked


def _quota(rules: DayRules, target: int) -> list[int]:
    """按窗口长度比例分配次数，余数都给最后一个窗口。"""
    windows = rules.windows()
    if not windows:
        return []
    total = sum(window.length for window in windows)
    quotas: list[int] = []
    assigned = 0
    for index, window in enumerate(windows):
        if index == len(windows) - 1:
            share = target - assigned
        else:
            share = round(target * window.length / total)
        share = max(0, min(share, target - assigned))
        quotas.append(share)
        assigned += share
    return quotas


def _fill_remaining(
    rules: DayRules,
    picked: set[int],
    count: int,
    occupied: set[int],
    min_gap: int,
    not_before: int | None,
    step: int,
) -> list[int]:
    """分配没排满时，从剩余空位里按时间先后补齐。"""
    extra: list[int] = []
    for window in rules.windows():
        if len(extra) >= count:
            break
        cursor = window.start
        if not_before is not None:
            cursor = max(cursor, not_before)
        while cursor + 1 <= window.end and len(extra) < count:
            if (
                rules.is_allowed(cursor)
                and all(abs(cursor - other) >= min_gap for other in occupied | picked | set(extra))
            ):
                extra.append(cursor)
                cursor += min_gap
            else:
                cursor += step
    return extra


def propose(
    rules: DayRules,
    *,
    target: int,
    occupied: set[int] | None = None,
    min_gap: int = 30,
    step: int = 5,
    not_before: int | None = None,
    exclude_types: frozenset[str] = frozenset(),
) -> list[ProposedItem]:
    """按用户设置生成一批待确认的活动安排（不落库）。

    - 次数按各窗口长度比例分配，窗口内均匀取点；
    - 跳过免打扰、已占用（前后 min_gap 分钟内）与 not_before 之前的时刻；
    - 某窗口排不下时由后续窗口或剩余空位补齐，仍不足则返回更少的条数，
      由调用方决定是提示用户还是接受。
    """
    if target <= 0:
        return []
    rules_windows = rules.windows()
    if not rules_windows:
        return []

    occupied = set(occupied or set())
    quotas = _quota(rules, target)

    minutes: list[int] = []
    for window, quota in zip(rules_windows, quotas, strict=False):
        minutes.extend(
            _spread_window(window, quota, rules, occupied, min_gap, not_before, step)
        )

    if len(minutes) < target:
        minutes.extend(
            _fill_remaining(
                rules,
                set(minutes),
                target - len(minutes),
                occupied,
                min_gap,
                not_before,
                step,
            )
        )

    minutes = sorted(set(minutes))[:target]

    pool = [item for item in ACTIVITY_CATALOG if item["type"] not in exclude_types]
    if not pool:
        # 当天四种活动都被跳过了，就允许重复，避免完全排不出东西
        pool = list(ACTIVITY_CATALOG)

    items: list[ProposedItem] = []
    for index, minute in enumerate(minutes):
        entry = pool[index % len(pool)]
        label = next(
            (window.label for window in rules_windows if window.contains(minute)),
            "可活动时段",
        )
        items.append(
            ProposedItem(
                minute=minute,
                activity_type=entry["type"],
                title=entry["title"],
                description=entry["description"],
                window_label=label,
            )
        )
    return items


def next_available(
    rules: DayRules,
    occupied: set[int],
    after: int,
    *,
    min_gap: int = 15,
    step: int = 5,
    min_shift: int = 15,
) -> int | None:
    """推迟用：返回 after 之后最早的可用时刻；当天排不下返回 None。

    min_shift 是「至少往后挪多少分钟」。不加这个下界的话，原时间之后的
    第一个 5 分钟整点就满足条件，用户点「推迟」只会看到时间从 14:50 变成 14:55，
    和没推迟几乎没区别。
    """
    for window in rules.windows():
        cursor = max(window.start, _snap_up(after + min_shift, step))
        while cursor + 1 <= window.end:
            if rules.is_allowed(cursor) and all(
                abs(cursor - other) >= min_gap for other in occupied
            ):
                return cursor
            cursor += step
    return None


def _snap_up(minute: int, step: int) -> int:
    remainder = minute % step
    return minute if remainder == 0 else minute + (step - remainder)


def describe_window(window: Window) -> str:
    return f"{window.label} {fmt_hhmm(window.start)}—{fmt_hhmm(window.end)}"


# ── 本地时间与带偏移量的 ISO 字符串 ──────────────────────────────────────────
# 库里只存「日期 + 分钟数」，出参时补上固定偏移量（默认 +08:00），
# 前端直接拿到带时区的时间，不需要自己猜是本地时间还是 UTC。

def local_timezone(offset_minutes: int):
    from datetime import timedelta, timezone

    return timezone(timedelta(minutes=offset_minutes))


def to_iso(scheduled_on, minute: int, offset_minutes: int) -> str:
    """把 (日期, 分钟数) 拼成 '2026-12-01T10:30:00+08:00'。"""
    from datetime import datetime

    hour, mins = divmod(minute, _MINUTES_PER_HOUR)
    moment = datetime(
        scheduled_on.year, scheduled_on.month, scheduled_on.day, hour, mins,
        tzinfo=local_timezone(offset_minutes),
    )
    return moment.isoformat()


def parse_local_datetime(value: str, offset_minutes: int) -> tuple[object, int]:
    """解析 ISO 字符串，返回 (本地日期, 当天分钟数)。

    带偏移量时先换算到本地时区再取日期，避免 '+00:00' 的 23:30 被当成前一天。
    """
    from datetime import datetime

    text = (value or "").strip()
    if not text:
        raise TimeFormatError("时间不能为空，应为 ISO 格式，例如 2026-12-01T10:30:00+08:00")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimeFormatError(f"时间格式无法解析：{value!r}，应形如 2026-12-01T10:30:00+08:00") from exc

    tz = local_timezone(offset_minutes)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    else:
        moment = moment.astimezone(tz)

    minute = moment.hour * _MINUTES_PER_HOUR + moment.minute
    return moment.date(), minute
