const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const byId = id => document.getElementById(id);
const dateTime = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "medium",
  timeStyle: "short",
});
const state = {
  activeView: "qq",
  preview: null,
  status: null,
  busy: false,
  timer: null,
  statusRequest: 0,
};

const resultLabels = {
  submitted: "已提交",
  failed: "失败",
  unknown: "结果未知",
  skipped: "已跳过",
  running: "运行中",
  partial: "部分完成",
  succeeded: "已完成",
};

const schedulerLabels = {
  disabled: "未启用",
  initializing: "正在初始化",
  waiting: "等待计划时间",
  sending: "正在推送",
  claimed: "已占用",
  not_claimed: "未取得调度权",
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function errorText(error, fallback) {
  const message = String(error?.message || "").trim();
  if (!message || /^Plugin (GET|POST) request failed\.$/.test(message)) return fallback;
  return message;
}

function showError(message) {
  byId("error").textContent = message;
  byId("error").hidden = false;
}

function clearError() {
  byId("error").hidden = true;
}

function formatTime(value) {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : dateTime.format(parsed);
}

function statusBadge(status) {
  const key = resultLabels[status] ? status : "unknown";
  return element("span", resultLabels[key] || "结果未知", `status ${key}`);
}

function setActiveView(view) {
  state.activeView = view;
  const showingQq = view === "qq";
  byId("tab-qq").setAttribute("aria-selected", String(showingQq));
  byId("tab-tg").setAttribute("aria-selected", String(!showingQq));
  byId("qq-panel").hidden = !showingQq;
  byId("tg-panel").hidden = showingQq;
}

function renderMissing(sources) {
  const panel = byId("missing-panel");
  const list = byId("missing-list");
  panel.hidden = sources.length === 0;
  list.replaceChildren(
    ...sources.map(source => element(
      "li",
      `${source.label}：${source.reason || "没有可用内容"}`,
    )),
  );
}

function renderPreview(preview) {
  state.preview = preview;
  byId("preview-status").textContent = preview.cached
    ? "已返回短缓存中的同批成品，没有重复采集或渲染。"
    : "已使用同一批采集结果生成 QQ 海报和 Telegram 文字。";
  byId("preview-time").textContent = `生成时间：${formatTime(preview.generated_at)} · ${preview.timezone}`;
  byId("preview-quality").textContent = `清晰度 DPR ${preview.quality} · 批次 ${String(preview.batch_id).slice(0, 8)}`;
  renderMissing(preview.missing_sources || []);

  const poster = byId("poster");
  poster.src = preview.poster_data_url;
  poster.hidden = false;
  byId("qq-empty").hidden = true;

  byId("telegram-text").textContent = preview.telegram_text || "Telegram 文字为空。";
  byId("copy-text").disabled = !preview.telegram_text;
}

async function generatePreview(force = false) {
  if (state.busy) return;
  state.busy = true;
  clearError();
  for (const id of ["generate", "regenerate"]) byId(id).disabled = true;
  byId("preview-status").textContent = force
    ? "正在重新采集并生成两种成品…"
    : "正在生成两种成品；并发请求会合并到同一批…";
  try {
    const preview = await bridge.apiPost("daily-report/preview", { force });
    renderPreview(preview);
    await loadStatus();
  } catch (error) {
    byId("preview-status").textContent = "预览生成失败。";
    showError(errorText(error, "日报预览生成失败，请稍后重试。"));
  } finally {
    state.busy = false;
    for (const id of ["generate", "regenerate"]) byId(id).disabled = false;
  }
}

function stat(label, value, note) {
  const card = element("div", null, "stat");
  card.append(
    element("span", label, "stat-label"),
    element("strong", value),
    element("small", note || ""),
  );
  return card;
}

function renderSchedule(status) {
  const schedule = status.schedule;
  const settings = status.settings;
  const activeTime = schedule.active_time || schedule.configured_time;
  const timeNote = activeTime === schedule.configured_time
    ? (schedule.valid_time ? "运行中调度值" : "无效，实际回退 08:00")
    : `配置保存 ${schedule.configured_time} · 重载后生效`;
  byId("summary").textContent = `${schedule.enabled ? "定时推送已开启" : "定时推送未开启"} · ${schedule.scheduler_state === "waiting" ? "调度器等待中" : schedulerLabels[schedule.scheduler_state] || schedule.scheduler_state}`;
  byId("schedule-stats").replaceChildren(
    stat("开关", schedule.enabled ? "开启" : "关闭", "插件配置"),
    stat("每日时间", activeTime, timeNote),
    stat("下次触发", schedule.next_run_at ? formatTime(schedule.next_run_at) : "尚未确定", schedule.next_run_source),
    stat("时区", schedule.timezone, "运行实例本地时区"),
    stat("状态", schedulerLabels[schedule.scheduler_state] || schedule.scheduler_state, `运行中 ${schedule.target_count} 个目标 · 配置保存 ${schedule.configured_target_count} 个`),
    stat("清晰度", `DPR ${settings.render_dpr}`, settings.source),
  );

  const warnings = status.warnings || [];
  byId("warnings").replaceChildren(
    ...warnings.map(text => element("li", text)),
  );
  byId("warnings").hidden = warnings.length === 0;

  const targets = status.targets || [];
  byId("targets-empty").hidden = targets.length > 0;
  byId("targets").replaceChildren(...targets.map(target => {
    const item = element("li");
    const title = element("div", null, "target-title");
    title.append(
      element("strong", target.label),
      element("span", target.platform === "telegram" ? "Telegram" : "QQ", "badge"),
    );
    const latest = target.last_result;
    const detail = latest
      ? element(
        "p",
        `${resultLabels[latest.status] || latest.status} · ${formatTime(latest.updated_at)}${latest.plan_date ? ` · 计划日 ${latest.plan_date}` : ""}${latest.reason ? ` · ${latest.reason}` : ""}`,
        "muted",
      )
      : element("p", "暂无投递记录", "muted");
    item.append(title, detail);
    return item;
  }));

  const preview = status.preview;
  if (preview && !state.preview) {
    byId("preview-status").textContent = `已有 ${formatTime(preview.generated_at)} 生成的短期预览；打开或生成后显示成品。`;
  }
}

function renderHistory(status) {
  const rows = status.history || [];
  byId("history-empty").hidden = rows.length > 0;
  byId("history-wrap").hidden = rows.length === 0;
  byId("history").replaceChildren(...rows.map(row => {
    const tr = element("tr");
    const statusCell = element("td");
    statusCell.append(statusBadge(row.status));
    tr.append(
      element("td", row.plan_date || "—"),
      element("td", row.target_label || "已脱敏目标"),
      statusCell,
      element("td", formatTime(row.updated_at || row.attempted_at)),
      element("td", row.reason || "—"),
    );
    return tr;
  }));
}

async function loadStatus() {
  const request = ++state.statusRequest;
  try {
    const status = await bridge.apiGet("daily-report/status");
    if (request !== state.statusRequest) return;
    state.status = status;
    renderSchedule(status);
    renderHistory(status);
    clearError();
  } catch (error) {
    if (request !== state.statusRequest) return;
    byId("summary").textContent = "无法读取日报调度状态";
    showError(errorText(error, "读取调度状态失败，请确认插件已启用并从扩展页面打开。"));
  }
}

async function copyTelegramText() {
  if (!state.preview?.telegram_text) return;
  clearError();
  try {
    await navigator.clipboard.writeText(state.preview.telegram_text);
    byId("copy-text").textContent = "已复制";
    setTimeout(() => { byId("copy-text").textContent = "复制文字"; }, 1500);
  } catch {
    showError("浏览器未允许写剪贴板，请直接选择文字复制。");
  }
}

function scheduleRefresh() {
  clearTimeout(state.timer);
  if (document.hidden) return;
  state.timer = setTimeout(async () => {
    await loadStatus();
    scheduleRefresh();
  }, 30000);
}

byId("tab-qq").addEventListener("click", () => setActiveView("qq"));
byId("tab-tg").addEventListener("click", () => setActiveView("tg"));
byId("generate").addEventListener("click", () => generatePreview(false));
byId("regenerate").addEventListener("click", () => generatePreview(true));
byId("copy-text").addEventListener("click", copyTelegramText);
byId("refresh").addEventListener("click", loadStatus);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) loadStatus();
  scheduleRefresh();
});

try {
  await bridge.ready();
  await loadStatus();
  scheduleRefresh();
} catch {
  byId("summary").textContent = "无法连接 AstrBot";
  showError("请从 AstrBot 管理面板的扩展功能打开此页。");
}
