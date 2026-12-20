import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from astrbot.api.star import Context
from astrbot.core.provider.provider import Provider


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_zhenxun_greeting_test"
package = type(sys)(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(PACKAGE + ".main", ROOT / "main.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def plugin():
    instance = module.ZhenxunReportPlugin.__new__(module.ZhenxunReportPlugin)
    instance.config = {"enable_ai_greeting": True}
    instance.group_umo_mapping = {"999": "other_bot:GroupMessage:999"}
    instance.holiday_api = SimpleNamespace(
        get_moyu_list_async=AsyncMock(return_value=[])
    )
    instance._get_default_greeting = Mock(return_value="预设问候语")
    instance.context = Context.__new__(Context)
    instance.context.provider_manager = SimpleNamespace(
        get_using_provider_async=AsyncMock(), get_provider_by_id=AsyncMock()
    )
    return instance


def use_provider(plugin, provider_id="selected-model", text="今天也要开心呀"):
    provider = Mock(spec=Provider)
    provider.meta.return_value = SimpleNamespace(id=provider_id)
    provider.text_chat = AsyncMock(
        return_value=SimpleNamespace(completion_text=text)
    )
    manager = plugin.context.provider_manager
    manager.get_using_provider_async.return_value = provider
    manager.get_provider_by_id.return_value = provider
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("umo", [None, "qq_a:GroupMessage:123", "qq_b:GroupMessage:456"])
async def test_greeting_uses_sdk_current_provider_for_requested_session(plugin, umo):
    provider = use_provider(plugin, provider_id=f"model-for-{umo}")

    assert await plugin._generate_greeting_text(umo=umo) == "📰 今天也要开心呀\n"

    manager = plugin.context.provider_manager
    assert manager.get_using_provider_async.await_args.kwargs["umo"] == umo
    manager.get_provider_by_id.assert_awaited_once_with(f"model-for-{umo}")
    provider.text_chat.assert_awaited_once()
    plugin._get_default_greeting.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "lookup", "generation", "empty", "long"])
async def test_greeting_failures_keep_preset_available(plugin, failure):
    provider = use_provider(plugin)
    manager = plugin.context.provider_manager
    if failure == "missing":
        manager.get_using_provider_async.return_value = None
    elif failure == "lookup":
        manager.get_using_provider_async.side_effect = RuntimeError("lookup failed")
    elif failure == "generation":
        provider.text_chat.side_effect = RuntimeError("generation failed")
    else:
        provider.text_chat.return_value.completion_text = "" if failure == "empty" else "长" * 51

    assert await plugin._generate_greeting_text("qq_a:GroupMessage:123") == "预设问候语"
    plugin._get_default_greeting.assert_called_once()


@pytest.mark.asyncio
async def test_disabled_ai_does_not_look_up_provider(plugin):
    plugin.config["enable_ai_greeting"] = False

    assert await plugin._generate_greeting_text() == "预设问候语"

    plugin.context.provider_manager.get_using_provider_async.assert_not_awaited()


def platform(platform_id, error=None):
    client = SimpleNamespace(call_action=AsyncMock(side_effect=error))
    return SimpleNamespace(
        meta=lambda: SimpleNamespace(id=platform_id, name="aiocqhttp"),
        get_client=lambda: client,
    )


@pytest.mark.asyncio
async def test_explicit_session_sends_with_its_own_platform_and_model(plugin):
    other, target = platform("other_bot"), platform("target_bot")
    plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [other, target])
    plugin._generate_greeting_text = AsyncMock(return_value="目标群问候语")
    umo = "target_bot:GroupMessage:123"

    assert await plugin._send_group_msg_via_api("123", "image", umo=umo)

    other.get_client().call_action.assert_not_awaited()
    plugin._generate_greeting_text.assert_awaited_once_with(umo=umo)
    target.get_client().call_action.assert_awaited_once_with(
        "send_group_msg", group_id=123,
        message=[
            {"type": "text", "data": {"text": "目标群问候语"}},
            {"type": "image", "data": {"file": "base64://image"}},
        ],
    )


@pytest.mark.asyncio
async def test_friend_session_uses_private_message_api(plugin):
    target = platform("target_bot")
    plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [target])
    plugin._generate_greeting_text = AsyncMock(return_value="目标私聊问候语")
    umo = "target_bot:FriendMessage:123"

    assert await plugin._send_group_msg_via_api("123", "image", umo=umo)

    plugin._generate_greeting_text.assert_awaited_once_with(umo=umo)
    target.get_client().call_action.assert_awaited_once_with(
        "send_private_msg", user_id=123,
        message=[
            {"type": "text", "data": {"text": "目标私聊问候语"}},
            {"type": "image", "data": {"file": "base64://image"}},
        ],
    )


@pytest.mark.asyncio
async def test_bare_group_id_derives_session_from_each_candidate_platform(plugin):
    first = platform("qq_a", RuntimeError("retcode=1200"))
    second = platform("qq_b")
    plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [first, second])
    plugin._generate_greeting_text = AsyncMock(return_value="问候语")

    assert await plugin._send_group_msg_via_api("123", "image")

    assert plugin._generate_greeting_text.await_args_list == [
        call(umo="qq_a:GroupMessage:123"), call(umo="qq_b:GroupMessage:123")
    ]
    second.get_client().call_action.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target,mapping,expected_umo",
    [
        ("qq_b:GroupMessage:123", {}, "qq_b:GroupMessage:123"),
        ("123", {"123": "qq_b:GroupMessage:123"}, "qq_b:GroupMessage:123"),
        ("123", {"123": "qq_b:FriendMessage:123"}, "qq_b:FriendMessage:123"),
        ("123", {}, None),
    ],
)
async def test_push_preserves_target_session(plugin, tmp_path, target, mapping, expected_umo):
    image = tmp_path / "report.png"
    image.write_bytes(b"report-image")
    plugin.group_umo_mapping = mapping
    plugin.context.get_platform_inst = Mock(return_value=platform("qq_b"))
    plugin._generate_daily_image = AsyncMock(return_value=str(image))
    plugin._send_group_msg_via_api = AsyncMock(return_value=True)

    assert await plugin._push_daily_to_groups([target])

    plugin._send_group_msg_via_api.assert_awaited_once_with(
        "123", "cmVwb3J0LWltYWdl", umo=expected_umo
    )
    assert not image.exists()


@pytest.mark.asyncio
async def test_full_session_fallback_does_not_require_learned_mapping(plugin, tmp_path):
    image = tmp_path / "report.png"
    image.write_bytes(b"report-image")
    plugin.group_umo_mapping = {}
    plugin.context.get_platform_inst = Mock(return_value=platform("qq_b"))
    plugin.context.send_message = AsyncMock(return_value=True)
    plugin._generate_daily_image = AsyncMock(return_value=str(image))
    plugin._send_group_msg_via_api = AsyncMock(return_value=False)

    assert await plugin._push_daily_to_groups(["qq_b:GroupMessage:123"])

    assert plugin.context.send_message.await_args.args[0] == "qq_b:GroupMessage:123"
    assert not image.exists()
