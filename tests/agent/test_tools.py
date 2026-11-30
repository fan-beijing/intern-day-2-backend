"""只读工具的单元回归：身份隔离与参数边界。

这些测试不打模型，验证「关键权限和参数范围由后端代码保证」（任务说明第七节）。
"""

from __future__ import annotations

import pytest

from app.agent_identity import current_agent_user_id
from app.routers.agent import _build_month_summary_tool, _parse_month


class TestParseMonth:
    @pytest.mark.parametrize("value", ["2026-11", " 2026-01 ", None, ""])
    def test_valid(self, value: str | None) -> None:
        assert isinstance(_parse_month(value), tuple)

    @pytest.mark.parametrize(
        "value",
        [
            "2026-1",       # 旧实现会悄悄接受，必须拒绝
            "26-11",
            "2026/11",
            "2026-13",      # 月份越界
            "2026-00",
            "abc",
            "2026-11;drop",
            "9999-01",      # 年份越界
            "1999-12",
        ],
    )
    def test_invalid_returns_message(self, value: str) -> None:
        result = _parse_month(value)
        assert isinstance(result, str), f"{value!r} 应被拒绝"
        assert result  # 有可读说明


class TestToolIdentity:
    def test_no_identity_refuses(self) -> None:
        token = current_agent_user_id.set(None)
        try:
            tool = _build_month_summary_tool()
            assert "无法确认" in tool.func()
        finally:
            current_agent_user_id.reset(token)

    def test_identity_scopes_query(self) -> None:
        """工具只按 ContextVar 里的身份查库，不接受模型传入 user_id。"""
        import inspect

        tool = _build_month_summary_tool()
        # FunctionTool 是包装对象，裸函数在 .func 上
        sig = inspect.signature(tool.func)
        assert "user_id" not in sig.parameters, "工具签名不能暴露 user_id 给模型"
        assert set(sig.parameters) == {"month"}, f"工具只应暴露 month，实际 {set(sig.parameters)}"
