"""人格解析及记忆写入、检索分区回归测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import memory_operations
from memory_manager.vector_db_base import VectorInsertResult


def setup_plugin(resolver=None, selected=None, **settings):
    conversation = SimpleNamespace(persona_id=selected)
    conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
        get_conversation=AsyncMock(return_value=conversation),
    )
    context = SimpleNamespace(
        conversation_manager=conversation_manager,
        persona_manager=SimpleNamespace(resolve_selected_persona=resolver),
        get_config=Mock(
            return_value={"provider_settings": {"default_personality": "legacy"}}
        ),
    )
    plugin = SimpleNamespace(context=context, config=settings)
    event = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:user1",
        get_platform_name=lambda: "qq_official",
    )
    return plugin, event, conversation


@pytest.mark.asyncio
@pytest.mark.parametrize("filtering", [True, False])
@pytest.mark.parametrize("fallback", [True, False])
async def test_effective_default_is_independent_of_plugin_flags(filtering, fallback):
    resolver = AsyncMock(return_value=("global", {"name": "global"}, None, False))
    plugin, event, _ = setup_plugin(
        resolver, use_personality_filtering=filtering, personality_fallback=fallback
    )
    assert await memory_operations._get_persona_id(plugin, event) == "global"
    resolver.assert_awaited_once_with(
        umo=event.unified_msg_origin,
        conversation_persona_id=None,
        platform_name="qq_official",
        provider_settings={"default_personality": "legacy"},
    )


@pytest.mark.asyncio
async def test_missing_conversation_uses_effective_default():
    resolver = AsyncMock(return_value=("global", {"name": "global"}, None, False))
    plugin, event, _ = setup_plugin(resolver)
    plugin.context.conversation_manager.get_curr_conversation_id.return_value = None
    assert await memory_operations._get_persona_id(plugin, event) == "global"
    plugin.context.conversation_manager.get_conversation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [None, "[%None]", ""])
async def test_no_persona_uses_same_storage_placeholder(selected):
    plugin, event, _ = setup_plugin(
        AsyncMock(return_value=(selected, None, None, False)),
        default_persona_id_on_none="unassigned",
    )
    assert await memory_operations._get_persona_id(plugin, event) == "unassigned"


@pytest.mark.asyncio
async def test_resolution_failure_logs_and_does_not_use_stale_legacy_config(
    monkeypatch,
):
    log = Mock()
    monkeypatch.setattr(memory_operations, "logger", log)
    plugin, event, _ = setup_plugin(
        AsyncMock(side_effect=RuntimeError("resolver failed")),
        personality_fallback=True,
    )
    with pytest.raises(RuntimeError, match="resolver failed"):
        await memory_operations._get_persona_id(plugin, event)
    log.exception.assert_called_once()


@pytest.mark.asyncio
async def test_missing_persona_object_is_diagnosed(monkeypatch):
    log = Mock()
    monkeypatch.setattr(memory_operations, "logger", log)
    plugin, event, _ = setup_plugin(
        AsyncMock(return_value=("deleted", None, None, False))
    )
    assert await memory_operations._get_persona_id(plugin, event) == "deleted"
    log.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected,fallback,expected",
    [
        ("explicit", False, "explicit"),
        (None, True, "legacy"),
        (None, False, "UNKNOWN_PERSONA"),
        ("[%None]", True, "UNKNOWN_PERSONA"),
    ],
)
async def test_legacy_api_absence(selected, fallback, expected):
    plugin, event, _ = setup_plugin(selected=selected, personality_fallback=fallback)
    assert await memory_operations._get_persona_id(plugin, event) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected,resolved,forced,webchat_default,expected",
    [
        (None, "global", None, False, "global"),
        ("explicit", "explicit", None, False, "explicit"),
        ("explicit", "forced", "forced", False, "forced"),
        ("[%None]", "[%None]", None, False, "unassigned"),
        (None, "[%None]", "[%None]", False, "unassigned"),
        (None, None, None, False, "unassigned"),
        (None, "default", None, False, "default"),
        (None, "_chatui_default_", None, True, "_chatui_default_"),
    ],
)
async def test_effective_persona_is_shared_by_storage_and_search(
    selected, resolved, forced, webchat_default, expected
):
    # 只模拟核心 API 的返回值，不在测试中复制 AstrBot 的选择逻辑。
    persona = {"name": resolved} if resolved and not webchat_default else None
    resolver = AsyncMock(return_value=(resolved, persona, forced, webchat_default))
    plugin, event, _ = setup_plugin(
        resolver,
        selected=selected,
        use_personality_filtering=True,
        use_session_filtering=True,
        default_persona_id_on_none="unassigned",
    )
    if webchat_default:
        event.get_platform_name = lambda: "webchat"
    plugin.vector_db = Mock()
    plugin.vector_db.insert.return_value = VectorInsertResult(
        insert_count=1, primary_keys=["record-1"]
    )
    plugin.vector_db.search.return_value = []
    plugin.collection_name = "test"
    plugin.search_params = {}
    plugin.output_fields_for_query = []
    plugin.metrics_collector = None

    write_id = await memory_operations._get_persona_id(plugin, event)
    assert write_id == expected
    assert await memory_operations._store_summary_to_vector_db(
        plugin, write_id, event.unified_msg_origin, "summary", [0.1]
    )
    read_id = await memory_operations._get_persona_id(plugin, event)
    await memory_operations._perform_vector_db_search(
        plugin, [0.1], event.unified_msg_origin, read_id
    )

    stored = plugin.vector_db.insert.call_args.kwargs["data"][0]
    assert stored["personality_id"] == expected
    assert stored["session_id"] == event.unified_msg_origin
    filters = plugin.vector_db.search.call_args.kwargs["filters"]
    assert f'personality_id == "{expected}"' in filters
    assert f'session_id == "{event.unified_msg_origin}"' in filters
    assert resolver.await_count == 2
    for call in resolver.await_args_list:
        assert call.kwargs["conversation_persona_id"] == selected
        assert call.kwargs["platform_name"] == event.get_platform_name()


@pytest.mark.asyncio
async def test_persona_changes_and_sessions_are_not_cached():
    resolver = AsyncMock(
        side_effect=[
            ("first", {"name": "first"}, None, False),
            ("second", {"name": "second"}, None, False),
            ("global", {"name": "global"}, None, False),
        ]
    )
    plugin, event, conversation = setup_plugin(resolver, selected="first")
    assert await memory_operations._get_persona_id(plugin, event) == "first"
    conversation.persona_id = "second"
    assert await memory_operations._get_persona_id(plugin, event) == "second"
    event.unified_msg_origin = "qq:GroupMessage:group1"
    conversation.persona_id = None
    assert await memory_operations._get_persona_id(plugin, event) == "global"

    assert [
        call.kwargs["conversation_persona_id"] for call in resolver.await_args_list
    ] == ["first", "second", None]
    assert [call.kwargs["umo"] for call in resolver.await_args_list] == [
        "qq:FriendMessage:user1",
        "qq:FriendMessage:user1",
        "qq:GroupMessage:group1",
    ]
