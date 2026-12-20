// 文明6 语音导师 控制面板：plain JavaScript, no build step, works offline.
"use strict";

(() => {
  // ---------------------------------------------------------------- boot
  const params = new URLSearchParams(location.search);
  if (params.get("token")) sessionStorage.setItem("mentor-token", params.get("token"));
  if (params.get("shots") === "1") sessionStorage.setItem("mentor-shots", "1");
  const TOKEN = sessionStorage.getItem("mentor-token") || "";
  const SHOTS = sessionStorage.getItem("mentor-shots") === "1";
  if (location.search) history.replaceState(null, "", "/");

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value == null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false || kid === "") continue;
      node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return node;
  }

  function fmtBytes(n) {
    if (!n) return "0";
    if (n < 1024) return n + " B";
    if (n < 1024 ** 2) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 ** 3) return (n / 1024 ** 2).toFixed(1) + " MB";
    return (n / 1024 ** 3).toFixed(2) + " GB";
  }

  // ---------------------------------------------------------------- server
  async function getState() {
    const resp = await fetch("/api/state", { headers: { "X-Mentor-Token": TOKEN }, cache: "no-store" });
    if (!resp.ok) throw new Error("读取状态失败（" + resp.status + "）");
    return resp.json();
  }

  async function act(name, body = {}) {
    let resp;
    try {
      resp = await fetch("/api/action/" + name, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Mentor-Token": TOKEN },
        body: JSON.stringify(body),
      });
    } catch (err) {
      throw new Error("连不上控制面板服务：" + err.message);
    }
    let data;
    try {
      data = await resp.json();
    } catch (err) {
      throw new Error("服务没有正常回应（" + resp.status + "）");
    }
    if (!data.ok) throw new Error(data.error || "操作失败");
    return data.result;
  }

  // Runs an action; shows errors as a toast and returns null instead of throwing.
  async function run(name, body = {}, okText = "") {
    try {
      const result = await act(name, body);
      if (result && result.already) toast("上一次还没做完，请稍等", "warn");
      else if (okText) toast(okText, "ok");
      return result;
    } catch (err) {
      toast(err.message, "error");
      return null;
    }
  }

  function reportError(text) {
    act("client_log", { level: "error", text: String(text).slice(0, 900) }).catch(() => {});
  }
  window.addEventListener("error", (e) => reportError(`${e.message} @${(e.filename || "").split("/").pop()}:${e.lineno}`));
  window.addEventListener("unhandledrejection", (e) => reportError("promise: " + ((e.reason && e.reason.message) || e.reason)));

  // ---------------------------------------------------------------- labels
  const KEY_NAMES = {
    ralt: "右 Alt", lalt: "左 Alt", alt: "Alt", rctrl: "右 Ctrl", lctrl: "左 Ctrl", ctrl: "Ctrl", control: "Ctrl",
    shift: "Shift", lshift: "左 Shift", rshift: "右 Shift", space: "空格", xbutton1: "鼠标侧键 1", mouse4: "鼠标侧键 1",
    xbutton2: "鼠标侧键 2", mouse5: "鼠标侧键 2", mbutton: "鼠标中键", capslock: "Caps Lock", tab: "Tab", grave: "`",
    lwin: "左 Win", rwin: "右 Win", enter: "回车", esc: "Esc",
  };
  const keyLabel = (spec) => spec.split("+").map((p) => KEY_NAMES[p.trim().toLowerCase()] || p.trim().toUpperCase()).join(" + ");
  const hotkeysText = (list) => (list || []).map(keyLabel).join(" 或 ");
  const ENGINE_TEXT = { stopped: "已停止", starting: "启动中…", running: "运行中", stopping: "停止中…" };
  // listening: the talk key is down, nobody talks yet; hearing: a voice is coming in;
  // recognizing: the key came up, so the mentor is thinking (recognition is its first step).
  const ACTIVITY = {
    listening: ["请说话…", "ready"], hearing: ["正在听你说…", "live"], recognizing: ["思考中…", "gold"],
    answering: ["思考中…", "gold"], speaking: ["正在说…", "good"], mic_test: ["测试麦克风…", "ready"], idle: ["待命", ""],
  };
  const ACTIVITY_SUB = {
    listening: "已按下说话键，开口说吧", hearing: "说完松开，导师就回答", recognizing: "识别你说的话",
    mic_test: "在“设置 → 设备”里看结果", idle: "按住说话键提问",
  };
  let stepNow = ""; // the step the answer being prepared is on, under 思考中
  const SOURCE = {
    mod: ["观察 Mod", "good"], mod_stale: ["观察 Mod（暂停）", "warn"], netlog: ["联机日志", "gold"], none: ["暂无", ""],
  };
  const WINDOW = { none: "未运行", windowed: "窗口", borderless: "无边框全屏", exclusive: "独占全屏", unknown: "—" };
  const ROLE_TEXT = { fast: "快速回答", strategist: "深度分析", briefing: "回合提醒" };
  const SAY_TEXT = { briefing: "回合提醒", alert: "提醒", remark: "导师", depth: "思考深度" };
  const DEPTH_TEXT = { fast: "快", normal: "中", deep: "深", custom: "按模型页" };
  const DEPTH_FROM = { voice: "语音", game: "游戏内面板", text: "打字", panel: "面板" };
  const STATUS_ICON = { ok: "✔", warn: "!", fail: "✘", info: "i" };
  const LEVEL_RANK = { debug: 0, info: 1, warning: 2, error: 3, critical: 4 };
  const LEVEL_TEXT = { debug: "调试", info: "信息", warning: "警告", error: "错误", critical: "严重" };
  const SOURCE_TEXT = { panel: "面板", engine: "导师", "engine-stderr": "导师输出", page: "页面" };
  const TASK_NAME = {
    checks: "自检", install_mod: "安装 Mod", export_mod: "生成安装包", download_model: "下载识别模型",
    install_deps: "安装组件", install_qoder: "安装 Qoder", qoder_status: "检查 Qoder 登录", qoder_models: "读取 Qoder 模型", tts_test: "试听",
    mic_test: "麦克风测试", bench: "延迟测试", briefing_preview: "读取对局数据", sapi_voices: "读取系统语音",
    list_models: "读取模型列表", test_model: "测试模型", move_tools: "移动工具文件夹", agy_sync: "注册到 agy",
    agy_status: "读取 agy 账号", agy_models: "读取 agy 模型", conversations: "读取会话", conv_compact: "压缩会话",
    conv_clean: "清理会话", matches: "读取对局", match_archive: "归档对局", sources: "检查数据源",
    storage: "统计存储", storage_export: "导出备份", data_dir: "更换数据文件夹",
  };
  const TASK_DONE = {
    checks: "检查完成", install_mod: "安装完成", export_mod: "安装包已生成", download_model: "下载完成", install_deps: "组件已装好",
    install_qoder: "安装完成", qoder_status: "已检查", qoder_models: "已读取", tts_test: "播放完成",
    mic_test: "测试完成", bench: "测试完成", briefing_preview: "已刷新", sapi_voices: "已读取",
    list_models: "已读取", test_model: "测试完成", move_tools: "已移动", agy_sync: "已注册到 agy",
    agy_status: "已查询", agy_models: "已读取", conversations: "已刷新", conv_compact: "已压缩", conv_clean: "已清理",
    matches: "已刷新", match_archive: "已归档", sources: "已检查", storage: "已统计", storage_export: "已导出",
    data_dir: "已复制",
  };

  // ---------------------------------------------------------------- state
  let S = null;
  let page = "home";
  let liveStatus = null;
  let activity = "idle";
  let talking = false; // the panel's talk button is held
  const talk = $("#btn-talk");
  let hudHidden = false;
  let settingsDirty = false;
  let transcriptShown = false;
  let logsShown = false;
  let liveBubble = null;
  let problemCount = 0;
  const handled = {};
  const logs = [];
  const hideTimers = new Map();
  const loaded = {};

  async function refresh() {
    try {
      S = await getState();
    } catch (err) {
      setConn(false, err.message);
      return;
    }
    S.tasks = S.tasks || {};
    if (S.engine.status && Object.keys(S.engine.status).length) liveStatus = S.engine.status;
    renderAll();
  }

  let refreshTimer = null;
  function scheduleRefresh() {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, 150);
  }

  function renderAll() {
    $("#version").textContent = "v" + S.version + (S.frozen ? "" : " · 源码运行");
    renderEngine();
    renderBanners();
    renderSetup();
    renderTiles();
    renderReady();
    renderDepth();
    if (!transcriptShown) {
      renderTranscript();
      transcriptShown = true;
    }
    fillOptions();
    if (!settingsDirty) fillSettings();
    renderModelsState();
    renderAdvisorState();
    renderWindowPrefs();
    renderMod();
    renderComponents();
    renderToolsDir();
    renderChecks();
    if (!dataDirTouched) $("#data-dir").value = S.paths.data_root || "";
    for (const name of Object.keys(S.tasks)) renderTask(name, true);
    if (!logsShown) {
      logs.length = 0;
      logs.push(...(S.logs || []));
      renderLogs();
      logsShown = true;
    }
  }

  // ---------------------------------------------------------------- navigation
  function go(name) {
    page = name;
    for (const b of $$("#nav button")) b.classList.toggle("active", b.dataset.page === name);
    for (const p of $$(".page")) p.classList.toggle("active", p.id === "page-" + name);
    $("#main").scrollTop = 0;
    if (name === "logs") {
      problemCount = 0;
      renderLogBadge();
      const list = $("#log-list");
      list.scrollTop = list.scrollHeight;
    }
    if (!S) return;
    if (name === "advisor") onAdvisorShown();
    if (name === "matches" && !loaded.matches) {
      loaded.matches = true;
      run("matches");
      run("sources");
    }
    if (name === "tools" && !loaded.storage) {
      loaded.storage = true;
      run("storage");
    }
  }
  for (const b of $$("#nav button")) b.addEventListener("click", () => go(b.dataset.page));
  for (const b of $$("[data-jump]")) b.addEventListener("click", () => $("#" + b.dataset.jump).scrollIntoView({ behavior: "smooth", block: "start" }));
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-open]");
    if (b) run("open_path", { which: b.dataset.open });
  });
  $("#link-models").addEventListener("click", () => go("models"));
  $("#btn-goto-models").addEventListener("click", () => go("models"));
  $("#btn-goto-advisor").addEventListener("click", () => go("advisor"));

  // ---------------------------------------------------------------- toasts, banners
  function toast(text, level = "info") {
    const box = $("#toasts");
    const t = el("div", { class: "toast " + level }, text);
    box.append(t);
    while (box.childElementCount > 4) box.firstChild.remove();
    setTimeout(() => t.remove(), level === "error" ? 9000 : 4500);
  }

  function banner(kind, text, label, action) {
    return el("div", { class: "banner " + kind }, el("div", { class: "grow" }, text), label && el("button", { class: "btn small", onclick: action }, label));
  }

  function renderBanners() {
    const box = $("#banners");
    box.replaceChildren();
    if (S.config_error) {
      box.append(banner("error", "配置文件有错误，已按默认设置打开：" + S.config_error + "\n在“设置”或“模型”页点保存会重写它（原文件备份为 mentor.toml.bak）。", "去设置", () => go("settings")));
    }
    if (S.engine.state === "stopped" && S.engine.fatal) {
      box.append(banner("error", S.engine.fatal, "查看日志", () => go("logs")));
    }
  }

  function setConn(ok, why = "") {
    $("#conn-dot").className = "dot " + (ok ? "running" : "starting");
    $("#conn-label").textContent = ok ? "已连接" : "重新连接中…" + (why ? "（" + why + "）" : "");
  }

  // ---------------------------------------------------------------- engine
  function renderEngine() {
    const e = S.engine;
    const state = e.state;
    const on = state === "running" || state === "starting";
    $("#engine-dot").className = "dot " + state;
    $("#engine-label").textContent = ENGINE_TEXT[state] || state;
    const btn = $("#engine-btn");
    btn.disabled = state === "starting" || state === "stopping";
    btn.textContent = on ? "停止导师" : "启动导师";
    btn.classList.toggle("primary", !on);
    btn.classList.toggle("danger", on);
    const sub = $("#engine-sub");
    const keys = hotkeysText((e.ready && e.ready.hotkeys) || S.settings["hotkey.push_to_talk"]);
    sub.classList.toggle("error", state === "stopped" && !!e.fatal);
    if (state === "running") sub.textContent = "游戏里按住 " + keys + " 说话";
    else if (state === "starting") sub.textContent = "正在加载语音和模型……";
    else if (state === "stopped" && e.fatal) sub.textContent = "上次启动失败，见右侧提示";
    else sub.textContent = "点下面的按钮启动";
    $("#hotkey-hint").replaceChildren(
      "游戏里按住 ",
      ...((S.settings["hotkey.push_to_talk"] || []).flatMap((k, i) => (i ? [" 或 ", el("kbd", {}, keyLabel(k))] : [el("kbd", {}, keyLabel(k))]))),
      " 说话，松开后导师回答",
    );
    $("#restart-note").classList.toggle("hidden", !e.restart_needed);
    renderActivity();
  }

  function renderActivity() {
    const running = S && S.engine.state === "running";
    const line = $("#activity-line");
    line.classList.toggle("hidden", !running);
    const [text, tone] = ACTIVITY[activity] || ACTIVITY.idle;
    $("#activity-label").textContent = text;
    $("#activity-dot").className = "dot " + (activity === "hearing" ? "listening" : activity === "listening" ? "armed" : tone === "gold" ? "starting" : running ? "running" : "");
    renderTalk();
  }

  // The talk button shows the same states, whether it or the in-game key is held.
  function renderTalk() {
    const hearing = activity === "hearing";
    const held = talking || activity === "listening" || hearing;
    talk.classList.toggle("active", held && !hearing);
    talk.classList.toggle("hearing", hearing);
    $("#talk-label").textContent = hearing ? "正在听…" : held ? "请说话…" : "按住说话";
  }

  $("#engine-btn").addEventListener("click", () => {
    const state = S && S.engine.state;
    if (state === "running" || state === "starting") run("engine_stop");
    else run("engine_start");
  });
  $("#restart-btn").addEventListener("click", () => run("engine_restart", {}, "正在重启导师……"));

  // ---------------------------------------------------------------- home
  function checkRow(c) {
    const fix = FIX[c.fix];
    return el(
      "div",
      { class: "check-row " + c.status },
      el("span", { class: "check-icon" }, STATUS_ICON[c.status] || "·"),
      el("div", {}, el("div", { class: "check-title" }, c.title), c.detail && el("div", { class: "check-detail" }, c.detail)),
      fix ? el("button", { class: "btn small" + (c.status === "fail" ? " primary" : ""), onclick: () => fix.run(c) }, fix.label) : el("span"),
    );
  }

  function gotoKey(check) {
    go("models");
    const name = check && check.id && check.id.startsWith("key:") ? check.id.slice(4) : check && check.id === "stt_openai" ? M && M.stt.provider : "";
    const card = (name && $(`[data-provider="${CSS.escape(name)}"]`)) || $("#sec-providers");
    card.scrollIntoView({ block: "start" });
    const input = card.querySelector('input[type="password"]');
    if (input) setTimeout(() => input.focus(), 300);
  }

  const FIX = {
    set_key: { label: "填写 key", run: gotoKey },
    set_openai_key: { label: "填写 key", run: gotoKey },
    install_qoder: { label: "安装 Qoder", run: () => { go("components"); run("install_qoder"); } },
    qoder_login: { label: "登录 Qoder", run: () => run("qoder_login", {}, "已打开 Qoder 登录窗口，在浏览器里登录后点“检查登录”") },
    download_model: { label: "下载模型", run: () => { go("components"); run("download_model"); } },
    install_mod: { label: "一键安装", run: () => run("install_mod") },
    pick_audio: { label: "选择设备", run: () => { go("settings"); $("#device-pin").open = true; $("#sec-devices").scrollIntoView({ block: "start" }); } },
    sound_settings: { label: "Windows 声音设置", run: () => run("open_sound_settings") },
    install_deps: { label: "安装组件", run: () => run("install_deps", {}, "正在安装组件，装好后会提示") },
  };

  function renderSetup() {
    const list = $("#setup-list");
    const summary = $("#setup-summary");
    list.replaceChildren();
    if (!S.checks || !S.checks.length) {
      summary.textContent = "正在检查……";
      return;
    }
    const todo = S.checks.filter((c) => c.status === "fail" || c.status === "warn");
    const fails = todo.filter((c) => c.status === "fail").length;
    if (!todo.length) {
      summary.textContent = "";
      list.append(el("li", { class: "setup-ok" }, "✔ 一切就绪。进游戏后按住说话键提问即可。"));
      return;
    }
    summary.textContent = fails ? `${fails} 项需要处理，${todo.length - fails} 项建议处理` : `${todo.length} 项建议处理`;
    for (const c of todo) list.append(el("li", {}, checkRow(c)));
  }

  function setTile(id, value, sub, tone = "") {
    const v = $("#t-" + id);
    v.textContent = value;
    v.className = "tile-value" + (tone ? " " + tone : "");
    $("#t-" + id + "-sub").textContent = sub || "";
  }

  function renderTiles() {
    const running = S.engine.state === "running";
    const st = running ? liveStatus : null;
    if (!st) {
      setTile("turn", "—", running ? "" : "导师未启动");
      setTile("source", "—", "");
      setTile("me", "—", "");
      setTile("window", "—", "");
      setTile("activity", ENGINE_TEXT[S.engine.state] || "未启动", S.engine.state === "stopped" ? "点左侧“启动导师”" : "");
      $("#status-line").textContent = "";
      renderActivity();
      return;
    }
    const waiting = st.waiting || [];
    setTile("turn", st.turn != null ? "第 " + st.turn + " 回合" : "—",
      st.turn == null ? "进入对局后显示" : st.local_active ? "轮到你了" : waiting.length ? "等待：" + waiting.join("、") : "", st.local_active ? "good" : "");
    const [srcText, srcTone] = SOURCE[st.source] || [st.source, ""];
    const age = st.heartbeat_age;
    const srcSub = {
      mod: age != null ? `实时数据，${Math.round(age)} 秒前更新` : "实时数据",
      mod_stale: age != null ? `${Math.round(age)} 秒没有更新（可能在读档或加载）` : "暂时没有更新",
      netlog: "只知道回合和轮到谁；装 Mod 后更详细",
      none: "进入对局后出现",
    }[st.source] || "";
    setTile("source", srcText, srcSub, srcTone);
    setTile("me", st.me || "—", st.me ? "" : "进入对局后自动识别");
    const winSub = st.window === "exclusive" ? "字幕会隐藏；建议改成无边框" : st.window === "none" ? "游戏没在运行" : hudHidden ? "字幕已隐藏" : "";
    setTile("window", WINDOW[st.window] || st.window || "—", winSub, st.window === "exclusive" ? "warn" : "");
    const [actText, actTone] = ACTIVITY[activity] || ACTIVITY.idle;
    const thinking = activity === "recognizing" || activity === "answering";
    setTile("activity", actText, (thinking && stepNow) || ACTIVITY_SUB[activity] || "", actTone);
    $("#status-line").textContent = st.line || "";
    renderActivity();
  }

  function renderReady() {
    const card = $("#ready-card");
    const r = S.engine.ready || {};
    if (S.engine.state !== "running" || !Object.keys(r).length) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const grid = $("#ready-grid");
    grid.replaceChildren();
    const add = (k, v) => grid.append(el("span", { class: "k" }, k), el("span", {}, v));
    add("快速回答", (r.fast || []).join(" → ") || "没有可用的模型");
    add("深度分析", (r.strategist || []).join(" → ") || "关闭或不可用");
    add("回合提醒", (r.briefing || []).join(" → ") || "关闭或不可用");
    add("语音识别", (r.stt || []).join(" → ") || "不可用");
    add("语音合成", (r.tts || []).join(" → ") || "不可用");
    const d = r.devices;
    if (d) {
      const show = (name, follows, error) => (name ? name + (follows ? "（跟随 Windows）" : "（指定）") : "不可用" + (error ? "：" + error : ""));
      add("麦克风", show(d.input, d.input_follows, d.input_error));
      add("扬声器", show(d.output, d.output_follows, d.output_error));
    } else {
      add("麦克风 / 扬声器", (r.mic ? "麦克风已打开" : "麦克风不可用") + "，" + (r.speaker ? "扬声器已打开" : "扬声器不可用"));
    }
    add("字幕", r.hud ? "开启" : "关闭");
    $("#ready-notes").replaceChildren(...(r.notes || []).map((n) => el("li", {}, n)));
  }

  // ---------------------------------------------------------------- conversation
  function chatAtBottom() {
    const chat = $("#chat");
    return chat.scrollHeight - chat.scrollTop - chat.clientHeight < 60;
  }

  function bubble(kind, who, text, meta = "") {
    const chat = $("#chat");
    const stick = chatAtBottom() || kind === "you";
    const empty = $("#chat-empty");
    if (empty) empty.remove();
    const b = el("div", { class: "bubble " + kind }, who && el("span", { class: "who" }, who), el("span", { class: "text" }, text), el("span", { class: "meta" }, meta));
    chat.append(b);
    while (chat.childElementCount > 300) chat.firstChild.remove();
    if (stick) chat.scrollTop = chat.scrollHeight;
    return b;
  }

  function setBubbleText(b, text) {
    const stick = chatAtBottom();
    b.querySelector(".text").textContent = text;
    if (stick) $("#chat").scrollTop = $("#chat").scrollHeight;
  }

  function finishLive(meta) {
    if (!liveBubble) return;
    liveBubble.classList.remove("pending");
    if (meta) liveBubble.querySelector(".meta").textContent = meta;
    for (const cls of [".trail-gist", ".trail-note", ".trail-hint"]) {
      const line = liveBubble.querySelector(cls);
      if (line) line.textContent = "";
    }
    // Ended without its final steps (interrupted, an error, a new question):
    // a step still marked running would pulse on as if the mentor were busy.
    for (const chip of liveBubble.querySelectorAll(".trail-step.run")) {
      chip.classList.replace("run", "stop");
      chip.textContent = chip.textContent.replace(/…$/, "");
    }
    liveBubble = null;
  }

  // The steps of an answer (recognition, game data, screenshot, model) as small
  // chips above its text: the running one counts its seconds. Under them what
  // holds the model up (a process still starting), the model's latest thought,
  // and after a while the hint that the talk key interrupts.
  function setTrail(b, steps, gist = "", note = "", hint = "") {
    if (!b || !steps) return;
    const stick = chatAtBottom();
    let trail = b.querySelector(".trail");
    if (!trail) {
      trail = el("span", { class: "trail" });
      const text = b.querySelector(".text");
      b.insertBefore(trail, text);
      b.insertBefore(el("span", { class: "trail-note" }), text);
      b.insertBefore(el("span", { class: "trail-gist" }), text);
      b.insertBefore(el("span", { class: "trail-hint" }), text);
    }
    trail.replaceChildren(...steps.map((s) => el("span", { class: "trail-step " + (s.state || ""), title: s.detail || null }, s.text + (s.state === "run" ? "…" : ""))));
    b.querySelector(".trail-note").textContent = note || "";
    b.querySelector(".trail-gist").textContent = gist ? "“" + gist + "”" : "";
    b.querySelector(".trail-hint").textContent = hint || "";
    if (stick) $("#chat").scrollTop = $("#chat").scrollHeight;
  }

  function answerMeta(ev) {
    const parts = [ev.backend, ev.seconds != null ? ev.seconds + " 秒" : ""];
    if (ev.depth) parts.push("思考深度 " + (DEPTH_TEXT[ev.depth] || ev.depth));
    if (ev.data_source) parts.push("数据：" + ev.data_source);
    const u = ev.usage;
    if (u && u.input) parts.push(`缓存命中 ${u.cached || 0}/${u.input} 输入词元`);
    return parts.filter(Boolean).join(" · ");
  }

  function chatEvent(ev) {
    switch (ev.type) {
      case "question":
        finishLive();
        bubble("you", "", ev.text, { voice: "语音", game: "游戏内面板" }[ev.source] || "打字");
        liveBubble = bubble("mentor pending", ROLE_TEXT[ev.role] || "导师", "");
        setTrail(liveBubble, ev.steps);
        break;
      case "step":
        setTrail(liveBubble, ev.steps, ev.gist, ev.note, ev.hint);
        break;
      case "answer_partial":
        if (!liveBubble) liveBubble = bubble("mentor pending", "导师", "");
        setBubbleText(liveBubble, ev.text || "");
        break;
      case "answer_done":
        if (!liveBubble) liveBubble = bubble("mentor", ROLE_TEXT[ev.role] || "导师", "");
        setBubbleText(liveBubble, ev.text || "");
        setTrail(liveBubble, ev.steps);
        finishLive(answerMeta(ev));
        break;
      case "answer_cancelled":
        if (liveBubble && !liveBubble.querySelector(".text").textContent) setBubbleText(liveBubble, "（已打断）");
        finishLive(ev.remembered ? "已打断 · 这个问题导师记着，可以接着补充" : "已打断");
        break;
      case "say":
        bubble("say", SAY_TEXT[ev.kind] || "导师", ev.text || "");
        break;
      case "error":
        if (liveBubble && !liveBubble.querySelector(".text").textContent) {
          liveBubble.remove();
          liveBubble = null;
        } else {
          finishLive();
        }
        bubble("error", "", ev.text || "出错了");
        break;
      default:
        break;
    }
  }

  function renderTranscript() {
    $("#chat").replaceChildren(el("div", { class: "chat-empty", id: "chat-empty" }, "启动导师后，在游戏里按住说话键提问，在下面打字，或在游戏内「局势速览」面板里点「请导师分析本回合」。导师的回答和每回合提醒都会显示在这里。"));
    liveBubble = null;
    for (const ev of S.transcript || []) chatEvent(ev);
  }

  async function sendAsk() {
    const input = $("#ask-input");
    const text = input.value.trim();
    if (!text) return;
    if (S.engine.state !== "running") {
      toast("导师还没启动：先点左边的“启动导师”", "warn");
      return;
    }
    const result = await run("ask", { text, speak: $("#ask-speak").checked });
    if (result) input.value = "";
  }
  $("#btn-ask").addEventListener("click", sendAsk);
  $("#ask-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) sendAsk();
  });
  $("#btn-briefing").addEventListener("click", () => run("briefing"));
  $("#btn-interrupt").addEventListener("click", () => run("interrupt"));

  // Thinking depth of deep analysis: takes effect at once, no restart. Also
  // changed by voice ("思考深度调到快") and in the game's 局势速览 panel.
  function renderDepth() {
    const level = (S && S.depth) || "normal";
    for (const b of $$("#depth-seg button")) b.classList.toggle("on", b.dataset.depth === level);
  }
  for (const b of $$("#depth-seg button")) {
    b.addEventListener("click", async () => {
      const level = b.dataset.depth;
      const result = await run("set_depth", { level });
      if (!result) return;
      S.depth = level;
      renderDepth();
      toast("思考深度：" + DEPTH_TEXT[level] + (result.sent ? "（已生效）" : "（导师启动后生效）"), "ok");
    });
  }
  $("#btn-clear").addEventListener("click", async () => {
    if (await run("clear_history")) {
      transcriptShown = false;
      S.transcript = [];
      renderTranscript();
      transcriptShown = true;
    }
  });

  // Hold-to-talk button: the same as the in-game key. Held, it turns blue
  // ("请说话…"); once the mentor hears a voice, red ("正在听…"): see renderTalk.
  function stopTalk() {
    if (!talking) return;
    talking = false;
    renderTalk();
    act("ptt", { down: false }).catch(() => {});
  }
  talk.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    if (!S || S.engine.state !== "running") {
      toast("导师还没启动：先点左边的“启动导师”", "warn");
      return;
    }
    talk.setPointerCapture(e.pointerId);
    talking = true;
    renderTalk();
    act("ptt", { down: true }).catch((err) => {
      toast(err.message, "error");
      stopTalk();
    });
  });
  talk.addEventListener("pointerup", stopTalk);
  talk.addEventListener("pointercancel", stopTalk);
  talk.addEventListener("lostpointercapture", stopTalk);

  // ---------------------------------------------------------------- settings
  const field = (name) => $(`[data-field="${name}"]`);
  const norm = (s) => String(s || "").split(",").map((x) => x.trim()).filter(Boolean).join(", ");

  function setOptions(select, pairs) {
    const keep = select.value;
    select.replaceChildren(...pairs.map(([value, label]) => el("option", { value }, label)));
    if (pairs.some(([value]) => value === keep)) select.value = keep;
  }

  function withCurrent(pairs, current) {
    if (current && !pairs.some(([value]) => value === current)) return [...pairs, [current, current + "（当前设置）"]];
    return pairs;
  }

  function fillOptions() {
    const o = S.options;
    setOptions($("#hotkey-preset"), [...o.hotkey_presets, ["__custom", "自定义（在右边编辑）"]]);
    setOptions(field("coach.teaching_level"), o.teaching_levels);
    const current = (name) => (settingsDirty ? field(name).value : S.settings[name]);
    setOptions(field("tts.edge_voice"), withCurrent(o.edge_voices, current("tts.edge_voice")));
    setOptions(field("tts.sapi_voice"), withCurrent([["", "自动（优先中文语音）"], ...(o.sapi_voices || []).map((v) => [v, v])], current("tts.sapi_voice")));
    const dev = o.devices || {};
    const def = (name) => (name ? `跟随 Windows（现在是 ${name}）` : "跟随 Windows 默认设备");
    setOptions(field("audio.input_device"), withCurrent([["", def(dev.default_input)], ...(dev.input || []).map((n) => [n, n])], current("audio.input_device")));
    setOptions(field("audio.output_device"), withCurrent([["", def(dev.default_output)], ...(dev.output || []).map((n) => [n, n])], current("audio.output_device")));
    renderDeviceNow();
    const rate = field("tts.edge_rate");
    const rateNow = current("tts.edge_rate");
    if (rateNow && ![...rate.options].some((opt) => opt.value === rateNow)) rate.append(el("option", { value: rateNow }, rateNow));
  }

  function fillSettings() {
    for (const input of $$("[data-field]")) {
      const value = S.settings[input.dataset.field];
      if (input.type === "checkbox") input.checked = !!value;
      else input.value = Array.isArray(value) ? value.join(", ") : value ?? "";
    }
    syncPresets();
    syncRanges();
    renderDeviceNow();
    // The device pickers stay folded away unless a device is pinned.
    $("#device-pin").open = !!(S.settings["audio.input_device"] || S.settings["audio.output_device"]);
    setDirty(false);
  }

  function syncPresets() {
    for (const sel of $$("[data-preset-for]")) {
      const value = norm(field(sel.dataset.presetFor).value);
      const match = [...sel.options].find((opt) => opt.value !== "__custom" && norm(opt.value) === value);
      sel.value = match ? match.value : "__custom";
    }
  }

  function syncRanges() {
    for (const out of $$("output[data-for]")) {
      const v = parseFloat(field(out.dataset.for).value);
      out.textContent = isNaN(v) ? "" : Math.round(v * 100) + "%";
    }
  }

  // What the mentor records from and plays to: Windows' default unless a device is pinned.
  function renderDeviceNow() {
    const dev = (S.options && S.options.devices) || {};
    const grid = $("#device-now");
    grid.replaceChildren();
    if (dev.error) {
      grid.append(el("span", { class: "k" }, "声音设备"), el("span", { class: "warn-text" }, dev.error));
      return;
    }
    for (const [kind, label] of [["input", "麦克风"], ["output", "扬声器"]]) {
      const pinned = field("audio." + kind + "_device").value;
      const now = dev["default_" + kind];
      const text = pinned ? `${pinned}（指定）` : now ? `${now}（跟随 Windows）` : "没有：在 Windows 声音设置里接入或启用一个";
      grid.append(el("span", { class: "k" }, label), el("span", {}, text));
    }
  }

  function setDirty(dirty) {
    settingsDirty = dirty;
    $("#btn-save").classList.toggle("dirty", dirty);
    $("#btn-save").textContent = dirty ? "保存设置 *" : "保存设置";
  }

  function collectSettings() {
    const values = {};
    for (const input of $$("[data-field]")) values[input.dataset.field] = input.type === "checkbox" ? input.checked : input.value;
    return values;
  }

  for (const input of $$("#page-settings [data-field]")) {
    const changed = () => {
      setDirty(true);
      syncPresets();
      syncRanges();
      renderDeviceNow();
    };
    input.addEventListener("input", changed);
    input.addEventListener("change", changed);
  }
  for (const sel of $$("[data-preset-for]")) {
    sel.addEventListener("change", () => {
      const target = field(sel.dataset.presetFor);
      if (sel.value === "__custom") {
        target.focus();
        return;
      }
      target.value = sel.value;
      setDirty(true);
    });
  }

  $("#btn-save").addEventListener("click", async () => {
    const result = await run("save_settings", { values: collectSettings() });
    if (!result) return;
    setDirty(false);
    toast(result.restart_needed ? "设置已保存。导师正在运行，点左边“立即重启”后生效。" : "设置已保存", "ok");
    await refresh();
  });
  $("#btn-reset").addEventListener("click", async () => {
    if (!confirm("恢复全部默认设置吗？当前配置文件会备份为 mentor.toml.bak。（API key 不受影响）")) return;
    if (await run("reset_settings", {}, "已恢复默认设置")) {
      setDirty(false);
      setModelsDirty(false);
      modelsSig = "";
      await refresh();
    }
  });
  $("#btn-refresh-devices").addEventListener("click", async () => {
    if (await run("refresh_devices", {}, "设备列表已刷新")) await refresh();
  });
  $("#btn-sound-settings").addEventListener("click", () => run("open_sound_settings"));
  $("#btn-sapi-voices").addEventListener("click", () => run("sapi_voices"));
  $("#btn-tts-try").addEventListener("click", () => {
    if (settingsDirty) toast("试听用的是已保存的设置；先点“保存设置”再试听新改动", "warn");
    run("tts_test", { text: "" });
  });

  // Hotkey recorder: press the key (or mouse side button) to use.
  const MOD_CODES = { ControlLeft: "lctrl", ControlRight: "rctrl", ShiftLeft: "lshift", ShiftRight: "rshift", AltLeft: "lalt", AltRight: "ralt", MetaLeft: "lwin", MetaRight: "rwin" };
  const SPECIAL_CODES = {
    Space: "space", Tab: "tab", CapsLock: "capslock", Backquote: "grave", Enter: "enter", Insert: "insert", Delete: "delete",
    Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown", ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left",
    ArrowRight: "right", Pause: "pause", ScrollLock: "scrolllock", Minus: "minus", Equal: "equals", BracketLeft: "lbracket",
    BracketRight: "rbracket", Backslash: "backslash", Semicolon: "semicolon", Quote: "quote", Comma: "comma", Period: "period", Slash: "slash",
  };
  function codeName(code) {
    if (MOD_CODES[code]) return MOD_CODES[code];
    if (SPECIAL_CODES[code]) return SPECIAL_CODES[code];
    let m = /^Key([A-Z])$/.exec(code);
    if (m) return m[1].toLowerCase();
    m = /^Digit(\d)$/.exec(code);
    if (m) return m[1];
    m = /^F(\d{1,2})$/.exec(code);
    if (m) return "f" + m[1];
    m = /^Numpad(\d)$/.exec(code);
    if (m) return "numpad" + m[1];
    return null;
  }
  const recordBtn = $("#btn-record-key");
  let recording = null;
  function addHotkey(spec) {
    const input = field("hotkey.push_to_talk");
    const list = norm(input.value).split(", ").filter(Boolean);
    if (!list.includes(spec)) list.push(spec);
    input.value = list.join(", ");
    setDirty(true);
    syncPresets();
    toast("已加入说话键：" + keyLabel(spec) + "（记得保存）", "ok");
  }
  function stopRecording() {
    if (!recording) return;
    window.removeEventListener("keydown", recording.down, true);
    window.removeEventListener("keyup", recording.up, true);
    window.removeEventListener("mousedown", recording.mouse, true);
    window.removeEventListener("mouseup", recording.block, true);
    window.removeEventListener("auxclick", recording.block, true);
    recording = null;
    recordBtn.textContent = "录制按键";
    recordBtn.classList.remove("primary");
  }
  recordBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (recording) {
      stopRecording();
      return;
    }
    recordBtn.textContent = "请按键…（Esc 取消）";
    recordBtn.classList.add("primary");
    let pendingModifier = null;
    const down = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      if (ev.code === "Escape") return stopRecording();
      if (ev.code === "ControlLeft" && pendingModifier === null && ev.getModifierState && ev.getModifierState("AltGraph")) return; // AltGr sends Ctrl+Alt
      const name = codeName(ev.code);
      if (!name) return;
      if (MOD_CODES[ev.code]) {
        pendingModifier = name; // decide on key-up: alone, or as part of a combination
        return;
      }
      const mods = [];
      if (ev.ctrlKey && !(ev.getModifierState && ev.getModifierState("AltGraph"))) mods.push("ctrl");
      if (ev.altKey) mods.push("alt");
      if (ev.shiftKey) mods.push("shift");
      stopRecording();
      addHotkey([...mods, name].join("+"));
    };
    const up = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      if (pendingModifier && MOD_CODES[ev.code] === pendingModifier) {
        const spec = pendingModifier;
        stopRecording();
        addHotkey(spec);
      }
    };
    const mouse = (ev) => {
      const name = { 1: "mbutton", 3: "xbutton1", 4: "xbutton2" }[ev.button];
      if (!name) return;
      ev.preventDefault();
      ev.stopPropagation();
      stopRecording();
      addHotkey(name);
    };
    const block = (ev) => {
      if (ev.button === 3 || ev.button === 4) ev.preventDefault();
    };
    recording = { down, up, mouse, block };
    window.addEventListener("keydown", down, true);
    window.addEventListener("keyup", up, true);
    window.addEventListener("mousedown", mouse, true);
    window.addEventListener("mouseup", block, true);
    window.addEventListener("auxclick", block, true);
  });

  // ---------------------------------------------------------------- models page
  // M is the draft being edited; it is sent whole (with typed keys) to save, list and test.
  let M = null;
  let modelsDirty = false;
  let modelsSig = "";
  let lastTestRow = "";
  const fetched = {}; // provider name -> model names read from the endpoint
  const testResults = {}; // "role:index" -> result of the last test
  const STAGES = [
    ["fast", "快速回答", "按住说话键提问时用。要快：建议选“不思考”。"],
    ["strategist", "深度分析", "问“怎么规划”“分析一下局势”这类问题时用，更慢但更深入。"],
    ["briefing", "回合提醒", "轮到你时主动提醒本回合要注意的事。一个都不填 = 跟快速回答用同样的模型。"],
  ];
  const isHttp = (kind) => kind === "openai" || kind === "openai_chat";
  const providerOf = (name) => M.providers.find((p) => p.name === name);
  const kindOf = (name) => (providerOf(name) || {}).kind || "";
  const providerLabel = (p) => p.label || p.name || "（未命名）";
  const splitList = (text) => String(text || "").split(/[,\n]/).map((x) => x.trim()).filter(Boolean);

  function renderModelsState() {
    const sig = JSON.stringify(S.models);
    if (!modelsDirty && sig !== modelsSig) {
      modelsSig = sig;
      loadModels();
    }
    if (S.options.qoder_models && S.options.qoder_models.length && !fetched.qodercn) fetched.qodercn = S.options.qoder_models;
    if (S.advisor.models && S.advisor.models.length && !fetched.agy) fetched.agy = S.advisor.models.map((m) => m[0]);
  }

  function loadModels() {
    M = JSON.parse(JSON.stringify(S.models));
    for (const p of M.providers) {
      p.key = "";
      p.isNew = false;
      p.modelsText = (p.models || []).join(", ");
      p.extraText = Object.keys(p.extra_body || {}).length ? JSON.stringify(p.extra_body) : "";
      p.headersText = Object.keys(p.headers || {}).length ? JSON.stringify(p.headers) : "";
    }
    for (const k of Object.keys(testResults)) delete testResults[k];
    setModelsDirty(false);
    setOptions($("#preset-select"), S.options.provider_presets.map((x) => [x.id, x.label]));
    renderModelsPage();
  }

  function setModelsDirty(dirty) {
    modelsDirty = dirty;
    const btn = $("#btn-models-save");
    btn.classList.toggle("dirty", dirty);
    btn.textContent = dirty ? "保存模型设置 *" : "保存模型设置";
  }
  const touched = () => setModelsDirty(true);

  function renderModelsPage() {
    if (!M) return;
    renderStages();
    renderProviders();
    renderStt();
    renderDatalists();
    syncTaskButtons();
  }

  function effortPairs(kind) {
    const labels = S.options.effort_labels || {};
    return (S.options.efforts_by_kind[kind] || [""]).map((e) => [e, labels[e] || e]);
  }

  function renderStages() {
    $("#stages").replaceChildren(...STAGES.map(([role, title, hint]) => stageBlock(role, title, hint)));
  }

  function stageBlock(role, title, hint) {
    const r = M.roles[role];
    const head = el("div", { class: "stage-head" }, el("h3", {}, title), el("span", { class: "muted small grow" }, hint));
    if (role === "strategist") {
      const cb = el("input", { type: "checkbox" });
      cb.checked = !!r.enabled;
      cb.addEventListener("change", () => {
        r.enabled = cb.checked;
        touched();
        renderStages();
      });
      head.append(el("label", { class: "check small" }, cb, "启用"));
    }
    if (role === "fast") {
      const sel = el("select", { class: "compact", title: "只对 OpenAI 官方接口有效" },
        el("option", { value: "" }, "OpenAI 标准档"), el("option", { value: "fast" }, "OpenAI fast 档（首字更快，价格翻倍）"));
      sel.value = r.service_tier || "";
      sel.addEventListener("change", () => {
        r.service_tier = sel.value;
        touched();
      });
      head.append(sel);
    }
    const rows = r.chain.map((entry, i) => chainRow(role, i, entry));
    if (!rows.length) rows.push(el("div", { class: "chain-empty muted small" }, role === "briefing" ? "（跟快速回答用同样的模型）" : "还没有模型：点下面的“添加”"));
    const add = el("button", { class: "btn ghost small", onclick: () => addChainRow(role) }, r.chain.length ? "+ 添加备选模型" : "+ 添加模型");
    return el("div", { class: "stage" + (role === "strategist" && !r.enabled ? " off" : "") }, head, el("div", { class: "chain" }, rows), add);
  }

  function chainRow(role, i, entry) {
    const chain = M.roles[role].chain;
    const kind = kindOf(entry.provider);
    const providerSel = el("select", { class: "c-provider", title: "接口" }, M.providers.map((p) => el("option", { value: p.name }, providerLabel(p))));
    providerSel.value = entry.provider;
    providerSel.addEventListener("change", () => {
      entry.provider = providerSel.value;
      const k = kindOf(entry.provider);
      if (!(S.options.efforts_by_kind[k] || [""]).includes(entry.effort)) entry.effort = "";
      entry.vision = !!S.options.vision_by_kind[k];
      if (!isHttp(k) && !(fetched[entry.provider] || []).includes(entry.model)) entry.model = "";
      touched();
      renderStages();
    });
    const model = el("input", { class: "c-model mono", list: "dl-" + entry.provider, spellcheck: "false", placeholder: isHttp(kind) ? "模型名（必填）" : "留空 = 默认模型", title: "模型：可以从下拉提示里选，也可以直接输入" });
    model.value = entry.model || "";
    model.addEventListener("input", () => {
      entry.model = model.value.trim();
      touched();
    });
    const effort = el("select", { class: "c-effort", title: "思考强度：越低越快" }, effortPairs(kind).map(([v, t]) => el("option", { value: v }, t)));
    effort.value = entry.effort || "";
    effort.addEventListener("change", () => {
      entry.effort = effort.value;
      touched();
    });
    const vision = el("input", { type: "checkbox" });
    vision.checked = !!entry.vision;
    vision.addEventListener("change", () => {
      entry.vision = vision.checked;
      touched();
    });
    const rowId = role + ":" + i;
    const result = el("div", { class: "c-result", "data-row": rowId });
    paintTestResult(result, testResults[rowId]);
    return el("div", { class: "chain-row" },
      el("span", { class: "idx", title: "第几个尝试" }, String(i + 1)),
      providerSel, model, effort,
      el("label", { class: "check small", title: "把游戏截图发给这个模型（不支持看图的模型请取消）" }, vision, "看图"),
      el("button", { class: "btn small", "data-task-btn": "test_model", title: "用这一行的设置问一句话，看首字时间", onclick: () => testRow(role, i) }, "测试"),
      el("button", { class: "icon-btn", title: "上移（先试）", disabled: i === 0, onclick: () => moveRow(role, i, -1) }, "↑"),
      el("button", { class: "icon-btn", title: "下移", disabled: i === chain.length - 1, onclick: () => moveRow(role, i, 1) }, "↓"),
      el("button", { class: "icon-btn danger", title: "删除这一行", onclick: () => {
        chain.splice(i, 1);
        clearTests();
        touched();
        renderStages();
      } }, "✕"),
      result);
  }

  function clearTests() {
    for (const k of Object.keys(testResults)) delete testResults[k];
  }

  function addChainRow(role) {
    const chain = M.roles[role].chain;
    const last = chain[chain.length - 1];
    const provider = last ? last.provider : (M.providers.find((p) => p.secret || p.key) || M.providers[0]).name;
    const k = kindOf(provider);
    chain.push({ provider, model: "", effort: role === "fast" && (S.options.efforts_by_kind[k] || []).includes("none") ? "none" : "", vision: !!S.options.vision_by_kind[k] });
    touched();
    renderStages();
    const rows = $$(`#stages .stage`)[STAGES.findIndex(([r]) => r === role)].querySelectorAll(".c-model");
    if (rows.length) rows[rows.length - 1].focus();
  }

  function moveRow(role, i, delta) {
    const chain = M.roles[role].chain;
    const j = i + delta;
    if (j < 0 || j >= chain.length) return;
    [chain[i], chain[j]] = [chain[j], chain[i]];
    clearTests();
    touched();
    renderStages();
  }

  function paintTestResult(box, r) {
    box.replaceChildren();
    box.className = "c-result";
    if (!r) return;
    if (r.pending) {
      box.classList.add("pending");
      box.append("正在测试……");
    } else if (r.error) {
      box.classList.add("bad");
      box.append("✘ " + r.error);
    } else {
      box.classList.add("good");
      box.append(`✔ ${r.backend}：首字 ${r.first_s ?? "—"} 秒，全部 ${r.total_s} 秒`, r.text ? el("span", { class: "muted" }, "　“" + r.text + "”") : "");
    }
  }

  function paintRow(rowId) {
    const box = $(`.c-result[data-row="${rowId}"]`);
    if (box) paintTestResult(box, testResults[rowId]);
  }

  async function testRow(role, i) {
    const entry = M.roles[role].chain[i];
    const rowId = role + ":" + i;
    const previous = lastTestRow;
    lastTestRow = rowId; // set before the call: a quick failure can arrive before the reply
    testResults[rowId] = { pending: true };
    paintRow(rowId);
    const res = await run("test_model", { draft: buildDraft(), provider: entry.provider, model: entry.model || "", effort: entry.effort || "", row: rowId });
    if (!res || res.already) {
      if (res && res.already) lastTestRow = previous; // the earlier test is still the one running
      delete testResults[rowId];
      paintRow(rowId);
    }
  }

  function renderProviders() {
    $("#providers").replaceChildren(...M.providers.map(providerCard));
  }

  function secretPill(p) {
    if (p.key) return el("span", { class: "pill gold" }, "新 key（保存后生效）");
    if (p.secret === "env") return el("span", { class: "pill ok" }, "key 来自环境变量");
    if (p.secret === "keyring") return el("span", { class: "pill ok" }, "key 已保存");
    return el("span", { class: "pill warn" }, "没有 key");
  }

  function providerCard(p) {
    const kindLabel = Object.fromEntries(S.options.kinds)[p.kind] || p.kind;
    const head = el("div", { class: "provider-head" },
      el("b", {}, providerLabel(p)),
      el("span", { class: "pill" }, kindLabel),
      isHttp(p.kind) ? secretPill(p) : null,
      el("span", { class: "grow" }),
      p.builtin ? null : el("button", { class: "btn ghost small danger-text", onclick: () => removeProvider(p) }, "删除接口"));
    const grid = el("div", { class: "form-grid" });
    const row = (label, input, hint) => {
      grid.append(el("label", {}, label), input);
      if (hint) grid.append(el("div", { class: "field-hint" }, hint));
    };
    const text = (key, attrs = {}) => {
      const input = el("input", { spellcheck: "false", ...attrs });
      input.value = p[key] || "";
      input.addEventListener("input", () => {
        p[key] = input.value;
        touched();
      });
      return input;
    };
    if (p.isNew) {
      const name = text("name", { class: "mono" });
      let oldName = p.name;
      name.addEventListener("change", () => {
        p.name = name.value.trim();
        for (const r of Object.values(M.roles)) for (const e of r.chain) if (e.provider === oldName) e.provider = p.name;
        if (M.stt.provider === oldName) M.stt.provider = p.name;
        if (fetched[oldName]) fetched[p.name] = fetched[oldName];
        oldName = p.name;
        renderModelsPage();
      });
      row("名字", name, "配置文件里用的名字：英文字母、数字、- 和 _");
    }
    const label = text("label", { placeholder: p.name });
    label.addEventListener("change", () => {
      renderStages();
      renderStt();
    });
    row("显示名", label);
    if (!p.builtin) {
      const kindSel = el("select", {}, S.options.kinds.map(([v, t]) => el("option", { value: v }, t)));
      kindSel.value = p.kind;
      kindSel.addEventListener("change", () => {
        p.kind = kindSel.value;
        for (const r of Object.values(M.roles)) {
          for (const e of r.chain) {
            if (e.provider !== p.name) continue;
            if (!(S.options.efforts_by_kind[p.kind] || [""]).includes(e.effort)) e.effort = "";
            e.vision = !!S.options.vision_by_kind[p.kind];
          }
        }
        touched();
        renderModelsPage();
      });
      row("类型", kindSel);
    }
    if (isHttp(p.kind)) {
      row("接口地址", text("base_url", { class: "mono", placeholder: p.kind === "openai" ? "留空 = OpenAI 官方" : "例如 https://api.siliconflow.cn/v1" }));
      const key = el("input", { type: "password", autocomplete: "off", spellcheck: "false", placeholder: p.secret === "keyring" ? "已保存；要换就粘贴新的 key" : "粘贴 API key" });
      key.value = p.key || "";
      key.addEventListener("input", () => {
        p.key = key.value.trim();
        touched();
      });
      key.addEventListener("change", () => {
        const pill = $(`[data-provider="${CSS.escape(p.name)}"] .provider-head .pill:nth-of-type(2)`);
        if (pill) pill.replaceWith(secretPill(p));
      });
      const keyRow = el("div", { class: "row-inline" }, key);
      if (p.secret === "keyring") keyRow.append(el("button", { class: "btn ghost small", onclick: () => deleteKey(p) }, "删除已保存的 key"));
      row("API key", keyRow, p.secret === "env" ? `正在用环境变量 ${p.api_key_env} 里的 key（它优先）` : "");
      row("代理", text("proxy", { placeholder: "例如 http://127.0.0.1:7890；直连留空" }));
      if (p.kind === "openai_chat") {
        const style = el("select", {}, S.options.effort_styles.map(([v, t]) => el("option", { value: v }, t)));
        style.value = p.effort_style || "";
        style.addEventListener("change", () => {
          p.effort_style = style.value;
          touched();
        });
        row("思考强度怎么传", style, "不同平台开关“思考”的参数不一样；不确定就选自动。");
      }
    } else {
      row("命令行", text("cli", { class: "mono", placeholder: p.kind === "qodercn" ? "留空 = 自动找 qoderclicn（组件页可安装）" : "agy" }));
      if (p.kind === "qodercn") {
        const warm = el("input", { type: "checkbox" });
        warm.checked = !!p.keep_warm;
        warm.addEventListener("change", () => {
          p.keep_warm = warm.checked;
          touched();
        });
        row("", el("label", { class: "check" }, warm, "预热：导师运行时提前开好一个进程（多占约 200 MB 内存，首字快 10 秒以上）"));
      }
    }
    const models = text("modelsText", { class: "mono", placeholder: "常用模型，用逗号分开（会出现在上面的下拉提示里）" });
    models.addEventListener("input", renderDatalists);
    const listBtn = el("button", { class: "btn small", "data-task-btn": "list_models", onclick: () => listModels(p) }, "读取模型列表");
    row("常用模型", el("div", { class: "row-inline" }, models, listBtn));
    grid.append(el("span"), el("div", { class: "model-chips", "data-chips": p.name }));
    const card = el("div", { class: "provider", "data-provider": p.name }, head, grid);
    if (isHttp(p.kind)) {
      const adv = el("div", { class: "form-grid" });
      const area = (key, placeholder) => {
        const t = el("textarea", { class: "mono", rows: 2, spellcheck: "false", placeholder });
        t.value = p[key] || "";
        t.addEventListener("input", () => {
          p[key] = t.value;
          touched();
        });
        return t;
      };
      adv.append(
        el("label", {}, "额外参数"), area("extraText", '每次请求都带上的参数（JSON），例如 {"top_p": 0.8}'),
        el("label", {}, "请求头"), area("headersText", '额外的请求头（JSON），例如 {"X-Title": "civ6"}'),
        el("label", {}, "key 环境变量"), (() => {
          const i = text("api_key_env", { class: "mono", placeholder: "可选：从这个环境变量读 key，例如 SILICONFLOW_API_KEY" });
          return i;
        })(),
      );
      card.append(el("details", { class: "adv" }, el("summary", {}, "高级"), adv));
    }
    paintChips(card.querySelector(".model-chips"), p);
    return card;
  }

  function paintChips(box, p) {
    if (!box) return;
    const names = fetched[p.name] || [];
    box.replaceChildren();
    if (!names.length) return;
    const have = new Set(splitList(p.modelsText));
    box.append(
      el("div", { class: "muted small" }, `读到 ${names.length} 个模型。点一个加进“常用模型”（各阶段的下拉提示里会有它）：`),
      el("div", { class: "chips" }, names.slice(0, 400).map((n) => el("span", {
        class: "chip" + (have.has(n) ? " on" : ""),
        onclick: () => {
          const list = splitList(p.modelsText);
          const at = list.indexOf(n);
          if (at >= 0) list.splice(at, 1);
          else list.push(n);
          p.modelsText = list.join(", ");
          touched();
          const input = $(`[data-provider="${CSS.escape(p.name)}"] .form-grid input.mono[placeholder^="常用模型"]`);
          if (input) input.value = p.modelsText;
          paintChips(box, p);
          renderDatalists();
        },
      }, n))),
    );
  }

  function renderDatalists() {
    if (!M) return;
    $("#model-lists").replaceChildren(...M.providers.map((p) => {
      const names = [...new Set([...splitList(p.modelsText), ...(fetched[p.name] || [])])];
      return el("datalist", { id: "dl-" + p.name }, names.map((n) => el("option", { value: n })));
    }));
  }

  function renderStt() {
    const st = M.stt;
    const http = M.providers.filter((p) => isHttp(p.kind));
    setOptions($("#stt-provider"), http.map((p) => [p.name, providerLabel(p)]));
    $("#stt-engine").value = st.engine;
    $("#stt-fallback").value = st.fallback;
    $("#stt-provider").value = st.provider;
    $("#stt-model").value = st.openai_model || "";
  }
  for (const [id, key] of [["#stt-engine", "engine"], ["#stt-fallback", "fallback"], ["#stt-provider", "provider"], ["#stt-model", "openai_model"]]) {
    $(id).addEventListener(id === "#stt-model" ? "input" : "change", () => {
      M.stt[key] = $(id).value.trim();
      touched();
    });
  }

  function buildDraft() {
    return {
      providers: M.providers.map((p) => ({
        name: (p.name || "").trim(),
        kind: p.kind,
        label: p.label || "",
        base_url: (p.base_url || "").trim(),
        proxy: (p.proxy || "").trim(),
        api_key_env: (p.api_key_env || "").trim(),
        effort_style: p.effort_style || "",
        cli: (p.cli || "").trim(),
        keep_warm: !!p.keep_warm,
        models: p.modelsText || "",
        extra_body: p.extraText || "",
        headers: p.headersText || "",
        key: p.key || "",
      })),
      roles: Object.fromEntries(Object.entries(M.roles).map(([name, r]) => [name, {
        enabled: !!r.enabled,
        service_tier: r.service_tier || "",
        chain: r.chain.map((e) => ({ provider: e.provider, model: e.model || "", effort: e.effort || "", vision: !!e.vision })),
      }])),
      stt: { ...M.stt },
    };
  }

  function addProvider() {
    const preset = S.options.provider_presets.find((x) => x.id === $("#preset-select").value) || S.options.provider_presets[S.options.provider_presets.length - 1];
    let name = preset.id;
    for (let n = 2; providerOf(name); n++) name = preset.id + "-" + n;
    M.providers.push({
      name, kind: "openai_chat", label: preset.id === "custom" ? "" : preset.label, base_url: preset.base_url || "", proxy: "",
      api_key_env: "", effort_style: preset.effort_style || "", models: [], extra_body: {}, headers: {}, cli: "", keep_warm: true,
      builtin: false, secret: null, key: "", isNew: true, modelsText: (preset.models || []).join(", "), extraText: "", headersText: "",
    });
    touched();
    renderModelsPage();
    const card = $(`[data-provider="${CSS.escape(name)}"]`);
    card.scrollIntoView({ block: "center" });
    const input = card.querySelector(preset.id === "custom" ? "input" : 'input[type="password"]');
    if (input) input.focus();
  }
  $("#btn-add-provider").addEventListener("click", addProvider);

  function removeProvider(p) {
    const uses = Object.values(M.roles).reduce((n, r) => n + r.chain.filter((e) => e.provider === p.name).length, 0);
    const text = `删除接口“${providerLabel(p)}”？` + (uses ? `\n各阶段里用到它的 ${uses} 行会一起删掉。` : "") + (p.secret === "keyring" ? "\n保存的 key 也会在保存时删除。" : "");
    if (!confirm(text)) return;
    M.providers = M.providers.filter((x) => x !== p);
    for (const r of Object.values(M.roles)) r.chain = r.chain.filter((e) => e.provider !== p.name);
    if (M.stt.provider === p.name) M.stt.provider = "openai";
    clearTests();
    touched();
    renderModelsPage();
  }

  async function deleteKey(p) {
    if (!confirm(`从 Windows 凭据管理器删除“${providerLabel(p)}”的 key？`)) return;
    if (await run("delete_secret", { provider: p.name }, "key 已删除")) {
      p.secret = null;
      renderProviders();
    }
  }

  async function listModels(p) {
    await run("list_models", { draft: buildDraft(), provider: p.name });
  }

  $("#btn-models-save").addEventListener("click", async () => {
    const result = await run("save_models", { draft: buildDraft() });
    if (!result) return;
    setModelsDirty(false);
    modelsSig = "";
    toast(result.restart_needed ? "模型设置已保存。导师正在运行，点左边“立即重启”后生效。" : "模型设置已保存", "ok");
    await refresh();
  });
  $("#btn-models-revert").addEventListener("click", () => {
    if (modelsDirty && !confirm("放弃还没保存的改动（包括刚填的 key）？")) return;
    loadModels();
  });

  // ---------------------------------------------------------------- window pin and opacity
  let opacityDragging = false;
  function renderWindowPrefs() {
    $("#pin-window").checked = !!S.panel.always_on_top;
    if (!opacityDragging) {
      $("#window-opacity").value = S.panel.opacity;
      $("#window-opacity-out").textContent = Math.round(S.panel.opacity * 100) + "%";
    }
  }
  $("#pin-window").addEventListener("change", () => run("window_prefs", { always_on_top: $("#pin-window").checked }));
  let opacityTimer = null;
  $("#window-opacity").addEventListener("input", () => {
    opacityDragging = true;
    const v = parseFloat($("#window-opacity").value);
    $("#window-opacity-out").textContent = Math.round(v * 100) + "%";
    clearTimeout(opacityTimer);
    opacityTimer = setTimeout(() => act("window_prefs", { opacity: v, preview: true }).catch(() => {}), 60);
  });
  $("#window-opacity").addEventListener("change", async () => {
    clearTimeout(opacityTimer);
    await run("window_prefs", { opacity: parseFloat($("#window-opacity").value) });
    opacityDragging = false;
  });

  // ---------------------------------------------------------------- agy advisor: terminal
  let term = null;
  let fitAddon = null;
  let termGen = -1;
  let termRunning = false;
  let termMode = "";
  let firstReplay = true;
  let termStarting = false;
  let inputBuf = "";
  let inputBusy = false;
  const TERM_HINT = "\x1b[90m点上面的“启动 agy”开始。agy 会通过 civ6-mcp 读取你的对局；“只开终端”只打开一个 PowerShell。\x1b[0m\r\n";
  const QUICK = [
    ["briefing", "全局局势与 3 条建议"],
    ["调用 civ6 的 inspect_save_file 解包最新 .Civ6Save 存档，并结合 get_log_telemetry(category='builds') 逐城检查我所有城市的建造队列与改进建议。", "解包存档 · 逐城队列"],
    ["先调用 civ6 的 get_mp_advisor_briefing 和 get_log_telemetry(category='units') 获取精确城市/科技/兵力账本，再调用 capture_game_screen(region='full') 结合画面地形与阵型给出本回合具体战术操作。", "账本 + 截屏看地形"],
    ["调用 civ6 的 get_log_telemetry 依次查看 category='research'、'envoys' 和 'combat'，给我科技/市政/政策卡排期、城邦使者与战线建议。", "科技政策 · 使者 · 战况"],
    ["/usage", "查看额度 /usage"],
  ];

  function onAdvisorShown() {
    if (!S.advisor.cli) scheduleRefresh(); // installed since the panel opened?
    initTerminal();
    setTimeout(fitNow, 60);
    if (!loaded.conversations && S.advisor.cli && !SHOTS) {
      loaded.conversations = true;
      run("conversations", { sort: $("#conv-sort").value });
    }
  }

  function initTerminal() {
    if (term) return;
    if (!window.Terminal || !window.FitAddon) {
      $("#terminal").replaceChildren(el("div", { class: "muted", style: "padding:12px" }, "终端组件没有加载（xterm.js）。"));
      return;
    }
    term = new window.Terminal({
      cursorBlink: true,
      fontFamily: '"Cascadia Mono", "Cascadia Code", Consolas, "Microsoft YaHei Mono", "Microsoft YaHei UI", monospace',
      fontSize: S.advisor.settings.font_size || 13,
      lineHeight: 1.18,
      scrollback: 5000,
      allowProposedApi: true,
      theme: {
        background: "#0b0f16", foreground: "#e4ecf5", cursor: "#d8b262", selectionBackground: "rgba(216, 178, 98, 0.30)",
        black: "#151c27", red: "#e06c75", green: "#52d18c", yellow: "#e5c07b", blue: "#61afef", magenta: "#c678dd", cyan: "#56b6c2", white: "#d5dde8",
      },
    });
    fitAddon = new window.FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open($("#terminal"));
    term.attachCustomKeyEventHandler((ev) => {
      if (ev.type !== "keydown") return true;
      if (ev.ctrlKey && ev.code === "KeyC" && term.hasSelection()) {
        copySelection();
        return false;
      }
      if (ev.ctrlKey && ev.shiftKey && ev.code === "KeyV") {
        pasteClipboard();
        return false;
      }
      return true;
    });
    $("#terminal").addEventListener("contextmenu", (e) => {
      e.preventDefault();
      if (term.hasSelection()) copySelection();
      else pasteClipboard();
    });
    term.onData(sendInput);
    new ResizeObserver(() => scheduleFit()).observe($("#terminal"));
    fitNow();
    connectTerm();
  }

  function copySelection() {
    const text = term.getSelection();
    term.clearSelection();
    if (!text) return;
    navigator.clipboard.writeText(text).then(() => toast("已复制", "ok")).catch(() => toast("复制失败：请用 Ctrl+C", "warn"));
  }

  function pasteClipboard() {
    if (!navigator.clipboard || !navigator.clipboard.readText) {
      toast("这里不能直接读剪贴板：请按 Ctrl+V 粘贴", "warn");
      return;
    }
    navigator.clipboard.readText().then((t) => t && sendInput(t)).catch(() => toast("读不到剪贴板：请按 Ctrl+V 粘贴", "warn"));
  }

  let fitTimer = null;
  function scheduleFit() {
    clearTimeout(fitTimer);
    fitTimer = setTimeout(fitNow, 120);
  }

  function fitNow() {
    if (!term || !fitAddon || page !== "advisor") return;
    const before = term.cols + "x" + term.rows;
    try {
      fitAddon.fit();
    } catch (err) {
      return;
    }
    if (termRunning && term.cols + "x" + term.rows !== before) act("term_resize", { cols: term.cols, rows: term.rows }).catch(() => {});
  }

  function connectTerm() {
    const es = new EventSource("/api/term?token=" + encodeURIComponent(TOKEN));
    es.onmessage = (m) => {
      let msg;
      try {
        msg = JSON.parse(m.data);
      } catch (err) {
        return;
      }
      try {
        termMessage(msg);
      } catch (err) {
        reportError("term " + msg.type + ": " + err.message);
      }
    };
  }

  function termMessage(msg) {
    switch (msg.type) {
      case "replay":
        termGen = msg.gen;
        term.reset();
        if (msg.data) term.write(msg.data);
        setTermRunning(!!msg.running, S.advisor.terminal.mode);
        if (!msg.data && !msg.running) term.write(TERM_HINT);
        if (firstReplay) {
          firstReplay = false;
          if (!msg.running && S.advisor.settings.auto_launch && S.advisor.cli && !SHOTS) startTerm("agy");
        }
        break;
      case "reset":
        termGen = msg.gen;
        term.reset();
        setTermRunning(true, termMode);
        break;
      case "output":
        if (msg.gen === termGen) term.write(msg.data);
        break;
      case "exit":
        if (msg.gen === termGen) {
          term.write(msg.text || "");
          setTermRunning(false);
        }
        break;
      default:
        break;
    }
  }

  function setTermRunning(running, mode) {
    termRunning = running;
    if (mode !== undefined) termMode = mode || termMode;
    $("#term-dot").className = "dot " + (termStarting ? "starting" : running ? "running" : "");
    $("#term-label").textContent = termStarting ? "正在启动……" : running ? (termMode === "agy" ? "agy 运行中" : "终端运行中") : "终端未启动";
    $("#btn-term-stop").disabled = !running;
    $("#btn-term-agy").textContent = running && termMode === "agy" ? "重新启动 agy" : "启动 agy";
  }

  async function startTerm(mode, resumeId = "") {
    initTerminal();
    if (!term) return;
    if (mode === "agy" && !S.advisor.cli) {
      toast("没有找到 agy：先安装 Antigravity 并登录一次", "warn");
      return;
    }
    fitNow();
    termStarting = true;
    termMode = mode;
    setTermRunning(termRunning);
    const r = await run("term_start", { mode, resume_id: resumeId, cols: term.cols, rows: term.rows });
    termStarting = false;
    setTermRunning(!!r || termRunning, mode);
    if (r) term.focus();
  }

  function sendInput(data) {
    if (!termRunning) return;
    inputBuf += data;
    if (!inputBusy) flushInput();
  }

  async function flushInput() {
    inputBusy = true;
    while (inputBuf) {
      const data = inputBuf.slice(0, 4000);
      inputBuf = inputBuf.slice(4000);
      try {
        await act("term_input", { data });
      } catch (err) {
        inputBuf = "";
        toast(err.message, "error");
        break;
      }
    }
    inputBusy = false;
  }

  function quickPrompt(prompt) {
    if (!termRunning || termMode !== "agy") {
      toast("先点“启动 agy”", "warn");
      return;
    }
    let text = prompt;
    if (prompt === "briefing") {
      const extra = [];
      if (matchCtx.match_id && matchCtx.match_id !== "live") extra.push("归档对局 " + matchCtx.match_id);
      if (matchCtx.target_turn) extra.push(`第 ${matchCtx.target_turn} 回合（时间轴）`);
      text = extra.length
        ? `先调用 civ6 的 get_mp_advisor_briefing 和 get_log_telemetry(category='research') 获取【${extra.join(" · ")}】的全量量化账本（不要凭猜测），给出 3 条最关键的策略建议。`
        : "先调用 civ6 的 get_mp_advisor_briefing（融合最新 .Civ6Save 存档解包、全部城市队列、科技市政政策与原生日志），分析我当前回合局势并给出 3 条最优先的具体建议。";
    }
    sendInput(text + "\r");
    term.focus();
  }

  $("#quick-prompts").replaceChildren(...QUICK.map(([prompt, label]) => el("button", { class: "btn small ghost", title: prompt === "briefing" ? "按“对局”页选的对局和回合来分析" : prompt, onclick: () => quickPrompt(prompt) }, label)));
  $("#btn-term-agy").addEventListener("click", () => startTerm("agy"));
  $("#btn-term-shell").addEventListener("click", () => startTerm("shell"));
  $("#btn-term-stop").addEventListener("click", async () => {
    if (await run("term_stop")) setTermRunning(false);
  });
  async function setFont(delta) {
    if (!term) return;
    const size = Math.max(10, Math.min(24, (term.options.fontSize || 13) + delta));
    term.options.fontSize = size;
    fitNow();
    await act("advisor_save", { values: { font_size: size } }).catch(() => {});
  }
  $("#btn-font-minus").addEventListener("click", () => setFont(-1));
  $("#btn-font-plus").addEventListener("click", () => setFont(1));

  // ---------------------------------------------------------------- agy advisor: settings, account, conversations
  let advDirty = false;
  let advSig = "";
  let convs = [];
  const selectedConvs = new Set();
  let matchCtx = { match_id: "live", target_turn: null };

  function renderAdvisorState() {
    const a = S.advisor;
    setOptions($('[data-adv="agy_effort"]'), effortPairs("agy"));
    const sig = JSON.stringify([a.settings, S.settings["game.local_player"]]);
    if (!advDirty && sig !== advSig) {
      advSig = sig;
      for (const input of $$("[data-adv]")) {
        const key = input.dataset.adv;
        const value = key === "local_player" ? S.settings["game.local_player"] : a.settings[key];
        if (input.type === "checkbox") input.checked = !!value;
        else input.value = value ?? "";
      }
    }
    $("#agy-cli-adv").textContent = a.cli || "没有找到";
    $("#agy-mcp-cmd").textContent = (a.mcp_command || []).map((x) => (/\s/.test(x) ? `"${x}"` : x)).join(" ");
    $("#agy-missing").classList.toggle("hidden", !!a.cli);
    $("#btn-term-agy").disabled = !a.cli;
    for (const id of ["#btn-agy-status", "#btn-agy-models", "#btn-conv-refresh", "#btn-conv-compact", "#btn-conv-delete", "#btn-conv-clean"]) {
      if (!a.cli) $(id).disabled = true;
    }
    $("#dl-agy-models").replaceChildren(...(a.models || []).map(([id, label]) => el("option", { value: id }, label)));
    if (term && !termStarting) setTermRunning(termRunning);
  }

  function setAdvDirty(dirty) {
    advDirty = dirty;
    const btn = $("#btn-advisor-save");
    btn.classList.toggle("dirty", dirty);
    btn.textContent = dirty ? "保存并注册 *" : "保存并注册";
  }
  for (const input of $$("[data-adv]")) {
    input.addEventListener("input", () => setAdvDirty(true));
    input.addEventListener("change", () => setAdvDirty(true));
  }
  $("#btn-advisor-save").addEventListener("click", async () => {
    const values = {};
    for (const input of $$("[data-adv]")) values[input.dataset.adv] = input.type === "checkbox" ? input.checked : input.value.trim();
    const r = await run("advisor_save", { values, sync: !!S.advisor.cli });
    if (!r) return;
    setAdvDirty(false);
    advSig = "";
    toast(S.advisor.cli ? "已保存，正在把 civ6-mcp 注册到 agy……" : "已保存。装好 agy 后启动时会自动注册。", "ok");
    if (termRunning && termMode === "agy") toast("正在运行的 agy 还在用旧设置：点“结束”再“启动 agy”", "warn");
  });
  $("#btn-agy-status").addEventListener("click", () => run("agy_status"));
  $("#btn-agy-models").addEventListener("click", () => run("agy_models"));

  function renderAccount(r) {
    if (!r) return;
    $("#agy-account").textContent = r.account || "—";
    $("#agy-usage").replaceChildren(...(r.usage || []).map((u) => el("li", {}, u)));
  }

  function matchName(id) {
    if (!id || id === "live") return "实时对局";
    const m = matchData && matchData.archived.find((x) => x.match_id === id);
    return m ? m.name : id;
  }

  let convTotals = { total_count: 0, total_size: "0" };
  function renderConversations(r) {
    if (r) {
      convs = r.conversations || [];
      convTotals = { total_count: r.total_count, total_size: r.total_size };
    }
    $("#conv-summary").textContent = `共 ${convTotals.total_count} 个会话，占用 ${convTotals.total_size}。“继续”会在上面的终端里接着聊。`;
    const list = $("#conv-list");
    list.replaceChildren(...convs.map(convRow));
    if (!convs.length) list.append(el("div", { class: "muted small", style: "padding:8px 0" }, "还没有会话"));
  }

  function convRow(c) {
    const cb = el("input", { type: "checkbox", title: "选中" });
    cb.checked = selectedConvs.has(c.id);
    cb.addEventListener("change", () => (cb.checked ? selectedConvs.add(c.id) : selectedConvs.delete(c.id)));
    const info = [c.modified, c.size, c.alias ? c.title : "", c.match_id ? "对局：" + matchName(c.match_id) : ""].filter(Boolean).join(" · ");
    return el("div", { class: "conv-row" + (c.pinned ? " pinned" : "") },
      cb,
      el("button", { class: "icon-btn star" + (c.pinned ? " on" : ""), title: c.pinned ? "取消置顶" : "置顶", onclick: () => convMeta(c, { pinned: !c.pinned }) }, c.pinned ? "★" : "☆"),
      el("div", { class: "conv-main" },
        el("div", { class: "conv-title" }, c.alias || c.title),
        el("div", { class: "muted small" }, info),
        c.note && el("div", { class: "conv-note small" }, c.note)),
      el("button", { class: "btn small primary", disabled: !S.advisor.cli, onclick: () => startTerm("agy", c.id) }, "继续"),
      el("button", { class: "btn small ghost", onclick: () => editConv(c) }, "备注"),
      el("button", { class: "btn small ghost", title: "关联到“对局”页现在选的对局", onclick: () => convMeta(c, { match_id: matchCtx.match_id || "live" }) }, "关联对局"));
  }

  async function convMeta(c, values) {
    const r = await run("conv_meta", { id: c.id, ...values });
    if (!r) return;
    Object.assign(c, values);
    convs.sort((a, b) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0));
    renderConversations(null);
  }

  function editConv(c) {
    const alias = prompt("给这个会话起个名字（留空 = 用 agy 的标题）：", c.alias || "");
    if (alias === null) return;
    const note = prompt("备注（可选）：", c.note || "");
    if (note === null) return;
    convMeta(c, { alias, note });
  }

  $("#btn-conv-refresh").addEventListener("click", () => run("conversations", { sort: $("#conv-sort").value }));
  $("#conv-sort").addEventListener("change", () => run("conversations", { sort: $("#conv-sort").value }));
  $("#btn-conv-compact").addEventListener("click", () => {
    const ids = [...selectedConvs];
    if (!ids.length) return toast("先勾选要压缩的会话", "warn");
    run("conv_compact", { ids, delete_backups: false });
  });
  $("#btn-conv-delete").addEventListener("click", () => {
    const ids = [...selectedConvs];
    if (!ids.length) return toast("先勾选要删除的会话", "warn");
    if (!confirm(`删除选中的 ${ids.length} 个会话？删除后不能恢复。`)) return;
    run("conv_clean", { ids });
  });
  $("#btn-conv-clean").addEventListener("click", () => {
    const older = $("#conv-older").value.trim();
    const keep = parseInt($("#conv-keep").value || "0", 10) || 0;
    if (!older && !keep) return toast("填一个条件：多久以前（例如 7d），或保留最近几个", "warn");
    if (!confirm(`删除${older ? " " + older + " 以前的" : ""}会话${keep ? "，至少保留最近 " + keep + " 个" : ""}？删除后不能恢复。`)) return;
    run("conv_clean", { ids: [], older_than: older, keep_recent: keep });
  });

  // ---------------------------------------------------------------- matches
  let matchData = null;
  let matchTurns = [];
  const SOURCE_NAMES = { logs: "联机日志", saves: "存档", observer: "观察 Mod / 游戏日志", screen: "游戏画面", tuner: "FireTuner" };

  function renderMatches(r) {
    if (!r) return;
    matchData = r;
    matchCtx = r.context || matchCtx;
    matchTurns = r.turns || [];
    const live = r.live || {};
    const liveLabel = "实时对局" + (live.available ? `（第 ${live.latest_turn} 回合${live.lobby_mode ? " · " + live.lobby_mode : ""}）` : "（还没有找到联机日志）");
    setOptions($("#ctx-match"), [["live", liveLabel], ...(r.archived || []).map((m) => [m.match_id, `${m.name}（第 ${m.min_turn ?? "?"}–${m.max_turn ?? "?"} 回合）`])]);
    $("#ctx-match").value = matchCtx.match_id;
    renderTurnSlider();
    const list = $("#match-list");
    list.replaceChildren(...(r.archived || []).map(matchRow));
    if (!(r.archived || []).length) list.append(el("div", { class: "muted small", style: "padding:6px 0" }, "还没有归档的对局"));
    renderSaves(r.save_groups || []);
  }

  function matchRow(m) {
    const info = [`第 ${m.min_turn ?? "?"}–${m.max_turn ?? "?"} 回合`, m.role, (m.humans || []).join("、"), m.created_at, fmtBytes(m.size_bytes)].filter(Boolean).join(" · ");
    const active = m.match_id === matchCtx.match_id;
    return el("div", { class: "match-row" + (active ? " active" : "") },
      el("div", { class: "grow" }, el("b", {}, m.name, active ? el("span", { class: "pill ok", style: "margin-left:8px" }, "agy 正在看") : ""), el("div", { class: "muted small" }, info), m.notes && el("div", { class: "small" }, m.notes)),
      el("button", { class: "btn small", disabled: active, onclick: () => setContext({ match_id: m.match_id, reset_turn: true }) }, "分析这一局"),
      el("button", { class: "btn small ghost", onclick: () => renameMatch(m) }, "改名"),
      el("button", { class: "btn small ghost danger-text", onclick: () => deleteMatch(m) }, "删除"));
  }

  function renderTurnSlider() {
    const slider = $("#ctx-turn");
    const turns = matchTurns;
    const out = $("#ctx-turn-out");
    if (!turns.length) {
      slider.disabled = true;
      out.textContent = "没有回合数据";
      return;
    }
    slider.disabled = turns.length < 2;
    slider.min = 0;
    slider.max = turns.length - 1;
    let idx = turns.length - 1;
    if (matchCtx.target_turn != null) {
      idx = 0;
      turns.forEach((t, i) => {
        if (t <= matchCtx.target_turn) idx = i;
      });
    }
    slider.value = idx;
    out.textContent = matchCtx.target_turn == null ? `最新（第 ${turns[turns.length - 1]} 回合）` : `第 ${turns[idx]} 回合`;
  }

  async function setContext(body) {
    const r = await run("context_set", body);
    if (!r) return;
    matchCtx = r.context;
    matchTurns = r.turns || [];
    $("#ctx-match").value = matchCtx.match_id;
    renderTurnSlider();
    if (matchData) {
      matchData.context = matchCtx;
      $("#match-list").replaceChildren(...(matchData.archived || []).map(matchRow));
    }
    toast(`agy 现在分析：${matchName(matchCtx.match_id)}${matchCtx.target_turn ? "，第 " + matchCtx.target_turn + " 回合" : "，最新回合"}`, "ok");
  }

  $("#ctx-match").addEventListener("change", () => setContext({ match_id: $("#ctx-match").value, reset_turn: true }));
  $("#ctx-turn").addEventListener("input", () => {
    const i = parseInt($("#ctx-turn").value, 10);
    $("#ctx-turn-out").textContent = i === matchTurns.length - 1 ? `最新（第 ${matchTurns[i]} 回合）` : `第 ${matchTurns[i]} 回合`;
  });
  $("#ctx-turn").addEventListener("change", () => {
    const i = parseInt($("#ctx-turn").value, 10);
    setContext(i >= matchTurns.length - 1 ? { reset_turn: true } : { target_turn: matchTurns[i] });
  });
  $("#btn-ctx-latest").addEventListener("click", () => setContext({ reset_turn: true }));
  $("#btn-matches-refresh").addEventListener("click", () => {
    run("matches");
    run("sources");
  });
  $("#btn-sources").addEventListener("click", () => run("sources"));
  $("#btn-archive").addEventListener("click", () => run("match_archive", { name: $("#archive-name").value.trim() }));

  async function renameMatch(m) {
    const name = prompt("新的名字：", m.name);
    if (name === null || !name.trim()) return;
    const notes = prompt("备注（可选）：", m.notes || "");
    if (notes === null) return;
    if (await run("match_rename", { id: m.match_id, name: name.trim(), notes }, "已改名")) run("matches");
  }

  async function deleteMatch(m) {
    if (!confirm(`删除归档“${m.name}”？只删除归档的副本，游戏存档不受影响。`)) return;
    if (await run("match_delete", { id: m.match_id }, "已删除")) run("matches");
  }

  function renderSources(r) {
    if (!r) return;
    const src = r.sources || {};
    $("#sources").replaceChildren(...Object.entries(SOURCE_NAMES).map(([key, name]) => {
      const s = src[key] || {};
      return el("div", { class: "source-row" },
        el("span", { class: "dot " + (s.online ? "running" : s.partial ? "partial" : "") }),
        el("b", {}, name),
        el("span", { class: "muted" }, s.detail || ""));
    }));
    const humans = r.humans || [];
    const me = S.settings["game.local_player"] || "";
    const box = $("#humans");
    box.replaceChildren();
    if (!humans.length) return;
    box.append(
      el("div", { class: "small muted" }, "你是哪一位？点一下告诉导师和 agy（" + (me ? "现在设的是 " + me : "现在是自动识别" + (r.local_player ? "：" + r.local_player : "")) + "）："),
      el("div", { class: "chips" },
        humans.map((h) => el("span", { class: "chip" + (String(h.id) === me ? " on" : ""), title: h.hint || "", onclick: () => setLocalPlayer(String(h.id), h.label) }, h.label)),
        me ? el("span", { class: "chip", onclick: () => setLocalPlayer("", "自动识别") }, "改回自动识别") : ""),
    );
  }

  async function setLocalPlayer(id, label) {
    if (await run("advisor_save", { values: { local_player: id } }, "已设为：" + label)) {
      advSig = "";
      run("sources");
    }
  }

  function renderSaves(groups) {
    const box = $("#save-groups");
    box.classList.remove("muted");
    if (!groups.length) {
      box.replaceChildren(el("div", { class: "muted" }, "没有找到存档"));
      return;
    }
    box.replaceChildren(...groups.map((g, gi) => el("details", { class: "save-group", open: gi === 0 },
      el("summary", {},
        el("b", {}, g.label),
        el("span", { class: "muted small" }, `　${g.count} 个 · 最新第 ${g.latest_turn ?? "?"} 回合${g.era ? " · " + g.era : ""}`),
        el("button", { class: "btn ghost small", onclick: (e) => {
          e.preventDefault();
          run("open_path", { which: "save_folder", path: g.folder });
        } }, "打开文件夹")),
      el("div", { class: "save-rows" }, g.saves.map((s) => el("div", { class: "save-row" },
        el("span", { class: "mono" }, s.name),
        el("span", {}, s.turn != null ? `第 ${s.turn} 回合` : ""),
        el("span", { class: "muted" }, [s.header_civ, s.era, s.difficulty].filter(Boolean).join(" · ")),
        el("span", { class: "muted" }, s.modified)))))));
  }

  // ---------------------------------------------------------------- mod
  function renderMod() {
    const m = S.mod;
    let tone;
    let icon;
    let title;
    if (!m.installed) [tone, icon, title] = ["fail", "✘", "还没安装"];
    else if (m.installed === m.expected) [tone, icon, title] = ["ok", "✔", "已安装，是当前版本"];
    else [tone, icon, title] = ["warn", "!", "装的是旧版本，建议更新"];
    $("#mod-badge").className = "mod-badge " + tone;
    $("#mod-badge").textContent = icon;
    $("#mod-title").textContent = title;
    $("#mod-detail").replaceChildren(
      "当前版本指纹 ", el("span", { class: "fp" }, m.expected || "…"),
      m.installed && m.installed !== m.expected ? ["，已装的是 ", el("span", { class: "fp" }, m.installed)] : "",
      el("br"), m.path,
    );
    $("#btn-mod-install").textContent = !m.installed ? "一键安装" : m.installed === m.expected ? "重新安装" : "更新到当前版本";
    $("#btn-mod-uninstall").disabled = !m.installed;
    $("#mod-first-run").classList.toggle("hidden", !!m.mods_dir_exists || !!m.installed);
    $("#mod-export-path").textContent = m.last_export ? "上次生成的安装包：" + m.last_export : "";
  }
  $("#btn-mod-install").addEventListener("click", () => run("install_mod"));
  $("#btn-mod-export").addEventListener("click", () => run("export_mod"));
  $("#btn-mod-uninstall").addEventListener("click", async () => {
    if (!confirm("从 Mods 文件夹删除观察 Mod？（只删除它自己的文件夹）")) return;
    await run("uninstall_mod", {}, "观察 Mod 已卸载");
  });

  // ---------------------------------------------------------------- components
  function setPill(node, tone, text) {
    node.className = "pill" + (tone ? " " + tone : "");
    node.textContent = text;
  }

  function renderComponents() {
    const c = S.components;
    setPill($("#sv-pill"), c.sensevoice.ready ? "ok" : "fail", c.sensevoice.ready ? "已就绪" : "未下载");
    $("#sv-path").textContent = c.sensevoice.path;
    $("#btn-sv-download").textContent = c.sensevoice.ready ? "重新下载" : "下载";
    const q = c.qoder;
    if (!q.cli) setPill($("#qoder-pill"), "fail", "未安装");
    else if (!q.logged_in) setPill($("#qoder-pill"), "warn", "未登录");
    else setPill($("#qoder-pill"), "ok", "可用");
    $("#qoder-cli").textContent = q.cli || q.reason || "未找到";
    if (!handled.qoder_status_text) $("#qoder-login").textContent = q.logged_in ? "已登录" : "未登录";
    $("#btn-qoder-login").disabled = !q.cli;
    $("#btn-qoder-status").disabled = !q.cli;
    $("#btn-qoder-models").disabled = !q.cli;
    if (q.models && q.models.length) renderQoderModels(q.models);
    setPill($("#agy-pill"), c.agy.cli ? "ok" : "", c.agy.cli ? "已安装" : "未安装（可选）");
    $("#agy-cli").textContent = c.agy.cli || "没有找到 agy";
  }

  function renderQoderModels(models) {
    fetched.qodercn = models;
    if (M) {
      const p = providerOf("qodercn");
      if (p) paintChips($(`[data-provider="qodercn"] .model-chips`), p);
      renderDatalists();
    }
    $("#qoder-models").replaceChildren(
      el("div", { class: "muted small" }, `Qoder 可用 ${models.length} 个模型。在“模型”页的各阶段里选“Qoder CN”后，模型框的下拉提示里就有它们。`),
      el("div", { class: "chips" }, models.map((m) => el("span", { class: "chip static" }, m))),
    );
  }

  $("#btn-sv-download").addEventListener("click", () => run("download_model", { proxy: $("#sv-proxy").value.trim(), force: !!S.components.sensevoice.ready }));
  $("#btn-sv-mirror").addEventListener("click", () => run("download_model", { mirror: "https://hf-mirror.com", proxy: $("#sv-proxy").value.trim(), force: !!S.components.sensevoice.ready }));
  $("#btn-qoder-install").addEventListener("click", () => run("install_qoder"));
  $("#btn-qoder-login").addEventListener("click", () => run("qoder_login", {}, "已打开 Qoder 登录窗口：在浏览器里登录，完成后点“检查登录”"));
  $("#btn-qoder-status").addEventListener("click", () => run("qoder_status"));
  $("#btn-qoder-models").addEventListener("click", () => run("qoder_models"));

  // Tools folder
  let toolsTouched = false;
  function renderToolsDir() {
    const t = S.tools;
    setPill($("#tools-pill"), t.custom ? "gold" : "ok", t.custom ? "自定义位置" : "默认位置");
    if (!toolsTouched) $("#tools-dir").value = t.dir;
    $("#tools-kv").replaceChildren(
      el("span", { class: "k" }, "现在"), el("span", { class: "v mono" }, t.dir),
      el("span", { class: "k" }, "语音识别"), el("span", { class: "v" }, t.items.sensevoice.bytes ? fmtBytes(t.items.sensevoice.bytes) : "还没下载"),
      el("span", { class: "k" }, "Qoder"), el("span", { class: "v" }, t.items.qoder.bytes ? fmtBytes(t.items.qoder.bytes) : "还没安装"),
    );
    $("#btn-tools-default").disabled = !t.custom;
  }
  $("#tools-dir").addEventListener("input", () => (toolsTouched = true));
  $("#btn-tools-pick").addEventListener("click", async () => {
    const r = await run("pick_folder", { which: "tools", start: $("#tools-dir").value.trim() });
    if (r && r.path) {
      $("#tools-dir").value = r.path;
      toolsTouched = true;
    }
  });
  function moveTools(dir) {
    if (S.engine.state !== "stopped") {
      toast("导师正在用这些文件：先停止导师再移动", "warn");
      return;
    }
    run("tools_dir", { dir });
  }
  $("#btn-tools-move").addEventListener("click", () => {
    const dir = $("#tools-dir").value.trim();
    if (!dir) return toast("先填或选择一个文件夹", "warn");
    moveTools(dir);
  });
  $("#btn-tools-default").addEventListener("click", () => {
    if (confirm("把工具移回程序旁边的 tools 文件夹？\n" + S.tools.default)) moveTools("");
  });

  // ---------------------------------------------------------------- checks
  function renderChecks() {
    const box = $("#checks-list");
    box.replaceChildren();
    const checks = S.checks || [];
    if (!checks.length) {
      box.append(el("div", { class: "muted" }, "正在检查……"));
    } else {
      const groups = new Map();
      for (const c of checks) {
        if (!groups.has(c.group)) groups.set(c.group, []);
        groups.get(c.group).push(c);
      }
      for (const [group, items] of groups) {
        box.append(el("div", { class: "check-group" }, el("h3", {}, group), el("div", { class: "rows" }, items.map(checkRow))));
      }
    }
    $("#checks-at").textContent = S.checks_at ? "上次检查 " + new Date(S.checks_at * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "";
    const fails = checks.filter((c) => c.status === "fail").length;
    const warns = checks.filter((c) => c.status === "warn").length;
    const badge = $("#checks-badge");
    badge.classList.toggle("hidden", !fails && !warns);
    badge.classList.toggle("warn", !fails && !!warns);
    badge.textContent = String(fails || warns);
  }
  $("#btn-checks").addEventListener("click", () => run("run_checks", { online: false }));
  $("#btn-checks-online").addEventListener("click", () => run("run_checks", { online: true }));

  // ---------------------------------------------------------------- tools page
  $("#btn-tts").addEventListener("click", () => run("tts_test", { text: $("#tts-text").value }));
  for (const b of $$("[data-mic-start]")) b.addEventListener("click", startMicTest);
  $("#btn-bench").addEventListener("click", () => run("bench"));
  $("#btn-briefing-preview").addEventListener("click", () => run("briefing_preview"));
  $("#btn-shortcut").addEventListener("click", async () => {
    const result = await run("create_shortcut");
    if (result) toast("已在桌面创建快捷方式：" + result.path, "ok");
  });

  // Microphone test: the settings page (devices card) and the tools page show the
  // same test. Levels arrive live as mic_level events (the mentor's own microphone
  // and voice detector while it runs), the outcome as the task's result.
  const MIC_FLOOR_DB = -60;
  const micPct = (dbv) => Math.max(0, Math.min(100, ((dbv - MIC_FLOOR_DB) / -MIC_FLOOR_DB) * 100));
  function micBoxes(fn) {
    for (const box of $$("[data-mic-box]")) fn(box);
  }
  function micStatus(text) {
    micBoxes((box) => ($("[data-mic-status]", box).textContent = text));
  }
  function micLevel(dbv, voiced) {
    micBoxes((box) => {
      const fill = $(".mic-meter .fill", box);
      fill.style.width = micPct(dbv) + "%";
      fill.classList.toggle("voiced", !!voiced);
    });
  }
  function startMicTest() {
    micBoxes((box) => $("[data-mic-result]", box).replaceChildren());
    micLevel(MIC_FLOOR_DB, false);
    micStatus(S.engine.state === "running" ? "用导师正在用的麦克风测试……" : "正在打开麦克风……");
    run("mic_test", { seconds: 4 });
  }
  function micEvent(msg) {
    if (msg.type === "mic_test" && msg.phase === "recording") {
      micBoxes((box) => {
        const mark = $(".mic-meter .mark", box);
        mark.style.display = msg.threshold_db != null ? "block" : "none";
        if (msg.threshold_db != null) mark.style.left = micPct(msg.threshold_db) + "%";
      });
      micStatus("请说一句话，比如“我现在该造什么”" + (msg.device ? `（${msg.device}）` : ""));
    } else if (msg.type === "mic_test" && msg.phase === "recognizing") {
      micStatus("识别中……");
    } else if (msg.type === "mic_level") {
      micLevel(msg.db, msg.voiced);
      micStatus((msg.voiced ? "听到你在说话 · " : "请说一句话 · ") + "还剩 " + Math.ceil(msg.left) + " 秒");
    }
  }
  function renderMic(r, error) {
    micStatus(error ? "" : "测完了，可以再测一次。");
    micBoxes((box) => {
      const out = $("[data-mic-result]", box);
      out.replaceChildren();
      if (error) {
        out.append(el("div", { class: "mic-verdict fail" }, error));
        return;
      }
      if (!r) return;
      micLevel(r.peak_db ?? MIC_FLOOR_DB, r.voiced);
      out.append(el("div", { class: "mic-verdict " + (r.status || "ok") }, r.verdict || ""));
      if (r.text) out.append(el("div", { class: "mic-heard" }, "识别出：", el("q", {}, r.text)));
      const facts = [];
      if (r.device) facts.push("设备：" + r.device);
      if (r.peak_db != null) facts.push(`最大音量 ${r.peak_db} dB`);
      if (r.noise_db != null && r.noise_db > -90) facts.push(`背景 ${r.noise_db} dB`);
      facts.push(r.source === "engine" ? "由运行中的导师测试" : "导师未运行，由控制面板测试");
      out.append(el("div", { class: "mic-facts" }, facts.join(" · ")));
    });
  }

  function renderBench(r) {
    const box = $("#bench-result");
    box.replaceChildren();
    if (!r) return;
    if (r.tts) box.append(el("div", {}, `语音合成（${r.tts.engine}）：${r.tts.ms.join(" / ")} 毫秒`));
    if (r.fast) box.append(el("div", {}, `快速回答（${r.fast.backend || "?"}）：首字 ${r.fast.first_token_ms ?? "—"} 毫秒，全部 ${r.fast.total_ms} 毫秒`));
    if (!r.tts && !r.fast) box.append(el("div", { class: "muted" }, "没有可测的项目"));
    for (const n of r.notes || []) box.append(el("div", { class: "muted small" }, n));
  }

  // Storage and the data folder
  let dataDirTouched = false;
  function renderStorage(r) {
    if (!r) return;
    $("#storage-total").textContent = `一共 ${r.total_human}。数据文件夹：${r.data_dir}` + (r.custom ? "（自定义）" : "");
    $("#storage-list").replaceChildren(...Object.entries(r.buckets).map(([key, b]) => el("div", { class: "storage-row" },
      el("span", {}, b.label),
      el("span", { class: "num" }, b.count + " 项"),
      el("span", { class: "num" }, b.human),
      b.clearable ? el("button", { class: "btn ghost small", onclick: () => clearBucket(key, b) }, "清空") : el("span", { class: "muted small" }, "—"))));
  }
  async function clearBucket(key, b) {
    if (!confirm(`清空“${b.label}”？（${b.count} 项，${b.human}）\n游戏存档、对局归档和设置不受影响。`)) return;
    if (await run("storage_clear", { bucket: key }, "已清空")) run("storage");
  }
  $("#btn-storage").addEventListener("click", () => run("storage"));
  $("#btn-storage-export").addEventListener("click", () => run("storage_export"));
  $("#data-dir").addEventListener("input", () => (dataDirTouched = true));
  $("#btn-data-pick").addEventListener("click", async () => {
    const r = await run("pick_folder", { which: "data", start: $("#data-dir").value.trim() });
    if (r && r.path) {
      $("#data-dir").value = r.path;
      dataDirTouched = true;
    }
  });
  $("#btn-data-move").addEventListener("click", () => {
    const dir = $("#data-dir").value.trim();
    if (!dir || dir === S.paths.data_root) return toast("填一个新的文件夹", "warn");
    if (!confirm(`把数据复制到\n${dir}\n并改用它？原来的文件夹不会删除。完成后请关掉控制面板再打开。`)) return;
    run("data_dir", { dir });
  });

  // ---------------------------------------------------------------- tasks
  // Buttons the models page creates on the fly start enabled: disable those whose task is running.
  function syncTaskButtons() {
    for (const b of $$("#page-models [data-task-btn]")) {
      const t = S.tasks[b.dataset.taskBtn];
      b.disabled = !!t && t.state === "running";
    }
  }

  function renderTask(name, initial = false) {
    const t = S.tasks[name];
    for (const box of $$(`[data-task="${name}"]`)) {
      clearTimeout(hideTimers.get(box));
      if (!t || (initial && t.state !== "running")) {
        box.classList.add("hidden");
        continue;
      }
      box.className = "task-line " + t.state;
      box.replaceChildren();
      if (t.state === "running") {
        const fill = el("div", { class: "fill" + (t.progress == null ? " indeterminate" : "") });
        if (t.progress != null) fill.style.width = Math.round(t.progress * 100) + "%";
        box.append(el("div", { class: "bar" }, fill), el("div", {}, t.message || "进行中……"));
      } else if (t.state === "done") {
        box.append(el("div", {}, "✔ " + (TASK_DONE[name] || "完成")));
        hideTimers.set(box, setTimeout(() => box.classList.add("hidden"), 6000));
      } else {
        box.append(el("div", {}, "✘ " + (t.message || "失败")));
      }
    }
    for (const b of $$(`[data-task-btn="${name}"]`)) b.disabled = !!t && t.state === "running";
    if (t && t.state === "done" && handled[name] !== t.finished) {
      handled[name] = t.finished;
      onTaskDone(name, t.result, initial);
    } else if (t && t.state === "failed" && handled[name] !== t.finished) {
      handled[name] = t.finished;
      onTaskFailed(name, t.message || "", initial);
    }
    if (name === "agy_status" || name === "agy_models" || name.startsWith("conv")) renderAdvisorState();
  }

  function onTaskFailed(name, message, quiet) {
    if (name === "test_model" && lastTestRow) {
      testResults[lastTestRow] = { error: message };
      paintRow(lastTestRow);
      return; // shown under the row
    }
    if (name === "mic_test") {
      renderMic(null, message);
      return; // shown in the test box
    }
    if (!quiet) toast((TASK_NAME[name] || name) + "失败：" + message, "error");
  }

  function onTaskDone(name, r, quiet) {
    switch (name) {
      case "tts_test":
        $("#tts-result").textContent = r ? `${r.engine}：合成 ${r.synth_s} 秒，音频 ${r.audio_s} 秒` + (r.device ? `，播放设备：${r.device}` : "") : "";
        break;
      case "install_deps":
        if (!quiet) toast(S.engine.state === "running" ? "组件已装好，重启导师后生效" : "组件已装好", "ok");
        break;
      case "mic_test":
        renderMic(r);
        break;
      case "bench":
        renderBench(r);
        break;
      case "briefing_preview":
        $("#briefing-text").textContent = r || "（还没有对局数据）";
        break;
      case "qoder_status":
        handled.qoder_status_text = true;
        $("#qoder-login").textContent = r && r.logged_in ? "已登录" + (r.user ? "（" + r.user + "）" : "") : "未登录";
        if (!quiet) toast(r && r.logged_in ? "Qoder 已登录" : "Qoder 还没登录：点“登录”", r && r.logged_in ? "ok" : "warn");
        break;
      case "qoder_models":
        if (r && r.length) renderQoderModels(r);
        break;
      case "install_mod":
        if (!quiet && r) toast("观察 Mod 已安装（指纹 " + r.fingerprint + "）", "ok");
        break;
      case "export_mod":
        if (r) $("#mod-export-path").textContent = "已生成：" + r.path;
        if (!quiet) toast("安装包已生成，已在资源管理器里选中。把这个 zip 发给朋友即可。", "ok");
        break;
      case "download_model":
        if (!quiet && r) toast("识别模型已就绪（加载用了 " + r.load_s + " 秒）", "ok");
        break;
      case "install_qoder":
        if (!quiet && r) toast("Qoder 命令行已安装：" + r.version, "ok");
        break;
      case "list_models":
        if (r) {
          fetched[r.provider] = r.models || [];
          if (M && providerOf(r.provider)) paintChips($(`[data-provider="${CSS.escape(r.provider)}"] .model-chips`), providerOf(r.provider));
          renderDatalists();
          if (!quiet) toast(`读到 ${r.models.length} 个模型`, "ok");
        }
        break;
      case "test_model":
        if (r && r.row) {
          testResults[r.row] = r;
          paintRow(r.row);
        }
        break;
      case "move_tools":
        toolsTouched = false;
        if (!quiet && r) toast("工具文件夹已改为 " + r.dir, "ok");
        break;
      case "agy_sync":
        break;
      case "agy_status":
        renderAccount(r);
        break;
      case "agy_models":
        if (r) {
          fetched.agy = r.map((m) => m[0]);
          $("#dl-agy-models").replaceChildren(...r.map(([id, label]) => el("option", { value: id }, label)));
          renderDatalists();
          if (!quiet) toast(`agy 有 ${r.length} 个模型可选`, "ok");
        }
        break;
      case "conversations":
        renderConversations(r);
        break;
      case "conv_compact":
      case "conv_clean":
        selectedConvs.clear();
        if (!quiet) {
          if (r) toast(String(r), "ok");
          run("conversations", { sort: $("#conv-sort").value });
        }
        break;
      case "matches":
        renderMatches(r);
        break;
      case "match_archive":
        if (!quiet) {
          $("#archive-name").value = "";
          if (r) toast(r.message, "ok");
          run("matches");
        }
        break;
      case "sources":
        renderSources(r);
        break;
      case "storage":
        renderStorage(r);
        break;
      case "storage_export":
        if (!quiet && r) toast("备份已导出，已在资源管理器里选中：" + r.path, "ok");
        break;
      case "data_dir":
        dataDirTouched = false;
        if (!quiet && r) toast(`已复制 ${r.copied} 项到 ${r.dir}。关掉控制面板再打开后生效。`, "ok");
        break;
      default:
        break;
    }
  }

  // ---------------------------------------------------------------- logs
  function logRow(e) {
    const time = new Date(e.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
    return el("div", { class: "log-row " + e.level },
      el("span", { class: "t" }, time),
      el("span", { class: "lv" }, LEVEL_TEXT[e.level] || e.level),
      el("span", { class: "src" }, SOURCE_TEXT[e.source] || e.source),
      el("span", { class: "msg" }, e.text));
  }
  const showLog = (e) => (LEVEL_RANK[e.level] ?? 1) >= (LEVEL_RANK[$("#log-filter").value] ?? 1);
  function renderLogs() {
    const list = $("#log-list");
    list.replaceChildren(...logs.filter(showLog).map(logRow));
    if (!list.childElementCount) list.append(el("div", { class: "muted", style: "padding:8px 12px" }, "还没有日志"));
    list.scrollTop = list.scrollHeight;
  }
  function addLog(e) {
    logs.push(e);
    if (logs.length > 1500) logs.shift();
    if (showLog(e)) {
      const list = $("#log-list");
      const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
      if (list.firstChild && list.firstChild.classList && list.firstChild.classList.contains("muted")) list.firstChild.remove();
      list.append(logRow(e));
      while (list.childElementCount > 1500) list.firstChild.remove();
      if (stick) list.scrollTop = list.scrollHeight;
    }
    if (page !== "logs" && (LEVEL_RANK[e.level] ?? 1) >= 3) {
      problemCount++;
      renderLogBadge();
    }
  }
  function renderLogBadge() {
    const badge = $("#logs-badge");
    badge.classList.toggle("hidden", !problemCount);
    badge.textContent = String(problemCount);
  }
  $("#log-filter").addEventListener("change", renderLogs);
  $("#btn-log-clear").addEventListener("click", () => {
    logs.length = 0;
    renderLogs();
  });

  // ---------------------------------------------------------------- live events
  function engineEvent(ev) {
    switch (ev.type) {
      case "status":
        liveStatus = ev;
        if (ev.activity) activity = ev.activity;
        renderTiles();
        break;
      case "listening": // the talk key went down
      case "hearing": // ... and a voice is coming in
      case "recognizing": // ... and came up: thinking starts now
        activity = ev.type;
        stepNow = "";
        renderTiles();
        break;
      case "step": {
        const running = (ev.steps || []).filter((s) => s.state === "run").pop();
        stepNow = running ? running.text + "…" : "";
        chatEvent(ev);
        renderTiles();
        break;
      }
      case "idle":
        activity = "idle";
        renderTiles();
        if (ev.reason === "too_short") toast("按键时间太短，没有录到话", "warn");
        else if (ev.reason === "no_voice") toast("没听到声音：看看麦克风是否被静音，或在 Windows 声音设置里换默认麦克风", "warn");
        else if (ev.reason === "nothing_heard") toast("没听清，请再说一次", "warn");
        break;
      case "devices": // the mentor followed Windows to another microphone or speaker
        S.engine.ready = { ...(S.engine.ready || {}), devices: ev, mic: !!ev.input, speaker: !!ev.output };
        renderReady();
        toast(`已跟随 Windows 换设备：麦克风 ${ev.input || "不可用"}，扬声器 ${ev.output || "不可用"}`, "ok");
        break;
      case "question":
        activity = "answering";
        chatEvent(ev);
        renderTiles();
        break;
      case "answer_partial":
      case "answer_done":
      case "answer_cancelled":
      case "say":
      case "error":
        chatEvent(ev);
        break;
      case "briefing_text":
        $("#briefing-text").textContent = ev.text || "";
        break;
      case "depth":
        if (S) S.depth = ev.level;
        renderDepth();
        if (ev.source && ev.source !== "panel") toast(`思考深度改成了${DEPTH_TEXT[ev.level] || ev.level}（${DEPTH_FROM[ev.source] || ev.source}）`, "ok");
        break;
      case "hud_suspended":
        hudHidden = !!ev.hidden;
        renderTiles();
        break;
      case "fatal":
        S.engine.fatal = ev.text || "";
        renderBanners();
        break;
      default:
        break;
    }
  }

  function handle(msg) {
    if (!S) return;
    switch (msg.type) {
      case "engine":
        S.engine.state = msg.state;
        S.engine.fatal = msg.fatal || "";
        S.engine.ready = msg.ready || {};
        S.engine.restart_needed = !!msg.restart_needed;
        if (msg.state !== "running") {
          liveStatus = null;
          activity = "idle";
          finishLive();
        }
        renderEngine();
        renderBanners();
        renderTiles();
        renderReady();
        break;
      case "engine_event":
        engineEvent(msg.event || {});
        break;
      case "mic_test": // microphone test: started, recognising
      case "mic_level": // ... and the live level
        micEvent(msg);
        break;
      case "log":
        addLog(msg);
        break;
      case "task": {
        const { type, name, ...info } = msg;
        S.tasks[name] = info;
        renderTask(name);
        break;
      }
      case "checks":
        S.checks = msg.checks || [];
        S.checks_at = msg.at;
        renderChecks();
        renderSetup();
        break;
      case "state_changed":
        scheduleRefresh();
        break;
      case "toast":
        toast(msg.text, msg.level);
        break;
      default:
        break;
    }
  }

  function connect() {
    const es = new EventSource("/api/events?token=" + encodeURIComponent(TOKEN));
    es.onopen = () => {
      setConn(true);
      // Start over from the server's state. Events sent before the stream
      // opened (between the first load and now, or while disconnected) are
      // in it; otherwise the page could, say, miss the mentor becoming ready.
      transcriptShown = false;
      logsShown = false;
      refresh();
    };
    es.onerror = () => setConn(false);
    es.onmessage = (m) => {
      let msg;
      try {
        msg = JSON.parse(m.data);
      } catch (err) {
        return;
      }
      try {
        handle(msg);
      } catch (err) {
        reportError("event " + msg.type + ": " + err.message);
      }
    };
  }

  // ---------------------------------------------------------------- screenshot self-test
  async function shot(name) {
    await act("_shot", { page: name }).catch((err) => reportError("shot " + name + ": " + err.message));
  }

  async function screenshots() {
    await sleep(2500);
    const pages = ["home", "models", "settings", "advisor", "matches", "mod", "components", "checks", "tools", "logs"];
    for (const name of pages) {
      go(name);
      await sleep(name === "matches" || name === "tools" || name === "advisor" ? 3000 : 900);
      await shot(name);
    }
    $("#main").style.scrollBehavior = "auto";
    go("models");
    ($("#providers").lastElementChild || $("#sec-providers")).scrollIntoView({ block: "start" }); // an added endpoint, if any
    await sleep(600);
    await shot("models-providers");
    go("settings");
    $("#main").scrollTop = $("#main").scrollHeight;
    await sleep(600);
    await shot("settings-bottom");
    $("#main").style.scrollBehavior = "";
    go("home");
    await act("_shots_done").catch(() => {});
  }

  // ---------------------------------------------------------------- start
  (async () => {
    if (!TOKEN) {
      document.body.replaceChildren(el("div", { class: "banner error", style: "margin:40px" }, "缺少访问令牌：请从 CivMentor.exe 或 CivMentor.bat 打开控制面板。"));
      return;
    }
    await refresh();
    connect();
    if (SHOTS) screenshots();
  })();
})();
