"""AstrBot 4.30 兼容性回归测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from astrbot_plugin_mnemosyne.core import initialization, memory_operations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved,expected",
    [
        (("default", {"name": "default"}, False), "default"),
        (("custom", {"name": "custom"}, False), "custom"),
        (("_chatui_default_", None, True), "_chatui_default_"),
        (("[%None]", None, False), "unassigned"),
        ((None, None, False), "unassigned"),
    ],
)
async def test_get_persona_id_supports_430_two_arg_three_tuple_resolver(
    resolved, expected
):
    """AstrBot 4.30 的 resolve_selected_persona(*, umo, platform_name) 返回 3 元组。"""
    calls: list[tuple[str, str]] = []

    async def resolver_430(*, umo: str, platform_name: str):
        calls.append((umo, platform_name))
        return resolved

    # 4.30 分支不应强依赖 conversation_manager 查询
    conversations = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(side_effect=AssertionError("should not be called")),
        get_conversation=AsyncMock(side_effect=AssertionError("should not be called")),
    )
    context = SimpleNamespace(
        conversations=conversations,
        persona_manager=SimpleNamespace(resolve_selected_persona=resolver_430),
        get_config=Mock(return_value={}),
    )
    plugin = SimpleNamespace(
        context=context, config={"default_persona_id_on_none": "unassigned"}
    )
    event = SimpleNamespace(
        unified_msg_origin="webchat:FriendMessage:s430",
        get_platform_name=lambda: "webchat",
    )

    assert await memory_operations._get_persona_id(plugin, event) == expected
    assert calls == [("webchat:FriendMessage:s430", "webchat")]


@pytest.mark.asyncio
async def test_get_persona_id_legacy_fallback_reads_430_agent_config():
    """当 resolve_selected_persona 不可用时，回退逻辑也能识别 4.30 的 agent 配置结构。"""
    conversations = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="cid-1"),
        get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id=None)),
    )
    context = SimpleNamespace(
        conversations=conversations,
        persona_manager=SimpleNamespace(),
        get_config=Mock(
            return_value={
                "agent": {
                    "runtime": "astrbot",
                    "config": {"persona": {"persona_id": "persona_from_430_cfg"}},
                }
            }
        ),
    )
    plugin = SimpleNamespace(
        context=context,
        config={"personality_fallback": True},
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:u1",
        get_platform_name=lambda: "qq_official",
    )

    assert (
        await memory_operations._get_persona_id(plugin, event) == "persona_from_430_cfg"
    )


def test_initialize_config_check_reads_430_agent_compression_max_turns():
    """AstrBot 4.30 将 agent_runner 迁移为 agent，配置校验应正确识别 max_turns。"""
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            get_config=lambda: {
                "agent": {
                    "runtime": "astrbot",
                    "config": {"compression": {"max_turns": 5}},
                }
            }
        ),
        config={"num_pairs": 10, "contexts_memory_len": 2},
    )

    with pytest.raises(ValueError, match="num_pairs"):
        initialization.initialize_config_check(plugin)

    plugin.config["num_pairs"] = 5
    initialization.initialize_config_check(plugin)


@pytest.mark.asyncio
async def test_on_llm_resp_skips_430_agent_wakeup_and_cron_events(monkeypatch):
    """合成唤醒事件 (agent_wakeup / cron) 不应进入记忆计数与总结。"""
    import astrbot_plugin_mnemosyne.main as plugin_main

    called = Mock()
    monkeypatch.setattr(plugin_main.memory_operations, "handle_on_llm_resp", called)

    plugin = plugin_main.Mnemosyne.__new__(plugin_main.Mnemosyne)
    plugin.platform_blacklist = set()

    wakeup_ev = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:u1",
        event_kind="agent_wakeup",
        get_platform_name=lambda: "qq_official",
        get_platform_id=lambda: "qq_official",
    )
    cron_ev = SimpleNamespace(
        unified_msg_origin="cron:FriendMessage:c1",
        event_kind="message",
        get_platform_name=lambda: "cron",
        get_platform_id=lambda: "cron",
    )
    resp = SimpleNamespace(completion_text="提醒完成")

    await plugin.on_llm_resp(wakeup_ev, resp)
    await plugin.on_llm_resp(cron_ev, resp)
    called.assert_not_called()


def test_metadata_yaml_declares_ai_context_category():
    root = Path(__file__).resolve().parent.parent
    meta = yaml.safe_load((root / "metadata.yaml").read_text(encoding="utf-8"))
    assert meta.get("category") == "ai_context"
