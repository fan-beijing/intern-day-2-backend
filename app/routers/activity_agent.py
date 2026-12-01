"""久坐活动助手的 Agent：只读工具 + 建议生成，不直接改数据。

职责边界（对应任务说明第三节）：

- Agent 能读：用户设置、当天安排、本周统计。
- Agent 能算：按规则生成一份「建议」，但不落库。
- Agent 不能写：完成/推迟/跳过、保存安排都必须由用户在页面上点按钮，
  请求打到 REST 接口，由后端业务层校验后写库。

这样即使模型给出一个落在免打扰时段的时间，最坏结果也只是建议不成立，
而不是把无效数据写进库里——保存接口会返回 409 并说明原因。

身份仍然来自 ContextVar（由已验证的 Bearer 令牌写入），模型无法指定 user id。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from fastapi import Depends, FastAPI, Request

from app.agent_config import AgentSettings
from app.agent_identity import current_agent_user_id
from app.config import settings as app_settings
from app.deps import AuthContext, get_auth_context, unauthorized

logger = logging.getLogger(__name__)

AGENT_NAME = "sedentary-activity-assistant"

AGENT_INSTRUCTIONS = """你是「久坐活动助手」，嵌在一个工作间隙活动安排应用里。

用途：根据用户自己的工作时段、免打扰时段和当天已有安排，给出简短的活动安排建议，
并回答与当天安排有关的问题。

能力范围：
1. 用户问「今天排了什么」「完成了几条」时，调用 read_today_plan 查看当天真实数据。
2. 用户问当前设置时，调用 read_settings。
3. 用户想要安排建议、说「下午比较忙」「今天只想安排两次」时，调用 suggest_plans，
   target 参数填用户希望的次数；用户没说次数就不要传，用设置里的默认值。
4. 用户问本周情况时，调用 read_week_stats。

规则：
- 所有时间、数量、状态必须来自工具返回值，不要自己推算或编造时间。
- 你只能给建议，不能替用户执行完成、推迟或跳过，也不要声称已经保存了安排。
  推荐做法是在回答末尾提示：确认后可在页面上点「采用建议」保存。
- 工具返回的提示（例如可用时段不足、工作时段已结束）要如实转述，不要当作成功。
- 不提供疾病诊断、治疗建议、药物建议或个体化健康结论；活动只描述为轻量的起身、
  接水、肩颈放松、短暂站立，不宣称任何医学效果。
