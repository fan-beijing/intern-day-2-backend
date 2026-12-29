"""数据模型：用户、登录会话、账目。

时间统一按「朴素 UTC」存库（SQLite 不保存时区），读取时再统一标记为 UTC，
避免出现 naive / aware 混用导致比较报错。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    """朴素 UTC 时间，供存库与比较使用。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    sessions: Mapped[list["AuthSession"]] = relationship(back_populates="user")
    entries: Mapped[list["Entry"]] = relationship(back_populates="user")
    activity_settings: Mapped["ActivitySettings | None"] = relationship(
        back_populates="user", uselist=False
    )
    activity_plans: Mapped[list["ActivityPlan"]] = relationship(back_populates="user")
    activity_events: Mapped[list["ActivityEvent"]] = relationship(back_populates="user")
    activity_templates: Mapped[list["ActivityTemplate"]] = relationship(back_populates="user")
    daily_reports: Mapped[list["DailyReport"]] = relationship(back_populates="user")


class AuthSession(Base):
    """一条记录对应一次登录；退出即删行，旧令牌立刻失效。"""

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user: Mapped[User] = relationship(back_populates="sessions")


class Entry(Base):
    """账目：金额以「分」存整数，避免浮点累加误差。"""

    __tablename__ = "entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)  # income | expense
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(20), default="其他")
    note: Mapped[str] = mapped_column(String(200), default="")
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="entries")


class ActivitySettings(Base):
    """久坐活动助手：用户的工作时段、可活动时段与提醒偏好。

    每个用户一行；时间字段统一存 'HH:MM' 字符串，便于直接阅读和排查，
    读写时由 activity_time.parse_hhmm 校验，不依赖数据库的 TIME 类型。
    """

    __tablename__ = "activity_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), unique=True, index=True, nullable=False
    )

    work_start: Mapped[str] = mapped_column(String(5), default="09:00")
    work_end: Mapped[str] = mapped_column(String(5), default="18:00")
    morning_start: Mapped[str] = mapped_column(String(5), default="10:00")
    morning_end: Mapped[str] = mapped_column(String(5), default="12:00")
    afternoon_start: Mapped[str] = mapped_column(String(5), default="14:00")
    afternoon_end: Mapped[str] = mapped_column(String(5), default="17:30")

    quiet_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    quiet_start: Mapped[str] = mapped_column(String(5), default="12:00")
    quiet_end: Mapped[str] = mapped_column(String(5), default="13:30")

    daily_target: Mapped[int] = mapped_column(Integer, default=3)

    reminders_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    remind_during_work: Mapped[bool] = mapped_column(Boolean, default=True)
    # 推迟后的默认处理：next_slot（顺延到当天下一可用时段）或 next_day（留到第二天）
    postpone_policy: Mapped[str] = mapped_column(String(16), default="next_slot")

    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="activity_settings")


class ActivityPlan(Base):
    """一条活动安排。

    计划时间用「日期 + 当天分钟数」两个字段表示，避免 SQLite 上的时区歧义；
    出参时再拼成带偏移量的 ISO 字符串。
    """

    __tablename__ = "activity_plans"
    __table_args__ = (
        # 同一用户同一天同一时刻只能有一条安排，防止重复点击或并发写入撞车
        UniqueConstraint("user_id", "scheduled_on", "scheduled_minute", name="uq_activity_slot"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    scheduled_on: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    scheduled_minute: Mapped[int] = mapped_column(Integer, nullable=False)

    activity_type: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str] = mapped_column(String(200), default="")

    status: Mapped[str] = mapped_column(String(16), default="planned", index=True)
    # 这条安排的来源：rule（按规则生成）、agent（采用助手建议）、manual（手动补一条）
    source: Mapped[str] = mapped_column(String(12), default="rule")

    postponed_from_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    postpone_count: Mapped[int] = mapped_column(Integer, default=0)
    skip_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)

    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="activity_plans")


class ActivityEvent(Base):
    """活动操作事件：完成 / 推迟 / 今天不方便，各写一行。

    第五天只保存了安排的当前状态与 postpone_count，无法回答「某一天发生了几次推迟」。
    日报需要按自然日统计操作次数，因此补这张最小事件表：不追求完整审计，只记录
    用户、动作、发生日期和发生时刻。历史安排没有事件，统计时按 0 次处理。
    """

    __tablename__ = "activity_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # 操作发生地本地自然日（Asia/Shanghai），由业务层按统一时区换算后写入
    event_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="activity_events")


class ActivityTemplate(Base):
    """用户自定义活动模板：保存常用活动，安排当天活动时复用。

    模板与活动安排之间不建外键：从模板创建活动时把标题、说明、类型复制成一条
    独立的 ActivityPlan，之后归档模板不会影响既有活动与历史统计。
    归档用 archived_at 标记，不物理删除，避免误操作丢数据。
    """

    __tablename__ = "activity_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    activity_type: Mapped[str] = mapped_column(String(16), default="stretch", nullable=False)
    title: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str] = mapped_column(String(200), default="")
    # 建议时长只作参考，用户可自行调整，不代表任何健康标准
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)

    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="activity_templates")


class DailyReport(Base):
    """每日活动总结：同一用户同一自然日只保留一行有效日报。"""

    __tablename__ = "daily_reports"
    __table_args__ = (
        UniqueConstraint("user_id", "report_date", name="uq_daily_report_user_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    report_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)

    status: Mapped[str] = mapped_column(String(16), default="generating", index=True)
    # 统计快照：存 JSON 字符串，避免为每种数字加一列；由后端计算，Agent 不参与
    stats_json: Mapped[str] = mapped_column(String(2000), default="{}")
    review: Mapped[str] = mapped_column(String(1000), default="")
    advice: Mapped[str] = mapped_column(String(500), default="")
    sedentary_note: Mapped[str] = mapped_column(String(300), default="")
    # 失败原因只写可排查的简短文本，不含堆栈、密钥或整段提示词
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)

    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="daily_reports")
