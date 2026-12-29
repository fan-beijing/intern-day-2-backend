"""应用入口：装配路由、CORS，启动时建表并创建练习账号。"""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent_config import AgentSettings
from app.config import ConfigError, settings
from app.db import SessionLocal, init_db
from app.routers import activity, auth, ledger, summary
from app.seed import ensure_seed_user


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        settings.validate()
    except ConfigError as exc:
        # 直接给出可操作的指引，而不是抛一串 traceback
        print(f"[启动失败] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    init_db()
    with SessionLocal() as db:
        created = ensure_seed_user(db)
    if created:
        print(f"[启动] 已创建练习账号 {created}")
    yield


app = FastAPI(
    title="记账本 + 久坐活动助手 后端",
    version="1.1.0",
    description="登录鉴权 + 个人记账接口 + 久坐活动助手（设置、安排、周统计、Agent 建议）",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(ledger.router)
app.include_router(activity.router)
app.include_router(summary.router)

# 第三天：配置了模型密钥才注册受登录保护的 AG-UI 端点（POST /agent）。
# 第五天：活动助手用同一个开关注册第二个端点（POST /agent/activity）。
# 未配置时给出可操作提示，其余接口照常可用——这是刻意的降级，方便无凭证环境复现。
agent_settings = AgentSettings()
if agent_settings.enabled:
    problems = agent_settings.validate()
    if problems:
        print("[启动失败] " + "；".join(problems), file=sys.stderr)
        raise SystemExit(1)
    from app.routers.activity_agent import add_activity_agent_endpoint
    from app.routers.agent import add_agent_endpoint

    add_agent_endpoint(app, agent_settings)
    add_activity_agent_endpoint(app, agent_settings)
else:
    print(
        "[提示] 未设置 MODEL_API_KEY，/agent 与 /agent/activity 端点未注册。"
        "参见 .env.example「记账助手 Agent」一节。"
    )


@app.get("/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", tags=["meta"], summary="服务自述")
def root() -> dict[str, object]:
    return {
        "service": "intern-day-2-backend",
        "docs": "/docs",
        "endpoints": [
            "/auth/login",
            "/auth/me",
            "/auth/logout",
            "/ledger/entries",
            "/ledger/summary",
            "/activity/settings",
            "/activity/day",
            "/activity/day/generate",
            "/activity/suggestion",
            "/activity/templates",
            "/activity/templates/{id}",
            "/activity/templates/{id}/archive",
            "/activity/plans",
            "/activity/plans/from-template",
            "/activity/plans/{id}/complete",
            "/activity/plans/{id}/postpone",
            "/activity/plans/{id}/skip",
            "/activity/week",
            "/summary/daily",
            "/summary/daily/trigger",
            "/agent (AG-UI, 需登录)",
            "/agent/activity (AG-UI, 需登录)",
        ],
    }