- 用简体中文，语气平实，回答控制在几行内，适合小面板阅读。
"""


def _today() -> date:
    return datetime.now().date()


def _require_user() -> int | None:
    return current_agent_user_id.get()


def _build_read_today_tool():
    from agent_framework import tool as maf_tool

    @maf_tool(
        name="read_today_plan",
        description="读取当前登录用户今天的活动安排与完成情况（只读）。",
    )
    def read_today_plan() -> str:
        from app import activity_service as svc
        from app.activity_time import fmt_hhmm
        from app.db import SessionLocal

        user_id = _require_user()
        if user_id is None:
            return "无法确认当前登录身份，已拒绝查询。"

        with SessionLocal() as db:
            plans = svc.plans_on(db, user_id, _today())

        if not plans:
            return "今天还没有任何活动安排。可以让用户生成安排，或点「生成今日安排」。"

        label = {
            "planned": "待执行",
            "postponed": "已推迟待执行",
            "completed": "已完成",
            "skipped": "今天不方便",
        }
        lines = [
            f"{fmt_hhmm(p.scheduled_minute)} {p.title}（{label.get(p.status, p.status)}）"
            for p in plans
        ]
        stats = svc.day_stats(plans)
        return (
            "今天共 "
            f"{stats['total']} 条：待执行 {stats['planned']}、已完成 {stats['completed']}、"
            f"已推迟待执行 {stats['postponed']}、已跳过 {stats['skipped']}。\n"
            + "\n".join(lines)
        )

    return read_today_plan


def _build_read_settings_tool():
    from agent_framework import tool as maf_tool

    @maf_tool(
        name="read_settings",
        description="读取当前登录用户的工作时段、可活动时段、免打扰时段和每日目标次数（只读）。",
    )
    def read_settings() -> str:
        from app import activity_service as svc
        from app.activity_time import fmt_hhmm
        from app.db import SessionLocal

        user_id = _require_user()
        if user_id is None:
            return "无法确认当前登录身份，已拒绝查询。"

        with SessionLocal() as db:
            row = svc.get_settings(db, user_id)
            windows = svc.windows_payload(row)

        allowed = "、".join(
            f"{w['label']} {w['start']}—{w['end']}" for w in windows
        ) or "没有可用的活动时段"
        quiet = (
            f"{row.quiet_start}—{row.quiet_end}" if row.quiet_enabled else "未启用"
        )
        return (
            f"工作时段 {row.work_start}—{row.work_end}；可活动时段：{allowed}；"
            f"免打扰：{quiet}；每天目标 {row.daily_target} 次；"
            f"提醒{'已开启' if row.reminders_enabled else '已关闭'}。"
        )

    return read_settings


def _build_suggest_tool():
    from agent_framework import tool as maf_tool

    @maf_tool(
        name="suggest_plans",
        description=(
            "按用户设置和当天已有安排生成活动建议（只读，不保存）。"
            "target 为希望安排的次数，用户没说就省略。"
        ),
    )
    def suggest_plans(target: int | None = None) -> str:
        from app import activity_service as svc
        from app.activity_time import fmt_hhmm
        from app.db import SessionLocal

        user_id = _require_user()
        if user_id is None:
            return "无法确认当前登录身份，已拒绝计算。"

        wanted = None
        if target is not None:
            try:
                wanted = int(target)
            except (TypeError, ValueError):
                return f"次数应为 1—12 的整数，收到 {target!r}。"
            if not 1 <= wanted <= 12:
                return f"次数应在 1—12 之间，收到 {wanted}。"

        with SessionLocal() as db:
            _, items, notes = svc.propose_for_day(db, user_id, _today(), target=wanted)

        if not items:
            reason = notes[0] if notes else "今天的可用时段不足。"
            return f"没有排出建议：{reason}"

        lines = [
            f"{fmt_hhmm(item.minute)} {item.title}（{item.window_label}）"
            for item in items
        ]
        extra = ("；" + "；".join(notes)) if notes else ""
        return f"共 {len(items)} 条建议：\n" + "\n".join(lines) + extra

    return suggest_plans


def _build_week_tool():
    from agent_framework import tool as maf_tool

    @maf_tool(
        name="read_week_stats",
        description="读取本周的计划、完成、推迟、跳过数量（只读）。",
    )
    def read_week_stats() -> str:
        from app import activity_service as svc
        from app.db import SessionLocal

        user_id = _require_user()
        if user_id is None:
            return "无法确认当前登录身份，已拒绝查询。"

        with SessionLocal() as db:
            stats = svc.week_stats(db, user_id, _today())

        return (
            f"本周（{stats['week_start']} 至 {stats['week_end']}）："
            f"计划 {stats['total']} 条，完成 {stats['completed']} 条，"
            f"推迟 {stats['postponed']} 次，跳过 {stats['skipped']} 条。"
        )

    return read_week_stats


def build_agent(settings: AgentSettings):
    from agent_framework import Agent

    from app.routers.agent import build_chat_client

    return Agent(
        name=AGENT_NAME,
        instructions=AGENT_INSTRUCTIONS,
        client=build_chat_client(settings),
        tools=[
            _build_read_today_tool(),
            _build_read_settings_tool(),
            _build_suggest_tool(),
            _build_week_tool(),
        ],
    )


async def verify_agent_login(
    request: Request,
    context: AuthContext = Depends(get_auth_context),
) -> None:
    """复用 Bearer 校验：401 在进入 Agent 之前抛出，模型不会被调用。"""
    current_agent_user_id.set(context.user.id)
    request.state.ag_ui_user_id = context.user.id


def add_activity_agent_endpoint(app: FastAPI, settings: AgentSettings) -> None:
    """注册受登录保护的 AG-UI 端点 POST /agent/activity。"""
    from agent_framework_ag_ui import add_agent_framework_fastapi_endpoint

    agent = build_agent(settings)

    async def scope_resolver(request: Request) -> str:
        user_id = getattr(request.state, "ag_ui_user_id", None)
        if user_id is None:
            raise unauthorized()
        return f"ag-ui:user:{user_id}"

    add_agent_framework_fastapi_endpoint(
        app,
        agent=agent,
        path="/agent/activity",
        dependencies=[Depends(verify_agent_login)],
        authorization_scope_resolver=scope_resolver,
        tags=["agent"],
    )
    logger.info(
        "已注册 AG-UI 端点 POST /agent/activity（模型 %s，时区偏移 %s 分钟）",
        settings.model,
        app_settings.utc_offset_minutes,
    )
