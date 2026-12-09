import asyncio
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.api import web as plugin_web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from report_page import DeliveryStore  # noqa: E402


PACKAGE = "_zhenxun_daily_preview_test"
package = type(sys)(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(PACKAGE + ".main", ROOT / "main.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def platform(platform_id, name):
    return SimpleNamespace(
        meta=lambda: SimpleNamespace(id=platform_id, name=name),
    )


def new_plugin(tmp_path, platforms=None):
    plugin = module.ZhenxunReportPlugin.__new__(module.ZhenxunReportPlugin)
    plugin.config = {
        "render_dpr": 9,
        "max_anime_count": 8,
        "max_news_count": 10,
        "max_hotword_count": 8,
        "max_holiday_count": 5,
        "enable_scheduled_push": True,
        "scheduled_push_time": "08:00",
        "scheduled_push_groups": [],
    }
    plugin.delivery_store = DeliveryStore(tmp_path / "delivery.sqlite3")
    plugin.group_umo_mapping = {}
    plugin._preview_lock = asyncio.Lock()
    plugin._preview_cache = None
    plugin._preview_cache_seconds = 120
    plugin._next_push_at = None
    plugin._scheduler_claimed = True
    plugin._scheduler_init_task = None
    plugin.push_task = SimpleNamespace(done=lambda: False)
    plugin._scheduler_state = {
        "lock": __import__("threading").Lock(),
        "owner": plugin,
        "push_in_progress": False,
        "last_push_date": None,
    }
    platform_lookup = {item.meta().id: item for item in (platforms or [])}
    plugin.context = SimpleNamespace(
        get_platform_inst=lambda platform_id: platform_lookup.get(platform_id),
        send_message=AsyncMock(return_value=True),
    )
    plugin.template_path = ROOT / "daily_news.html"
    plugin.plugin_dir = ROOT
    return plugin


def batch():
    return {
        "batch_id": "a" * 32,
        "fetched_at": "2026-12-09T08:30:00+08:00",
        "data": (
            [{"title": "新番"}],
            ["热搜"],
            {"hitokoto": "一言", "from": "作者"},
            [{"name": "节日", "days_left": 1}],
            ["世界新闻"],
            ["科技新闻"],
        ),
        "sources": [
            {"key": "anime", "label": "今日新番", "status": "ok", "count": 1, "reason": None},
            {"key": "hotwords", "label": "B站热搜", "status": "missing", "count": 0, "reason": "没有返回可用条目"},
        ],
        "missing_sources": [
            {"key": "hotwords", "label": "B站热搜", "status": "missing", "count": 0, "reason": "没有返回可用条目"},
        ],
    }


@pytest.mark.asyncio
async def test_preview_uses_one_batch_and_merges_concurrent_requests(tmp_path):
    plugin = new_plugin(tmp_path)
    plugin._fetch_daily_batch = AsyncMock(return_value=batch())

    async def render(_data, _date_info):
        path = tmp_path / "preview.png"
        path.write_bytes(b"preview-image")
        return str(path)

    plugin._render_daily_image_from_data = AsyncMock(side_effect=render)
    first, second = await asyncio.gather(
        plugin._generate_daily_preview(),
        plugin._generate_daily_preview(),
    )

    assert plugin._fetch_daily_batch.await_count == 1
    assert plugin._render_daily_image_from_data.await_count == 1
    assert {first["cached"], second["cached"]} == {False, True}
    assert first["telegram_text"] == second["telegram_text"]
    assert first["quality"] == 6
    assert first["missing_sources"][0]["key"] == "hotwords"
    assert first["poster_data_url"] == (
        "data:" + "image/png" + ";base64,cHJldmlldy1pbWFnZQ=="
    )
    plugin.context.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_reports_missing_and_failed_sources(tmp_path):
    plugin = new_plugin(tmp_path)
    plugin.config["max_anime_count"] = 2
    plugin.bgm_api = SimpleNamespace(
        get_today_anime_async=AsyncMock(return_value=[])
    )
    plugin.bilibili_api = SimpleNamespace(
        get_hotwords_async=AsyncMock(side_effect=TimeoutError("timeout"))
    )
    plugin.hitokoto_api = SimpleNamespace(get_hitokoto_async=AsyncMock(return_value={"hitokoto": "x"}))
    plugin.holiday_api = SimpleNamespace(get_moyu_list_async=AsyncMock(return_value=[]))
    plugin.zaobao_api = SimpleNamespace(get_world_news_async=AsyncMock(return_value=["world"]))
    plugin.ithome_rss = SimpleNamespace(get_it_news_async=AsyncMock(return_value=["tech"]))

    result = await plugin._fetch_daily_batch(
        max_anime_count=2,
        max_news_count=3,
        max_hotword_count=4,
        max_holiday_count=5,
    )

    missing = {source["key"]: source for source in result["missing_sources"]}
    assert set(missing) == {"anime", "hotwords", "holidays"}
    assert missing["hotwords"]["status"] == "failed"
    assert result["data"][4] == ["world"]


def test_quality_is_clamped_and_next_run_crosses_midnight():
    assert module.ZhenxunReportPlugin._normalize_dpr(-5) == 1
    assert module.ZhenxunReportPlugin._normalize_dpr(99) == 6
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 9, 23, 50, tzinfo=tz)
    next_run, valid = module.ZhenxunReportPlugin._calculate_next_push_at(now, "00:10")
    assert valid is True
    assert next_run == datetime(2026, 12, 10, 0, 10, tzinfo=tz)


@pytest.mark.asyncio
async def test_push_records_partial_success_per_target(tmp_path):
    telegram_target = "tg_bot:FriendMessage:2002"
    qq_target = "qq_bot:GroupMessage:1001"
    plugin = new_plugin(
        tmp_path,
        [
            platform("tg_bot", "telegram"),
            platform("qq_bot", "aiocqhttp"),
        ],
    )
    plugin._generate_daily_chain = AsyncMock(return_value="telegram-chain")
    image = tmp_path / "report.png"

    async def image_report():
        image.write_bytes(b"image")
        return str(image)

    plugin._generate_daily_image = AsyncMock(side_effect=image_report)
    plugin._send_group_msg_via_api = AsyncMock(return_value=False)

    async def send(target, message):
        return target == telegram_target

    plugin.context.send_message.side_effect = send
    success = await plugin._push_daily_to_groups(
        [telegram_target, qq_target],
        plan_date="2026-12-09",
        timezone_key="UTC+08:00 · test",
        scheduled_for="2026-12-09T08:00:00+08:00",
    )

    assert success is True
    assert not image.exists()
    assert plugin.delivery_store.latest_for_target("UTC+08:00 · test", telegram_target)["status"] == "submitted"
    assert plugin.delivery_store.latest_for_target("UTC+08:00 · test", qq_target)["status"] == "failed"
    statuses = {row["status"] for row in plugin.delivery_store.recent_history()}
    assert {"submitted", "failed"} <= statuses


@pytest.mark.asyncio
async def test_reload_does_not_resend_unknown_target(tmp_path):
    target = "tg_bot:FriendMessage:2002"
    first = new_plugin(tmp_path, [platform("tg_bot", "telegram")])
    first._generate_daily_chain = AsyncMock(return_value="telegram-chain")
    first.context.send_message.side_effect = RuntimeError("connection reset")

    await first._push_daily_to_groups(
        [target],
        plan_date="2026-12-09",
        timezone_key="UTC+08:00 · test",
    )
    assert first.delivery_store.latest_for_target("UTC+08:00 · test", target)["status"] == "unknown"

    reloaded = new_plugin(tmp_path, [platform("tg_bot", "telegram")])
    reloaded.delivery_store = DeliveryStore(tmp_path / "delivery.sqlite3")
    reloaded._generate_daily_chain = AsyncMock(return_value="telegram-chain")
    success = await reloaded._push_daily_to_groups(
        [target],
        plan_date="2026-12-09",
        timezone_key="UTC+08:00 · test",
    )

    assert success is False
    reloaded.context.send_message.assert_not_awaited()
    assert reloaded.delivery_store.latest_for_target("UTC+08:00 · test", target)["status"] == "skipped"


@pytest.mark.asyncio
async def test_unknown_target_can_send_on_next_plan_date(tmp_path):
    target = "tg_bot:FriendMessage:2002"
    first = new_plugin(tmp_path, [platform("tg_bot", "telegram")])
    first._generate_daily_chain = AsyncMock(return_value="chain")
    first.context.send_message.side_effect = RuntimeError("unknown")
    await first._push_daily_to_groups(
        [target],
        plan_date="2026-12-09",
        timezone_key="UTC+08:00 · test",
    )

    next_day = new_plugin(tmp_path, [platform("tg_bot", "telegram")])
    next_day.delivery_store = DeliveryStore(tmp_path / "delivery.sqlite3")
    next_day._generate_daily_chain = AsyncMock(return_value="chain")
    assert await next_day._push_daily_to_groups(
        [target],
        plan_date="2026-12-10",
        timezone_key="UTC+08:00 · test",
    )
    next_day.context.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_qq_transport_exception_is_unknown_and_not_sent_twice(tmp_path):
    qq_target = "qq_bot:GroupMessage:1001"
    client = SimpleNamespace(call_action=AsyncMock(side_effect=RuntimeError("socket closed")))
    qq_platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="qq_bot", name="aiocqhttp"),
        platform_manager=None,
        get_client=lambda: client,
    )
    plugin = new_plugin(tmp_path, [qq_platform])
    plugin.context.platform_manager = SimpleNamespace(get_insts=lambda: [qq_platform])
    plugin._generate_greeting_text = AsyncMock(return_value="greeting")
    plugin._generate_daily_image = AsyncMock()

    image = tmp_path / "report.png"
    image.write_bytes(b"image")

    async def image_report():
        return str(image)

    plugin._generate_daily_image.side_effect = image_report
    plugin.context.send_message = AsyncMock(return_value=True)
    assert await plugin._push_daily_to_groups(
        [qq_target],
        plan_date="2026-12-09",
        timezone_key="UTC+08:00 · test",
    ) is False

    plugin.context.send_message.assert_not_awaited()
    assert plugin.delivery_store.latest_for_target("UTC+08:00 · test", qq_target)["status"] == "unknown"


