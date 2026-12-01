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
