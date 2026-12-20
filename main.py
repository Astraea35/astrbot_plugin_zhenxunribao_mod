import asyncio
import base64
import os
import re
import tempfile
import time as time_module
import uuid
from datetime import datetime, timedelta, time
from threading import Lock
from urllib.request import pathname2url

import aiohttp
from jinja2 import Template
from playwright.async_api import async_playwright

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import MessageChain, filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register, StarTools
from astrbot.api.message_components import Image, Plain

from .api.bgm_api import BGMAPI
from .api.bilibili_api import BilibiliAPI
from .api.date_utils import get_current_date_info
from .api.hitokoto_api import HitokotoAPI
from .api.holiday_api import HolidayAPI
from .api.ithome_rss import ITHomeRSS
from .api.zaobao_api import ZaobaoAPI
from .report_page import DeliveryStore


@register("astrbot_plugin_zhenxunribao_mod", "Astraea35", "小真寻记者为你献上今日报道！（魔改版）", "1.4.9", "https://github.com/Astraea35/astrbot_plugin_zhenxunribao_mod")
class ZhenxunReportPlugin(Star):
    _SCHEDULER_STATE_ATTR = '_astrbot_zhenxunribao_mod_scheduler_state'

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        self.template_path = os.path.join(plugin_dir, "daily_news.html")
        self.plugin_dir = plugin_dir

        # 读取代理和重试配置
        self.http_proxy = config.get("http_proxy", "")
        self.https_proxy = config.get("https_proxy", "")
        self.retry_times = config.get("retry_times", 3)

        # 创建共享的 aiohttp ClientSession
        self.http_session = aiohttp.ClientSession()

        api_token = config.get("api_token", "")
        self._init_api_instances(api_token, self.http_session)

        self.push_task = None
        self._scheduler_init_task = None
        self._scheduler_claimed = False
        self._scheduler_state = self._get_scheduler_state()
        self._next_push_at = None
        self._scheduler_timezone = self._local_timezone_key()
        self._scheduler_active_time = None
        self._scheduler_active_targets = None
        self._preview_lock = asyncio.Lock()
        self._preview_cache = None
        self._preview_cache_seconds = 120
        self._preview_last_error = None
        self.delivery_store = None
        try:
            data_dir = StarTools.get_data_dir("astrbot_plugin_zhenxunribao_mod")
            self.delivery_store = DeliveryStore(
                os.path.join(data_dir, "delivery_state.sqlite3")
            )
        except Exception as error:
            logger.warning("初始化日报投递账本失败: %s", type(error).__name__)
        self.group_umo_mapping = {}
        self._load_group_mapping()
        self._register_daily_report_page_api()

        if config.get("enable_scheduled_push", False):
            if self._claim_scheduler():
                self._scheduler_claimed = True
                self._scheduler_init_task = asyncio.create_task(
                    self._delayed_start_scheduler()
                )
                logger.info("定时推送任务正在初始化...")
            else:
                logger.warning('检测到其他实例已占用定时推送，当前实例跳过启动')

        logger.info("真寻日报插件已加载")

    def _get_scheduler_state(self):
        state = getattr(self.context, self._SCHEDULER_STATE_ATTR, None)
        if state is None:
            state = {
                'lock': Lock(),
                'owner': None,
                'push_in_progress': False,
                'last_push_date': None,
            }
            setattr(self.context, self._SCHEDULER_STATE_ATTR, state)
        return state

    @staticmethod
    def _local_now() -> datetime:
        return datetime.now().astimezone()

    @classmethod
    def _local_timezone_key(cls, moment: datetime | None = None) -> str:
        current = moment.astimezone() if moment else cls._local_now()
        offset = current.utcoffset() or timedelta(0)
        total_minutes = int(offset.total_seconds() // 60)
        sign = "+" if total_minutes >= 0 else "-"
        absolute = abs(total_minutes)
        clock = f"UTC{sign}{absolute // 60:02d}:{absolute % 60:02d}"
        name = str(current.tzname() or "").strip()
        return f"{clock} · {name}" if name and name != clock else clock

    @staticmethod
    def _parse_schedule_time(value) -> tuple[time, bool]:
        try:
            hour, minute = map(int, str(value).split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            return time(hour, minute), True
        except (TypeError, ValueError, AttributeError):
            return time(8, 0), False

    @classmethod
    def _calculate_next_push_at(
        cls,
        now: datetime,
        configured_time,
    ) -> tuple[datetime, bool]:
        push_time, valid = cls._parse_schedule_time(configured_time)
        next_push = datetime.combine(now.date(), push_time, tzinfo=now.tzinfo)
        if next_push <= now:
            next_push += timedelta(days=1)
        return next_push, valid

    @staticmethod
    def _masked_target_label(target: str, platform: str) -> str:
        platform_label = "Telegram" if platform == "telegram" else "QQ"
        numeric_chunks = re.findall(r"\d+", str(target))
        if not numeric_chunks:
            return f"{platform_label} · 已配置目标"
        suffix = numeric_chunks[-1][-4:]
        return f"{platform_label} · 目标 …{suffix}"

    def _target_platform(self, target: str) -> str:
        text = str(target)
        platform_id = text.split(":", 1)[0] if ":" in text else None
        if platform_id:
            try:
                instance = self.context.get_platform_inst(platform_id)
                platform_name = instance.meta().name if instance else ""
                if platform_name == "telegram":
                    return "telegram"
            except Exception:
                pass
        return "qq"

    @staticmethod
    def _target_message_type(umo: str | None) -> str | None:
        if not umo:
            return None
        parts = str(umo).split(":")
        if len(parts) >= 3:
            return parts[1]
        return None

    @staticmethod
    def _normalize_dpr(value) -> int:
        try:
            dpr = int(value)
        except (TypeError, ValueError):
            dpr = 4
        return max(1, min(dpr, 6))

    def _register_daily_report_page_api(self) -> None:
        register = getattr(getattr(self, "context", None), "register_web_api", None)
        if register is None:
            return
        try:
            from astrbot.api import web  # noqa: F401
        except ImportError:
            return
        register(
            "/astrbot_plugin_zhenxunribao_mod/daily-report/status",
            self._web_daily_report_status,
            ["GET"],
            "日报调度与受限投递历史",
        )
        register(
            "/astrbot_plugin_zhenxunribao_mod/daily-report/preview",
            self._web_daily_report_preview,
            ["POST"],
            "生成 QQ 海报与 Telegram 文字预览",
        )

    @staticmethod
    def _web_has_dashboard_user() -> bool:
        from astrbot.api import web as plugin_web

        return bool(str(getattr(plugin_web.request, "username", "") or "").strip())

    async def _web_daily_report_status(self):
        from astrbot.api import web as plugin_web

        if not self._web_has_dashboard_user():
            return plugin_web.error_response(
                "请先登录 AstrBot Dashboard 再从扩展页面打开",
                status_code=401,
            )
        now = self._local_now()
        timezone_label = self._local_timezone_key(now)
        enabled = bool(self.config.get("enable_scheduled_push", False))
        configured_time = str(self.config.get("scheduled_push_time", "08:00"))
        _, valid_time = self._parse_schedule_time(configured_time)
        configured_targets = list(self.config.get("scheduled_push_groups", []) or [])
        active_targets = getattr(self, "_scheduler_active_targets", None)
        effective_targets = active_targets if active_targets is not None else configured_targets
        targets = []
        for index, target in enumerate(effective_targets):
            platform = self._target_platform(target)
            label = self._masked_target_label(target, platform)
            latest = None
            if self.delivery_store is not None:
                latest = self.delivery_store.latest_for_target(timezone_label, str(target))
            targets.append(
                {
                    "index": index + 1,
                    "platform": platform,
                    "label": label,
                    "last_result": latest,
                }
            )
        scheduler_state = "disabled"
        if enabled:
            if self._scheduler_state.get("push_in_progress"):
                scheduler_state = "sending"
            elif self.push_task is not None and not self.push_task.done():
                scheduler_state = "waiting"
            elif self._scheduler_init_task is not None and not self._scheduler_init_task.done():
                scheduler_state = "initializing"
            elif self._scheduler_claimed:
                scheduler_state = "claimed"
            else:
                scheduler_state = "not_claimed"
        history = (
            self.delivery_store.recent_history(30)
            if self.delivery_store is not None
            else []
        )
        preview_meta = None
        if self._preview_cache is not None:
            preview_meta = {
                "generated_at": self._preview_cache["payload"]["generated_at"],
                "expires_at": self._preview_cache["expires_at_iso"],
                "missing_sources": self._preview_cache["payload"]["missing_sources"],
            }
        return plugin_web.json_response(
            {
                "schedule": {
                    "enabled": enabled,
                    "configured_time": configured_time,
                    "active_time": getattr(self, "_scheduler_active_time", None),
                    "valid_time": valid_time,
                    "timezone": timezone_label,
                    "next_run_at": (
                        self._next_push_at.isoformat(timespec="seconds")
                        if self._next_push_at
                        else None
                    ),
                    "next_run_source": "运行中的定时推送协程",
                    "scheduler_state": scheduler_state,
                    "target_count": len(targets),
                    "configured_target_count": len(configured_targets),
                },
                "settings": {
                    "render_dpr": self._normalize_dpr(self.config.get("render_dpr", 4)),
                    "max_anime_count": self.config.get("max_anime_count", 4),
                    "max_news_count": self.config.get("max_news_count", 5),
                    "max_hotword_count": self.config.get("max_hotword_count", 4),
                    "max_holiday_count": self.config.get("max_holiday_count", 5),
                    "source": "插件配置保存值；调度目标与时间需重载插件后更新",
                },
                "targets": targets,
                "history": history,
                "preview": preview_meta,
                "ledger_available": self.delivery_store is not None,
                "warnings": self._daily_report_warnings(
                    enabled,
                    valid_time,
                    targets,
                    configured_targets,
                ),
            }
        )

    def _daily_report_warnings(
        self,
        enabled: bool,
        valid_time: bool,
        targets: list,
        configured_targets: list,
    ) -> list[str]:
        warnings = []
        if self.delivery_store is None:
            warnings.append("投递账本未初始化，跨进程排重和受限历史当前不可用。")
        if enabled and not targets:
            warnings.append("定时推送已开启，但没有配置目标；调度循环会等待目标出现。")
        if enabled and not valid_time:
            warnings.append("推送时间格式无效，实际调度会按 08:00 回退。")
        active_time = getattr(self, "_scheduler_active_time", None)
        configured_time = str(self.config.get("scheduled_push_time", "08:00"))
        if active_time is not None and active_time != configured_time:
            warnings.append(
                f"配置保存时间为 {configured_time}，当前调度协程仍使用 {active_time}；重载插件后切换。"
            )
        if (
            getattr(self, "_scheduler_active_targets", None) is not None
            and len(configured_targets) != len(targets)
        ):
            warnings.append(
                f"配置保存了 {len(configured_targets)} 个目标，当前调度协程使用 {len(targets)} 个；重载插件后切换。"
            )
        return warnings

    async def _web_daily_report_preview(self):
        from astrbot.api import web as plugin_web

        if not self._web_has_dashboard_user():
            return plugin_web.error_response(
                "请先登录 AstrBot Dashboard 再从扩展页面打开",
                status_code=401,
            )
        body = await plugin_web.request.json(default={})
        force = isinstance(body, dict) and body.get("force") is True
        try:
            return plugin_web.json_response(
                await self._generate_daily_preview(force=force)
            )
        except Exception as error:
            logger.error("生成日报预览失败: %s", type(error).__name__, exc_info=True)
            return plugin_web.error_response(
                "日报预览生成失败，请稍后重试或检查上游来源。",
                status_code=502,
            )

    def _claim_scheduler(self) -> bool:
        with self._scheduler_state['lock']:
            owner = self._scheduler_state.get('owner')
            if owner is not None and owner is not self:
                return False
            self._scheduler_state['owner'] = self
            return True

    def _release_scheduler(self):
        if not self._scheduler_claimed:
            return
        with self._scheduler_state['lock']:
            if self._scheduler_state.get('owner') is self:
                self._scheduler_state['owner'] = None
        self._scheduler_claimed = False

    def _begin_daily_push(self, push_date) -> bool:
        with self._scheduler_state['lock']:
            if (
                self._scheduler_state.get('push_in_progress')
                or self._scheduler_state.get('last_push_date') == push_date
            ):
                return False
            self._scheduler_state['push_in_progress'] = True
            return True

    def _finish_daily_push(self, push_date, success: bool):
        with self._scheduler_state['lock']:
            self._scheduler_state['push_in_progress'] = False
            if success:
                self._scheduler_state['last_push_date'] = push_date

    def _init_api_instances(self, api_token: str, session: aiohttp.ClientSession):
        """初始化所有 API 实例（支持代理）"""
        self.bgm_api = BGMAPI(
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )
        self.bilibili_api = BilibiliAPI(
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )
        self.hitokoto_api = HitokotoAPI(
            token=api_token,
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )
        self.holiday_api = HolidayAPI(
            token=api_token,
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )
        self.ithome_rss = ITHomeRSS(
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )
        self.zaobao_api = ZaobaoAPI(
            token=api_token,
            session=session,
            http_proxy=self.http_proxy,
            https_proxy=self.https_proxy,
            retry_times=self.retry_times
        )

    def _has_other_scheduler_task(self) -> bool:
        current_task = asyncio.current_task()
        for task in asyncio.all_tasks():
            if task is current_task or task.done():
                continue
            coroutine = task.get_coro()
            code = getattr(coroutine, 'cr_code', None)
            if not code or code.co_name not in {
                '_delayed_start_scheduler',
                '_scheduled_push_task',
            }:
                continue
            frame = getattr(coroutine, 'cr_frame', None)
            owner = frame.f_locals.get('self') if frame else None
            if (
                owner is not None
                and owner is not self
                and getattr(owner, 'context', None) is self.context
            ):
                return True
        return False

    async def _delayed_start_scheduler(self):
        try:
            await asyncio.sleep(15)
            if self._has_other_scheduler_task():
                logger.warning('检测到旧版定时推送任务仍在运行，当前实例跳过启动')
                self._release_scheduler()
                return
            if self.push_task and not self.push_task.done():
                self.push_task.cancel()
                try:
                    await self.push_task
                except asyncio.CancelledError:
                    pass
            if self.http_session is None or self.http_session.closed:
                self.http_session = aiohttp.ClientSession()
                self._reinit_api_sessions()
            self.push_task = asyncio.create_task(self._scheduled_push_task())
            logger.info("定时推送任务已启动（延迟初始化）")
        except Exception as e:
            logger.error(f"启动定时推送任务失败: {e}", exc_info=True)

    def _reinit_api_sessions(self):
        """重新初始化 API 客户端的 session（使用相同代理配置）"""
        api_token = self.config.get("api_token", "")
        self._init_api_instances(api_token, self.http_session)

    @filter.command("日报")
    async def daily_news(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        if event.get_platform_name() == "telegram":
            try:
                yield event.chain_result((await self._generate_daily_chain()).chain)
            except Exception as error:
                logger.error("Telegram daily report failed: %s", type(error).__name__)
                yield event.plain_result("日报获取失败，请稍后重试。")
            return
        logger.info(f"日报命令触发，unified_msg_origin: {umo}")
        group_id = self._extract_group_id(umo)
        if group_id and group_id not in self.group_umo_mapping:
            self.group_umo_mapping[group_id] = umo
            self._save_group_mapping()
            logger.info(f"已学习群组 {group_id} 的 unified_msg_origin: {umo}")
        image_path = None
        try:
            image_path = await self._generate_daily_image()
            yield event.image_result(image_path)
        except Exception as e:
            logger.error(f"生成日报时出错: {e}", exc_info=True)
            yield event.plain_result(f"生成日报时出错: {str(e)}")
        finally:
            if image_path and os.path.exists(image_path):
                try:
                    os.remove(image_path)
                    logger.debug(f"已清理临时图片文件: {image_path}")
                except Exception as e:
                    logger.warning(f"清理临时图片文件失败: {e}")

    @filter.command("日报群组ID")
    async def get_group_id(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        logger.info(f"获取群组ID，unified_msg_origin: {umo}")
        yield event.plain_result(
            f"📋 当前会话信息：\n"
            f"unified_msg_origin: {umo}\n\n"
            f"💡 请将此值添加到插件配置的「定时推送目标会话列表」中"
        )

    def _preview_cache_fingerprint(self) -> tuple:
        now = self._local_now()
        return (
            now.date().isoformat(),
            self._local_timezone_key(now),
            self._normalize_dpr(self.config.get("render_dpr", 4)),
            self.config.get("max_anime_count", 4),
            self.config.get("max_news_count", 5),
            self.config.get("max_hotword_count", 4),
            self.config.get("max_holiday_count", 5),
        )

    async def _generate_daily_preview(self, *, force: bool = False) -> dict:
        lock = getattr(self, "_preview_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._preview_lock = lock
        async with lock:
            fingerprint = self._preview_cache_fingerprint()
            cache = getattr(self, "_preview_cache", None)
            now_monotonic = time_module.monotonic()
            if (
                not force
                and cache
                and cache.get("fingerprint") == fingerprint
                and cache.get("expires_monotonic", 0) > now_monotonic
            ):
                return {**cache["payload"], "cached": True}

            max_anime_count = self.config.get("max_anime_count", 4)
            max_news_count = self.config.get("max_news_count", 5)
            max_hotword_count = self.config.get("max_hotword_count", 4)
            max_holiday_count = self.config.get("max_holiday_count", 5)
            batch = await self._fetch_daily_batch(
                max_anime_count=max_anime_count,
                max_news_count=max_news_count,
                max_hotword_count=max_hotword_count,
                max_holiday_count=max_holiday_count,
            )
            text = self._format_daily_text(batch["data"])
            image_path = None
            try:
                image_path = await self._render_daily_image_from_data(
                    batch["data"],
                    get_current_date_info(),
                )
                with open(image_path, "rb") as image_file:
                    image_bytes = image_file.read()
                if len(image_bytes) > 15 * 1024 * 1024:
                    raise ValueError("Preview image exceeds 15 MiB")
            finally:
                if image_path and os.path.exists(image_path):
                    try:
                        os.remove(image_path)
                    except OSError as error:
                        logger.warning(
                            "清理日报预览临时图片失败: %s",
                            type(error).__name__,
                        )

            generated_at = self._local_now()
            expires_at = generated_at + timedelta(seconds=self._preview_cache_seconds)
            payload = {
                "generated_at": generated_at.isoformat(timespec="seconds"),
                "timezone": self._local_timezone_key(generated_at),
                "batch_id": batch["batch_id"],
                "quality": self._normalize_dpr(self.config.get("render_dpr", 4)),
                "sources": batch["sources"],
                "missing_sources": batch["missing_sources"],
                "telegram_text": text,
                "poster_data_url": "",
                "cached": False,
            }
            payload["poster_data_url"] = (
                "data:"
                + "image/png"
                + ";base64,"
                + base64.b64encode(image_bytes).decode("ascii")
            )
            self._preview_cache = {
                "fingerprint": fingerprint,
                "expires_monotonic": now_monotonic + self._preview_cache_seconds,
                "expires_at_iso": expires_at.isoformat(timespec="seconds"),
                "payload": payload,
            }
            self._preview_last_error = None
            return payload

    async def _generate_daily_text(self) -> str:
        """Use the same sources as the QQ poster without rendering an image."""
        return self._format_daily_text(await self._fetch_daily_text_data())

    async def _fetch_daily_text_data(self):
        return await self._fetch_all_data(
            max_anime_count=self.config.get("max_anime_count", 4),
            max_news_count=self.config.get("max_news_count", 5),
            max_hotword_count=self.config.get("max_hotword_count", 4),
            max_holiday_count=self.config.get("max_holiday_count", 5),
        )

    async def _generate_daily_chain(self) -> MessageChain:
        data = await self._fetch_daily_text_data()
        formatted_text = self._format_daily_text(data)
        chain = []
        covers = [
            item["image"] for item in data[0]
            if isinstance(item, dict) and item.get("image")
        ]
        if covers:
            async with aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=20),
            ) as session:
                primary_image = await self._fetch_anime_cover(session, covers[0])
                if primary_image:
                    chain.append(Image.fromBytes(primary_image))
        chain.append(Plain(formatted_text))
        return MessageChain(chain)

    async def _fetch_anime_cover(self, session, url: str) -> bytes | None:
        proxy = self.config.get("tg_cover_proxy", "")
        if not proxy or not url.startswith(("http://", "https://")):
            return None
        try:
            async with session.get(url, proxy=proxy) as response:
                response.raise_for_status()
                if not response.headers.get("Content-Type", "").startswith("image/"):
                    return None
                content = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    content.extend(chunk)
                    if len(content) > 10 * 1024 * 1024:
                        return None
                return bytes(content) if content else None
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            logger.warning("Telegram anime cover unavailable: %s", type(error).__name__)
            return None

    def _format_daily_text(self, data) -> str:
        anime, hotwords, hitokoto, holidays, world, technology = data
        date = get_current_date_info()
        date_header = f"{date.get('date_str', '')} {date.get('week_cn', '')}"
        lunar = str(date.get("cn_date_str", "")).strip()
        if lunar:
            date_header += f" · {lunar}"

        lines = [
            f"📅 **真寻日报** · `{date_header}`",
        ]

        sections = [
            ("🌍 **世界热点**", world, True),
            ("💻 **IT 科技**", technology, True),
            ("📺 **今日新番**", anime, False),
            ("🔥 **B站热搜**", hotwords, False),
        ]

        num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]
        for section_title, items, is_news in sections:
            if not items:
                continue
            lines.append(f"\n{section_title}")
            for index, item in enumerate(items[:4]):
                value = (
                    item.get("title") or item.get("keyword") or item.get("name") or ""
                    if isinstance(item, dict) else str(item)
                ).strip()
                if not value:
                    continue
                link = item.get("url") or item.get("link") if isinstance(item, dict) else ""
                if link and str(link).startswith(("http://", "https://")):
                    value = f"[{value}]({link})"
                elif not is_news and section_title.startswith("📺"):
                    value = f"《{value}》"

                prefix = num_emojis[index] if index < len(num_emojis) else f"{index+1}."
                lines.append(f"{prefix} {value}")

        if holidays:
            lines.append("\n⏳ **节假日倒计时**")
            holiday_items = []
            for item in holidays[:3]:
                if isinstance(item, dict) and item.get("name") and item.get("days_left") is not None:
                    holiday_items.append(f"• {item['name']}：`{item['days_left']}天`")
            if holiday_items:
                lines.append("  ".join(holiday_items))

        if hitokoto and hitokoto.get("hitokoto"):
            lines.append(
                f"\n> 💬 **今日一言**\n"
                f"> {hitokoto['hitokoto'].strip()}\n"
                f"> —— *{hitokoto.get('from', '佚名')}*"
            )

        return "\n".join(lines).strip()

    async def _generate_daily_image(self) -> str:
        logger.info("开始生成日报")
        max_anime_count = self.config.get("max_anime_count", 4)
        max_news_count = self.config.get("max_news_count", 5)
        max_hotword_count = self.config.get("max_hotword_count", 4)
        max_holiday_count = self.config.get("max_holiday_count", 5)

        date_info = get_current_date_info()
        anime_list, bili_hotwords, hitokoto_data, moyu_list, world_news, it_news = (
            await self._fetch_all_data(
                max_anime_count=max_anime_count,
                max_news_count=max_news_count,
                max_hotword_count=max_hotword_count,
                max_holiday_count=max_holiday_count,
            )
        )
        return await self._render_daily_image_from_data(
            (anime_list, bili_hotwords, hitokoto_data, moyu_list, world_news, it_news),
            date_info,
        )

    async def _render_daily_image_from_data(self, data, date_info: dict) -> str:
        anime_list, bili_hotwords, hitokoto_data, moyu_list, world_news, it_news = data
        template_data = {
            "date_info": date_info,
            "anime_list": anime_list or [],
            "bili_hotwords": bili_hotwords or [],
            "hitokoto_data": hitokoto_data or {"hitokoto": "暂无", "from": "未知"},
            "moyu_list": moyu_list or [],
            "world_news": world_news or [],
            "it_news": it_news or [],
        }

        logger.info(
            f"模板数据准备完成: 新番={len(template_data['anime_list'])}, "
            f"热点={len(template_data['bili_hotwords'])}, "
            f"节假日={len(template_data['moyu_list'])}, "
            f"世界新闻={len(template_data['world_news'])}, "
            f"IT新闻={len(template_data['it_news'])}"
        )

        try:
            with open(self.template_path, "r", encoding="utf-8") as f:
                html_template_str = f.read()
        except Exception as e:
            logger.error(f"读取模板文件失败: {e}", exc_info=True)
            raise

        template = Template(html_template_str)
        rendered_html = template.render(**template_data)
        rendered_html = await self._embed_resources(rendered_html)

        style_fix = """
html, body {
  width: 578px;
  margin: 0;
  padding: 0;
  overflow-x: hidden;
}
"""
        rendered_html = rendered_html.replace("</style>", style_fix + "</style>", 1)

        image_path = await self._render_html_with_playwright(rendered_html)
        logger.info("日报生成成功")
        return image_path

    async def _fetch_daily_batch(
        self,
        max_anime_count: int,
        max_news_count: int,
        max_hotword_count: int,
        max_holiday_count: int,
    ) -> dict:
        results = await asyncio.gather(
            self.bgm_api.get_today_anime_async(max_count=max_anime_count),
            self.bilibili_api.get_hotwords_async(max_count=max_hotword_count),
            self.hitokoto_api.get_hitokoto_async(),
            self.holiday_api.get_moyu_list_async(max_count=max_holiday_count),
            self.zaobao_api.get_world_news_async(max_count=max_news_count),
            self.ithome_rss.get_it_news_async(max_count=max_news_count),
            return_exceptions=True,
        )

        source_definitions = (
            ("anime", "今日新番", False),
            ("hotwords", "B站热搜", False),
            ("hitokoto", "今日一言", True),
            ("holidays", "摸鱼日历", False),
            ("world_news", "世界热点", False),
            ("technology_news", "IT 科技", False),
        )
        missing_sources = []
        sources = []
        for index, (key, label, result_is_hitokoto) in enumerate(source_definitions):
            result = results[index]
            status = "ok"
            reason = None
            count = 0
            if isinstance(result, Exception):
                status = "failed"
                reason = f"请求失败（{type(result).__name__}）"
                logger.warning(
                    "获取日报数据时出错 (%s): %s",
                    key,
                    type(result).__name__,
                )
            elif result_is_hitokoto:
                count = 1 if isinstance(result, dict) and result.get("hitokoto") else 0
                if not count:
                    status = "missing"
                    reason = "没有返回可用内容"
            else:
                count = len(result) if isinstance(result, (list, tuple)) else 0
                if not count:
                    status = "missing"
                    reason = "没有返回可用条目"
            source = {
                "key": key,
                "label": label,
                "status": status,
                "count": count,
                "reason": reason,
            }
            sources.append(source)
            if status != "ok":
                missing_sources.append(source)

        anime_list = results[0] if not isinstance(results[0], Exception) else []
        bili_hotwords = results[1] if not isinstance(results[1], Exception) else []
        hitokoto_data = (
            results[2]
            if not isinstance(results[2], Exception)
            else {"hitokoto": "暂无", "from": "未知"}
        )
        moyu_list = results[3] if not isinstance(results[3], Exception) else []
        world_news = results[4] if not isinstance(results[4], Exception) else []
        it_news = results[5] if not isinstance(results[5], Exception) else []

        if isinstance(hitokoto_data, dict):
            from_value = hitokoto_data.get("from", "未知")
            if not from_value or from_value.strip() == "" or from_value.strip() == "网络":
                hitokoto_data["from"] = "佚名"
            else:
                hitokoto_data["from"] = from_value.strip()

        data = (
            anime_list,
            bili_hotwords,
            hitokoto_data,
            moyu_list,
            world_news,
            it_news,
        )
        return {
            "batch_id": uuid.uuid4().hex,
            "fetched_at": self._local_now().isoformat(timespec="seconds"),
            "data": data,
            "sources": sources,
            "missing_sources": missing_sources,
        }

    async def _fetch_all_data(
        self,
        max_anime_count: int,
        max_news_count: int,
        max_hotword_count: int,
        max_holiday_count: int,
    ):
        batch = await self._fetch_daily_batch(
            max_anime_count=max_anime_count,
            max_news_count=max_news_count,
            max_hotword_count=max_hotword_count,
            max_holiday_count=max_holiday_count,
        )
        return batch["data"]

    def _file_to_base64(self, file_path: str) -> str | None:
        try:
            if not os.path.exists(file_path):
                logger.warning(f"资源文件不存在: {file_path}")
                return None
            with open(file_path, "rb") as f:
                file_data = f.read()
                base64_data = base64.b64encode(file_data).decode("utf-8")
                ext = os.path.splitext(file_path)[1].lower()
                mime_types = {
                    ".otf": "font/opentype",
                    ".ttf": "font/ttf",
                    ".woff": "font/woff",
                    ".woff2": "font/woff2",
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".gif": "image/gif",
                    ".svg": "image/svg+xml",
                }
                mime_type = mime_types.get(ext, "application/octet-stream")
                return f"data:{mime_type};base64,{base64_data}"
        except Exception as e:
            logger.warning(f"转换文件到base64失败 {file_path}: {e}")
            return None

    async def _embed_resources(self, html_template: str) -> str:
        def replace_font(match):
            filename = match.group(1)
            file_path = os.path.join(self.plugin_dir, "res", "font", filename)
            base64_uri = self._file_to_base64(file_path)
            if base64_uri:
                return f'url("{base64_uri}")'
            return match.group(0)

        html_template = re.sub(
            r'url\(["\']?\./res/font/([^"\')]+)["\']?\)',
            replace_font,
            html_template,
            flags=re.IGNORECASE,
        )

        def replace_image(match):
            filepath = match.group(1)
            if filepath.startswith("icon/") or filepath.startswith("image/"):
                file_path = os.path.join(self.plugin_dir, "res", filepath)
                base64_uri = self._file_to_base64(file_path)
                if base64_uri:
                    logger.debug(f"转换图片为base64: {filepath}")
                    return f'src="{base64_uri}"'
                else:
                    logger.warning(f"图片转换为base64失败: {filepath}")
            return match.group(0)

        html_template = re.sub(
            r'src=["\']\./res/([^"\']+)["\']',
            replace_image,
            html_template,
            flags=re.IGNORECASE,
        )
        return html_template

    async def _render_html_with_playwright(
        self, html_content: str, output_path: str | None = None
    ) -> str:
        temp_html_path = None
        context = None
        try:
            temp_dir = tempfile.gettempdir()
            operation_id = uuid.uuid4().hex
            temp_html_path = os.path.join(
                temp_dir,
                f"ripan_daily_{os.getpid()}_{operation_id}.html",
            )
            with open(temp_html_path, "w", encoding="utf-8") as f:
                f.write(html_content)

            if output_path is None:
                output_path = temp_html_path.replace(".html", ".png")

            dpr = self._normalize_dpr(self.config.get("render_dpr", 4))

            async with async_playwright() as p:
                logger.info("启动Playwright浏览器...")
                browser = await p.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(
                        viewport={"width": 1156, "height": 1000},
                        device_scale_factor=dpr,
                    )
                    page = await context.new_page()

                    file_url = f"file://{pathname2url(temp_html_path)}"
                    await page.goto(file_url, wait_until="networkidle")
                    await page.wait_for_timeout(2000)

                    wrapper = await page.query_selector(".wrapper")
                    if not wrapper:
                        raise Exception("未找到.wrapper元素")
                    box = await wrapper.bounding_box()
                    if not box:
                        raise Exception("无法获取.wrapper元素的bounding box")

                    wrapper_width = int(box["width"])
                    wrapper_height = int(box["height"])
                    viewport_height = max(int(wrapper_height * 1.2), 1000)
                    viewport_width = 1156
                    await page.set_viewport_size(
                        {"width": viewport_width, "height": viewport_height}
                    )

                    wrapper = await page.query_selector(".wrapper")
                    if not wrapper:
                        raise Exception("未找到.wrapper元素(viewport调整后)")

                    logger.info(
                        f"Wrapper宽高: {wrapper_width}x{wrapper_height}, "
                        f"viewport: {viewport_width}x{viewport_height}, DPR={dpr}"
                    )

                    clip = {
                        "x": int(box["x"]),
                        "y": int(box["y"]),
                        "width": int(box["width"]),
                        "height": int(box["height"]),
                    }
                    await page.screenshot(
                        path=output_path,
                        type="png",
                        clip=clip,
                    )

                    logger.info(f"截图完成: {output_path}")
                    return output_path
                finally:
                    try:
                        if context:
                            await context.close()
                    finally:
                        await browser.close()

        except Exception as e:
            logger.error(f"Playwright渲染失败: {e}", exc_info=True)
            raise
        finally:
            if temp_html_path and os.path.exists(temp_html_path):
                try:
                    os.remove(temp_html_path)
                except Exception as e:
                    logger.warning(f"删除临时HTML文件失败: {e}")

    async def _scheduled_push_task(self):
        while True:
            try:
                push_time_str = self.config.get("scheduled_push_time", "08:00")
                push_groups = self.config.get("scheduled_push_groups", [])
                if not push_groups:
                    self._next_push_at = None
                    self._scheduler_active_time = push_time_str
                    self._scheduler_active_targets = []
                    logger.warning("定时推送已启用，但未配置目标群组，跳过本次推送")
                    await asyncio.sleep(3600)
                    continue
                now = self._local_now()
                next_push, valid_time = self._calculate_next_push_at(
                    now,
                    push_time_str,
                )
                if not valid_time:
                    logger.error(f"定时推送时间格式错误: {push_time_str}，使用默认时间08:00")
                wait_seconds = max(0.0, (next_push - now).total_seconds())
                self._scheduler_active_time = push_time_str
                self._scheduler_active_targets = [str(target) for target in push_groups]
                self._scheduler_timezone = self._local_timezone_key(now)
                self._next_push_at = next_push
                logger.info(
                    "定时推送任务已启动，下次推送时间: %s (%s)",
                    next_push.isoformat(timespec="seconds"),
                    self._scheduler_timezone,
                )
                await asyncio.sleep(wait_seconds)
                self._next_push_at = None
                push_date = self._local_now().date()
                timezone_key = self._local_timezone_key()
                if not self._begin_daily_push(push_date):
                    logger.warning('检测到当天定时推送已执行或正在执行，跳过重复任务')
                    continue
                logger.info("开始执行定时推送")
                push_success = False
                try:
                    push_success = await self._push_daily_to_groups(
                        push_groups,
                        plan_date=push_date.isoformat(),
                        timezone_key=timezone_key,
                        scheduled_for=next_push.isoformat(timespec="seconds"),
                    )
                finally:
                    self._finish_daily_push(push_date, push_success)
            except asyncio.CancelledError:
                self._next_push_at = None
                logger.info("定时推送任务已取消")
                break
            except Exception as e:
                logger.error(f"定时推送任务出错: {e}", exc_info=True)
                self._next_push_at = None
                await asyncio.sleep(3600)

    async def _push_daily_to_groups(
        self,
        group_list: list,
        *,
        plan_date: str | None = None,
        timezone_key: str | None = None,
        scheduled_for: str | None = None,
    ):
        now = self._local_now()
        plan_date = plan_date or now.date().isoformat()
        timezone_key = timezone_key or self._local_timezone_key(now)
        store = getattr(self, "delivery_store", None)
        run_id = None
        if store is not None:
            run_id = store.begin_run(
                plan_date=plan_date,
                timezone=timezone_key,
                scheduled_for=scheduled_for,
                trigger="scheduled",
            )

        candidates = []
        counts = {"submitted": 0, "failed": 0, "unknown": 0, "skipped": 0}
        confirmed_skips = 0
        seen_target_keys = set()
        for target in group_list:
            target_text = str(target)
            platform = self._target_platform(target_text)
            label = self._masked_target_label(target_text, platform)
            dedupe_key = (
                store.target_key(target_text)
                if store is not None
                else f"{platform}:{target_text}"
            )
            if dedupe_key in seen_target_keys:
                counts["skipped"] += 1
                continue
            seen_target_keys.add(dedupe_key)
            reservation = None
            if store is not None:
                reservation = store.reserve_delivery(
                    run_id=run_id,
                    plan_date=plan_date,
                    timezone=timezone_key,
                    target=target_text,
                    target_label=label,
                    platform=platform,
                )
                if reservation["action"] == "skip":
                    counts["skipped"] += 1
                    if reservation.get("previous_status") == "submitted":
                        confirmed_skips += 1
                    logger.info(
                        "跳过同日已处理目标: %s (%s)",
                        label,
                        reservation["reason"],
                    )
                    continue
            candidates.append(
                {
                    "target": target_text,
                    "platform": platform,
                    "label": label,
                    "delivery_id": reservation["delivery_id"] if reservation else None,
                }
            )

        def record(candidate: dict, status: str, reason: str | None = None) -> None:
            counts[status] += 1
            if store is not None and candidate["delivery_id"] is not None:
                store.set_delivery(candidate["delivery_id"], status, reason)

        def finish_run() -> None:
            if store is None or run_id is None:
                return
            if counts["submitted"] and (counts["failed"] or counts["unknown"]):
                status = "partial"
            elif counts["submitted"]:
                status = "succeeded"
            elif counts["unknown"]:
                status = "unknown"
            elif counts["failed"]:
                status = "failed"
            else:
                status = "skipped"
            store.finish_run(
                run_id,
                status,
                ",".join(f"{key}={value}" for key, value in counts.items()),
            )
            store.cleanup()

        image_path = None
        telegram_targets = [
            candidate for candidate in candidates if candidate["platform"] == "telegram"
        ]
        qq_targets = [
            candidate for candidate in candidates if candidate["platform"] == "qq"
        ]
        telegram_chain = None
        if telegram_targets:
            try:
                telegram_chain = await self._generate_daily_chain()
            except Exception as error:
                logger.error(
                    "Telegram daily push preparation failed: %s",
                    type(error).__name__,
                )
                for candidate in telegram_targets:
                    record(candidate, "failed", f"成品生成失败（{type(error).__name__}）")
                telegram_targets = []

        for candidate in telegram_targets:
            try:
                result = await self.context.send_message(
                    candidate["target"],
                    telegram_chain,
                )
            except Exception as error:
                logger.error(
                    "Telegram daily push result unknown: %s",
                    type(error).__name__,
                )
                record(candidate, "unknown", f"发送结果未知（{type(error).__name__}）")
            else:
                if result is False:
                    record(candidate, "failed", "适配器明确返回失败")
                else:
                    record(candidate, "submitted", "AstrBot 已接受发送")

        if qq_targets:
            try:
                logger.info(
                    "开始生成日报图片，QQ目标数量: %s",
                    len(qq_targets),
                )
                image_path = await self._generate_daily_image()
                if not image_path or not os.path.exists(image_path):
                    raise FileNotFoundError("日报图片未生成")
                with open(image_path, "rb") as image_file:
                    image_b64 = base64.b64encode(image_file.read()).decode()
            except Exception as error:
                logger.error(
                    "定时推送日报图片生成失败: %s",
                    type(error).__name__,
                )
                for candidate in qq_targets:
                    record(candidate, "failed", f"成品生成失败（{type(error).__name__}）")
                qq_targets = []
            else:
                for candidate in qq_targets:
                    group_id = candidate["target"]
                    clean_group_id = self._extract_group_id(group_id)
                    umo = (
                        str(group_id)
                        if ":" in str(group_id)
                        else self.group_umo_mapping.get(clean_group_id)
                    )
                    try:
                        self._last_send_outcome = None
                        sent = await self._send_group_msg_via_api(
                            clean_group_id,
                            image_b64,
                            umo=umo,
                        )
                    except Exception as error:
                        record(
                            candidate,
                            "unknown",
                            f"发送结果未知（{type(error).__name__}）",
                        )
                        continue
                    if sent:
                        record(candidate, "submitted", "OneBot API 已接受发送")
                        continue
                    outcome = getattr(self, "_last_send_outcome", None) or {}
                    if outcome.get("status") == "unknown":
                        record(
                            candidate,
                            "unknown",
                            str(outcome.get("reason") or "OneBot API 结果未知"),
                        )
                        continue
                    if not umo:
                        record(
                            candidate,
                            "failed",
                            str(outcome.get("reason") or "OneBot API 明确返回失败"),
                        )
                        continue
                    try:
                        message_chain = MessageChain().file_image(image_path)
                        fallback_result = await self.context.send_message(
                            umo,
                            message_chain,
                        )
                    except Exception as error:
                        record(
                            candidate,
                            "unknown",
                            f"映射发送结果未知（{type(error).__name__}）",
                        )
                    else:
                        if fallback_result is False:
                            record(candidate, "failed", "映射发送明确返回失败")
                        else:
                            record(candidate, "submitted", "AstrBot 映射发送已接受")

        finish_run()
        logger.info(
            "定时推送完成: submitted=%s, failed=%s, unknown=%s, skipped=%s",
            counts["submitted"],
            counts["failed"],
            counts["unknown"],
            counts["skipped"],
        )
        if image_path and os.path.exists(image_path):
            try:
                os.remove(image_path)
                logger.debug("已清理定时推送生成的临时图片")
            except OSError as error:
                logger.warning(
                    "清理定时推送临时图片失败: %s",
                    type(error).__name__,
                )
        return bool(counts["submitted"] or confirmed_skips)

    def _load_group_mapping(self):
        try:
            import json
            data_dir = StarTools.get_data_dir("astrbot_plugin_zhenxunribao_mod")
            mapping_file = os.path.join(data_dir, "group_mapping.json")
            if os.path.exists(mapping_file):
                with open(mapping_file, 'r', encoding='utf-8') as f:
                    self.group_umo_mapping = json.load(f)
                logger.info(f"已加载 {len(self.group_umo_mapping)} 个群组映射")
        except Exception as e:
            logger.warning(f"加载群组映射失败: {e}")
            self.group_umo_mapping = {}

    def _save_group_mapping(self):
        try:
            import json
            data_dir = StarTools.get_data_dir("astrbot_plugin_zhenxunribao_mod")
            mapping_file = os.path.join(data_dir, "group_mapping.json")
            with open(mapping_file, 'w', encoding='utf-8') as f:
                json.dump(self.group_umo_mapping, f, ensure_ascii=False, indent=2)
            logger.debug(f"已保存 {len(self.group_umo_mapping)} 个群组映射")
        except Exception as e:
            logger.warning(f"保存群组映射失败: {e}")

    def _extract_group_id(self, group_id_str: str) -> str:
        group_id_str = str(group_id_str).strip()
        if group_id_str.isdigit():
            return group_id_str
        if ':' in group_id_str:
            parts = group_id_str.split(':')
            if len(parts) >= 3:
                last_part = parts[-1]
                if '_' in last_part:
                    return last_part.split('_')[-1]
                return last_part
        return group_id_str

    async def _generate_greeting_text(self, umo: str | None = None) -> str:
        try:
            from datetime import datetime
            now = datetime.now()
            hour = now.hour
            date_info = get_current_date_info()
            moyu_list = []
            try:
                holiday_data = await self.holiday_api.get_moyu_list_async(max_count=1)
                if holiday_data and len(holiday_data) > 0:
                    moyu_list = holiday_data
            except Exception:
                pass
            if not self.config.get("enable_ai_greeting", False):
                return self._get_default_greeting(hour, moyu_list)

            prompt_parts = [
                f"现在是{date_info['date_str']} {date_info['week_cn']}",
                f"时间是{hour}点",
            ]
            if moyu_list:
                holiday_names = [h.get('name', '') for h in moyu_list if h.get('name')]
                if holiday_names:
                    prompt_parts.append(f"即将到来的节日：{', '.join(holiday_names[:2])}")
            if date_info.get('cn_date_str') and date_info.get('cn_date_str') != '农历未知':
                prompt_parts.append(f"农历{date_info['cn_date_str']}")
            prompt = (
                f"{', '.join(prompt_parts)}。"
                f"请生成一句简短（15字以内）、温馨且富有创意的日报推送问候语。"
                f"要求：1. 结合时间或节日 2. 亲切自然 3. 带上真寻的口吻 4. 只返回问候语文本，不要其他内容"
            )
            try:
                provider = await self.context.get_using_provider_async(umo=umo)
                if provider:
                    llm_resp = await self.context.llm_generate(
                        chat_provider_id=provider.meta().id,
                        prompt=prompt,
                    )
                    if llm_resp and hasattr(llm_resp, 'completion_text'):
                        greeting = llm_resp.completion_text.strip()
                        greeting = greeting.strip('"').strip("'").strip()
                        if greeting and len(greeting) <= 50:
                            logger.info(f"AI 生成问候语: {greeting}")
                            return f"📰 {greeting}\n"
            except Exception as e:
                logger.debug(f"AI 生成问候语失败: {e}")
            return self._get_default_greeting(hour, moyu_list)
        except Exception as e:
            logger.warning(f"生成问候语出错: {e}")
            return "📰 真寻日报来啦~\n"

    def _get_default_greeting(self, hour: int, moyu_list: list) -> str:
        greetings = {
            "morning": ["早安！新的一天开始啦~", "早上好！今日份日报送达~", "早安！美好的一天从日报开始~"],
            "noon": ["中午好！午间日报来啦~", "中午好~来看看今天的资讯吧~", "午安！休息时刻看看日报~"],
            "afternoon": ["下午好！日报新鲜出炉~", "下午茶时间，看看日报吧~", "下午好！今日资讯已备好~"],
            "evening": ["晚上好！晚间日报送达~", "晚上好~睡前看看今日资讯吧~", "晚安前的日报时间~"],
        }
        if 5 <= hour < 11:
            period_greetings = greetings["morning"]
        elif 11 <= hour < 14:
            period_greetings = greetings["noon"]
        elif 14 <= hour < 18:
            period_greetings = greetings["afternoon"]
        else:
            period_greetings = greetings["evening"]

        if moyu_list and len(moyu_list) > 0:
            holiday = moyu_list[0]
            if holiday.get('name'):
                days_left = str(holiday.get('days_left', ''))
                if days_left == '0':
                    return f"📰 {holiday['name']}快乐！日报送上~\n"
                elif days_left and days_left.isdigit() and int(days_left) <= 3:
                    return f"📰 距离{holiday['name']}还有{days_left}天！日报来啦~\n"
        import random
        return f"📰 {random.choice(period_greetings)}\n"

    async def _send_group_msg_via_api(
        self, group_id: str, image_b64: str, umo: str | None = None
    ) -> bool:
        status, reason = await self._send_group_msg_via_api_outcome(
            group_id,
            image_b64,
            umo=umo,
        )
        self._last_send_outcome = {"status": status, "reason": reason}
        return status == "submitted"

    async def _send_group_msg_via_api_outcome(
        self,
        group_id: str,
        image_b64: str,
        umo: str | None = None,
    ) -> tuple[str, str]:
        attempted_any = False
        try:
            if not hasattr(self.context, 'platform_manager'):
                logger.warning("context 没有 platform_manager 属性")
                return "failed", "未找到 OneBot 平台管理器"
            platforms = self.context.platform_manager.get_insts()
            if not platforms:
                logger.warning("没有可用的平台实例")
                return "failed", "没有可用的 OneBot 平台实例"
            logger.debug(f"发现 {len(platforms)} 个平台实例")
            message_type = self._target_message_type(umo)
            is_private = message_type in {"FriendMessage", "PrivateMessage"}
            for platform in platforms:
                attempted_platform = False
                try:
                    if umo and platform.meta().id != umo.split(":", 1)[0]:
                        continue
                    bot_client = None
                    if hasattr(platform, 'get_client'):
                        bot_client = platform.get_client()
                    elif hasattr(platform, 'client'):
                        bot_client = platform.client
                    elif hasattr(platform, 'bot'):
                        bot_client = platform.bot
                    if not bot_client:
                        continue
                    call_action = None
                    if hasattr(bot_client, 'call_action'):
                        call_action = bot_client.call_action
                    elif hasattr(bot_client, 'api') and hasattr(bot_client.api, 'call_action'):
                        call_action = bot_client.api.call_action
                    if not call_action:
                        continue
                    target_umo = umo or f"{platform.meta().id}:GroupMessage:{group_id}"
                    greeting_text = await self._generate_greeting_text(umo=target_umo)
                    attempted_platform = True
                    attempted_any = True
                    message = [
                        {"type": "text", "data": {"text": greeting_text}},
                        {"type": "image", "data": {"file": f"base64://{image_b64}"}},
                    ]
                    if is_private:
                        await call_action(
                            "send_private_msg",
                            user_id=int(group_id),
                            message=message,
                        )
                        logger.info(f"通过 OneBot API 成功发送到私聊 {group_id}")
                    else:
                        await call_action(
                            "send_group_msg",
                            group_id=int(group_id),
                            message=message,
                        )
                        logger.info(f"通过 OneBot API 成功发送到群 {group_id}")
                    return "submitted", "OneBot API 已接受发送"
                except Exception as e:
                    error_msg = str(e)
                    if "retcode=1200" in error_msg:
                        logger.debug(f"平台不在群 {group_id} 中，继续尝试其他平台")
                    else:
                        logger.debug(f"平台发送失败: {e}")
                        if attempted_platform:
                            return (
                                "unknown",
                                f"OneBot API 结果未知（{type(e).__name__}）",
                            )
            logger.warning(f"所有平台都无法发送到群 {group_id}")
            return "failed", "所有 OneBot 平台均明确无法发送"
        except Exception as e:
            logger.error(f"发送群消息失败: {e}")
            if attempted_any:
                return "unknown", f"OneBot API 结果未知（{type(e).__name__}）"
            return "failed", f"发送前准备失败（{type(e).__name__}）"

    async def terminate(self):
        logger.info("真寻日报插件正在卸载...")
        for task_name in ('_scheduler_init_task', 'push_task'):
            task = getattr(self, task_name, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                logger.info("定时推送任务已取消")
        self._scheduler_init_task = None
        self.push_task = None
        self._next_push_at = None
        self._release_scheduler()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
            logger.info("HTTP session 已关闭")
