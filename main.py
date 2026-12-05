import asyncio
import base64
import os
import re
import tempfile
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


@register("astrbot_plugin_zhenxunribao_mod", "Astraea35", "小真寻记者为你献上今日报道！（魔改版）", "1.4.8", "https://github.com/Astraea35/astrbot_plugin_zhenxunribao_mod")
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
        self.group_umo_mapping = {}
        self._load_group_mapping()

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
            f"💡 请将此值添加到插件配置的「定时推送目标群组列表」中"
        )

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

    async def _fetch_all_data(
        self,
        max_anime_count: int,
        max_news_count: int,
        max_hotword_count: int,
        max_holiday_count: int,
    ):
        results = await asyncio.gather(
            self.bgm_api.get_today_anime_async(max_count=max_anime_count),
            self.bilibili_api.get_hotwords_async(max_count=max_hotword_count),
            self.hitokoto_api.get_hitokoto_async(),
            self.holiday_api.get_moyu_list_async(max_count=max_holiday_count),
            self.zaobao_api.get_world_news_async(max_count=max_news_count),
            self.ithome_rss.get_it_news_async(max_count=max_news_count),
            return_exceptions=True,
        )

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

        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.warning(f"获取数据时出错 (索引 {i}): {result}")

        return anime_list, bili_hotwords, hitokoto_data, moyu_list, world_news, it_news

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
            temp_html_path = os.path.join(
                temp_dir,
                f"ripan_daily_{os.getpid()}_{hash(html_content) % 100000}.html",
            )
            with open(temp_html_path, "w", encoding="utf-8") as f:
                f.write(html_content)

            if output_path is None:
                output_path = temp_html_path.replace(".html", ".png")

            dpr = int(self.config.get("render_dpr", 4))
            dpr = max(1, min(dpr, 6))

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
                    logger.warning("定时推送已启用，但未配置目标群组，跳过本次推送")
                    await asyncio.sleep(3600)
                    continue
                try:
                    hour, minute = map(int, push_time_str.split(":"))
                    push_time = time(hour, minute)
                except (ValueError, AttributeError):
                    logger.error(f"定时推送时间格式错误: {push_time_str}，使用默认时间08:00")
                    push_time = time(8, 0)
                now = datetime.now()
                next_push = datetime.combine(now.date(), push_time)
                if next_push <= now:
                    next_push += timedelta(days=1)
                wait_seconds = (next_push - now).total_seconds()
                logger.info(f"定时推送任务已启动，下次推送时间: {next_push.strftime('%Y-%m-%d %H:%M:%S')}")
                await asyncio.sleep(wait_seconds)
                push_date = datetime.now().date()
                if not self._begin_daily_push(push_date):
                    logger.warning('检测到当天定时推送已执行或正在执行，跳过重复任务')
                    continue
                logger.info("开始执行定时推送")
                push_success = False
                try:
                    push_success = await self._push_daily_to_groups(push_groups)
                finally:
                    self._finish_daily_push(push_date, push_success)
            except asyncio.CancelledError:
                logger.info("定时推送任务已取消")
                break
            except Exception as e:
                logger.error(f"定时推送任务出错: {e}", exc_info=True)
                await asyncio.sleep(3600)

    async def _push_daily_to_groups(self, group_list: list):
        image_path = None
        success_count = 0
        qq_targets = []
        telegram_chain = None
        for target in group_list:
            platform = (
                self.context.get_platform_inst(str(target).split(":", 1)[0])
                if ":" in str(target) else None
            )
            if platform and platform.meta().name == "telegram":
                try:
                    if telegram_chain is None:
                        telegram_chain = await self._generate_daily_chain()
                    await self.context.send_message(str(target), telegram_chain)
                    success_count += 1
                except Exception as error:
                    logger.error("Telegram daily push failed: %s", type(error).__name__)
            else:
                qq_targets.append(target)
        if not qq_targets:
            return success_count > 0
        try:
            logger.info(f"开始生成日报图片，目标群组数量: {len(group_list)}")
            image_path = await self._generate_daily_image()
            if not image_path or not os.path.exists(image_path):
                logger.error(f'日报图片生成失败或文件不存在: {image_path}')
                return False
            logger.info(f"日报图片生成成功: {image_path}")
            with open(image_path, 'rb') as f:
                image_data = f.read()
            image_b64 = base64.b64encode(image_data).decode()

            for group_id in qq_targets:
                try:
                    clean_group_id = self._extract_group_id(group_id)
                    umo = (
                        str(group_id) if ":" in str(group_id)
                        else self.group_umo_mapping.get(clean_group_id)
                    )
                    logger.debug(f"正在向群组 {clean_group_id} 发送日报...")
                    result = await self._send_group_msg_via_api(
                        clean_group_id, image_b64, umo=umo
                    )
                    if result:
                        logger.info(f"成功推送日报到群组: {clean_group_id}")
                        success_count += 1
                    else:
                        if umo:
                            logger.debug(f"尝试使用映射发送: {umo}")
                            message_chain = MessageChain().file_image(image_path)
                            fallback_result = await self.context.send_message(umo, message_chain)
                            if fallback_result:
                                logger.info(f"成功推送日报到群组(映射方式): {clean_group_id}")
                                success_count += 1
                            else:
                                logger.warning(f"推送失败，群组: {clean_group_id}")
                        else:
                            logger.warning(f"推送失败，群组: {clean_group_id}")
                except Exception as e:
                    logger.error(f"推送到群组 {group_id} 时出错: {e}", exc_info=True)
            logger.info(f'定时推送完成，成功: {success_count}/{len(group_list)}')
            return success_count > 0
        except Exception as e:
            logger.error(f'定时推送日报失败: {e}', exc_info=True)
            return False
        finally:
            # 确保无论成功与否均清理临时图片文件
            if image_path and os.path.exists(image_path):
                try:
                    os.remove(image_path)
                    logger.debug(f"已清理定时推送生成的临时图片: {image_path}")
                except Exception as e:
                    logger.warning(f"清理临时图片失败: {e}")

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
            except:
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
        try:
            if not hasattr(self.context, 'platform_manager'):
                logger.warning("context 没有 platform_manager 属性")
                return False
            platforms = self.context.platform_manager.get_insts()
            if not platforms:
                logger.warning("没有可用的平台实例")
                return False
            logger.debug(f"发现 {len(platforms)} 个平台实例")
            for platform in platforms:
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
                    await call_action(
                        "send_group_msg",
                        group_id=int(group_id),
                        message=[
                            {"type": "text", "data": {"text": greeting_text}},
                            {"type": "image", "data": {"file": f"base64://{image_b64}"}}
                        ]
                    )
                    logger.info(f"通过 OneBot API 成功发送到群 {group_id}")
                    return True
                except Exception as e:
                    error_msg = str(e)
                    if "retcode=1200" in error_msg:
                        logger.debug(f"平台不在群 {group_id} 中，继续尝试其他平台")
                    else:
                        logger.debug(f"平台发送失败: {e}")
                    continue
            logger.warning(f"所有平台都无法发送到群 {group_id}")
            return False
        except Exception as e:
            logger.error(f"发送群消息失败: {e}")
            return False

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
        self._release_scheduler()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
            logger.info("HTTP session 已关闭")
