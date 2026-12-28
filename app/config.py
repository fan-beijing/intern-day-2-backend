"""运行配置：从环境变量或仓库根目录的 .env 读取。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BASE_DIR / ".env"

load_dotenv(ENV_FILE)


class ConfigError(RuntimeError):
    """配置缺失时抛出，交由入口打印可操作的提示。"""


class Settings:
    def __init__(self) -> None:
        self.database_url = os.getenv(
            "DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'app.db'}"
        )
        self.session_ttl_minutes = int(os.getenv("SESSION_TTL_MINUTES", "120"))
        self.cors_origins = [
            origin.strip()
            for origin in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
            if origin.strip()
        ]
        self.seed_username = os.getenv("SEED_USERNAME", "demo")
        self.seed_password = os.getenv("SEED_PASSWORD", "")
        # 活动安排的时间只按本地墙上时间存取，出参时补上这个偏移量（默认东八区）。
        # 换时区部署时改这一个值即可，无需改动库里的数据。
        self.utc_offset_minutes = int(os.getenv("APP_UTC_OFFSET_MINUTES", "480"))
        # 第二周：队列与定时调度。日报统一按 Asia/Shanghai 计算自然日。
        self.redis_host = os.getenv("REDIS_HOST", "localhost")
        self.redis_port = int(os.getenv("REDIS_PORT", "6379"))
        self.redis_password = os.getenv("REDIS_PASSWORD", "") or None
        self.redis_database = int(os.getenv("REDIS_DATABASE", "0"))
        # 演示时把 cron 改成「每分钟」并观察一轮，结束后改回 00:05
        self.summary_cron_minute = os.getenv("SUMMARY_CRON_MINUTE", "5")
        self.summary_cron_hour = os.getenv("SUMMARY_CRON_HOUR", "0")

    def validate(self) -> None:
        if not self.seed_password:
            raise ConfigError(
                "缺少 SEED_PASSWORD 环境变量。请在仓库根目录执行 "
                "`cp .env.example .env`，并把 SEED_PASSWORD 改成自己的练习密码后重启服务。"
            )
        if len(self.seed_password) > 72:
            raise ConfigError("SEED_PASSWORD 不能超过 72 字节（bcrypt 的输入上限）。")
        if self.session_ttl_minutes <= 0:
            raise ConfigError("SESSION_TTL_MINUTES 必须是正整数。")
        if not -720 <= self.utc_offset_minutes <= 840:
            raise ConfigError("APP_UTC_OFFSET_MINUTES 必须在 -720 到 840 之间（分钟）。")
        if not 1 <= self.redis_port <= 65535:
            raise ConfigError("REDIS_PORT 必须是 1 到 65535 之间的端口号。")
        if not 0 <= self.redis_database <= 15:
            raise ConfigError("REDIS_DATABASE 必须在 0 到 15 之间。")
        # -1 是演示用的「每分钟触发」，其余为 0 到 23 的整点小时。
        # HOUR 允许 -1，所以不能用 isdigit() 这一类检查，直接按整数范围判断。
        try:
            cron_hour = int(self.summary_cron_hour)
            cron_minute = int(self.summary_cron_minute)
        except (TypeError, ValueError) as exc:
            raise ConfigError("SUMMARY_CRON_HOUR / SUMMARY_CRON_MINUTE 必须是整数。") from exc
        if cron_hour != -1 and not 0 <= cron_hour <= 23:
            raise ConfigError("SUMMARY_CRON_HOUR 必须是 0 到 23，或 -1（每分钟，演示用）。")
        if not 0 <= cron_minute <= 59:
            raise ConfigError("SUMMARY_CRON_MINUTE 必须在 0 到 59 之间。")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