@pytest.mark.asyncio
async def test_status_route_requires_dashboard_user_and_masks_targets(tmp_path):
    plugin = new_plugin(tmp_path, [platform("qq_bot", "aiocqhttp")])
    plugin.config["scheduled_push_groups"] = ["qq_bot:GroupMessage:987654321"]
    plugin._next_push_at = datetime(
        2026, 12, 10, 8, 0,
        tzinfo=timezone(timedelta(hours=8)),
    )

    def fake_request(username):
        return SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path="/daily-report/status"),
            headers={},
            cookies={},
            client=SimpleNamespace(host="127.0.0.1"),
            query_params=SimpleNamespace(multi_items=lambda: []),
        )

    anonymous = plugin_web.PluginRequest(
        fake_request(""),
        username="",
    )
    with plugin_web.bind_request_context(anonymous):
        response = await plugin._web_daily_report_status()
    assert response.status_code == 401

    authenticated = plugin_web.PluginRequest(
        fake_request("admin"),
        username="admin",
    )
    with plugin_web.bind_request_context(authenticated):
        response = await plugin._web_daily_report_status()
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["schedule"]["next_run_at"] == "2026-12-10T08:00:00+08:00"
    assert body["targets"][0]["label"] == "QQ · 目标 …4321"
    assert "987654321" not in json.dumps(body, ensure_ascii=False)


def test_metadata_and_registered_routes_expose_daily_preview():
    metadata = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    assert "name: daily-preview" in metadata
    assert "title: 日报预览与推送" in metadata
    assert "version: 1.4.9" in metadata

    plugin = module.ZhenxunReportPlugin.__new__(module.ZhenxunReportPlugin)
    routes = []
    plugin.context = SimpleNamespace(
        register_web_api=lambda route, handler, methods, description: routes.append(
            (route, handler, methods)
        )
    )
    plugin._register_daily_report_page_api()
    assert {(route, tuple(methods)) for route, _, methods in routes} == {
        (
            "/astrbot_plugin_zhenxunribao_mod/daily-report/status",
            ("GET",),
        ),
        (
            "/astrbot_plugin_zhenxunribao_mod/daily-report/preview",
            ("POST",),
        ),
    }
