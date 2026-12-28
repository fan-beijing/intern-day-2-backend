"""后台日报的 Agent 生成环节。

与第五天的对话 Agent 不同：这里没有浏览器会话，也不接 AG-UI。Worker 在独立进程里
直接调用 Microsoft Agent Framework，把后端算好的结构化统计交给模型，只让它写
「回顾」和「建议」两段文字。

数字一律来自 DailyStats，模型不数数、不猜数。返回文本经过校验才保存，
失败时抛错交给 ARQ 重试，不写「编造的成功日报」。
"""

from __future__ import annotations

import logging
import re

from app.agent_config import AgentSettings
from app.daily_report import DailyStats

logger = logging.getLogger(__name__)

AGENT_NAME = "daily-activity-summary"

INSTRUCTIONS = """你是「每日活动总结」生成器，服务一个久坐活动提醒应用。

输入是后端按数据库记录算好的一份结构化统计（JSON），你只负责写两段简短文字。

硬性要求：
1. 所有数字直接照抄输入的统计值，不要重新计算、不要估算、不要补一个没有的数字。
2. 「推迟」是操作次数，可能与完成数重叠，不要把它和活动数相加。
3. 没有任何活动记录时，回顾里要如实说「当天没有活动记录，数据不足」，不要说
   「完成 0 次」「没有久坐」或「休息得很好」这类无法从记录得出的结论。
4. 关于久坐情况，只能照抄输入里的 sedentary_note 字段。没有自报记录时它写的是
   「未记录久坐时长，无法判断实际久坐情况」，不要改成任何具体时长或医学判断。
5. 建议只给一条，简短、具体、可执行，围绕「下一次怎么安排活动」。
6. 不给疾病诊断、治疗方案、药物建议，也不给统一适用于所有人的医学提醒间隔。
7. 用简体中文，平实克制，不要使用感叹号或营销式表达。

严格按下面的格式输出，不要加标题、编号或多余空行：
回顾：<一到两句话>
建议：<一句话>
"""


class SummaryValidationError(RuntimeError):
    """模型输出不符合约定格式或与事实冲突，不能保存。"""


def build_prompt(stats: DailyStats) -> str:
    """把统计序列化为模型的唯一事实来源。"""
    import json

    return "以下是当天统计，由后端从数据库计算，请据此写回顾和建议：\n" + json.dumps(
        stats.to_dict(), ensure_ascii=False
    )


def parse_response(text: str) -> tuple[str, str]:
    """从固定格式里取回顾与建议；格式不对就失败，不做猜测性补全。"""
    if not text or not text.strip():
        raise SummaryValidationError("模型返回为空")

    review_match = re.search(r"^回顾[：:]\s*(.+)$", text, re.MULTILINE)
    advice_match = re.search(r"^建议[：:]\s*(.+)$", text, re.MULTILINE)
    if not review_match or not advice_match:
        raise SummaryValidationError("模型输出缺少「回顾」或「建议」行")

    review = review_match.group(1).strip()
    advice = advice_match.group(1).strip()
    if not review or not advice:
        raise SummaryValidationError("模型输出的回顾或建议为空")
    if len(review) > 800 or len(advice) > 400:
        raise SummaryValidationError("模型输出过长")
    return review, advice


def validate_against_stats(stats: DailyStats, review: str, advice: str) -> None:
    """校验文字里出现的活动相关数字是否与统计一致。

    模型可能把「计划 3 条」写成「完成了 3 条」。这里只检查它写出的数字有没有
    出现在统计允许的集合里；不做自然语言理解，也不追逐个词。发现可疑数字就
    判失败并重试，宁可没有日报，也不保存与记录矛盾的文字。
    """
    allowed = {
        str(stats.planned),
        str(stats.completed),
        str(stats.skipped),
        str(stats.pending),
        str(stats.postpone_operations),
    }
    # 只校验回顾：它描述的是已经发生的事实。建议说的是「下次怎么做」，
    # 里面出现「再来 2 次」这类未来数字是合理的，不能拿历史统计去卡它。
    for number in re.findall(r"(\d+)\s*(?:条|次|个)", review):
        if number not in allowed:
            raise SummaryValidationError(f"回顾里的数字 {number} 与统计不一致")

    if not stats.has_records and re.search(r"完成\s*\d|计划\s*\d|跳过\s*\d", review):
        raise SummaryValidationError("无记录时不应写出活动数量")


async def generate_summary(settings: AgentSettings, stats: DailyStats) -> tuple[str, str]:
    """调用 Agent 生成并校验。异常由 ARQ 捕获重试。"""
    from agent_framework import Agent

    from app.routers.agent import build_chat_client

    agent = Agent(
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        client=build_chat_client(settings),
    )
    result = await agent.run(build_prompt(stats))
    text = str(result)
    review, advice = parse_response(text)
    validate_against_stats(stats, review, advice)
    logger.info(
        "日报总结生成成功 task=summary date=%s planned=%d completed=%d",
        stats.report_date.isoformat(),
        stats.planned,
        stats.completed,
    )
    return review, advice
