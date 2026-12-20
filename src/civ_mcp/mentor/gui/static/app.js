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
      if (okText) toast(okText, "ok");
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
  const ACTIVITY = {
    listening: ["正在听…", "live"], recognizing: ["识别中…", "gold"], answering: ["思考中…", "gold"],
    speaking: ["正在说…", "good"], idle: ["待命", ""],
  };
  const SOURCE = {
    mod: ["观察 Mod", "good"], mod_stale: ["观察 Mod（暂停）", "warn"], netlog: ["联机日志", "gold"], none: ["暂无", ""],
  };
  const WINDOW = { none: "未运行", windowed: "窗口", borderless: "无边框全屏", exclusive: "独占全屏", unknown: "—" };
  const ROLE_TEXT = { fast: "快速回答", strategist: "深度分析" };
  const SAY_TEXT = { briefing: "回合提醒", alert: "提醒", remark: "导师" };
  const STATUS_ICON = { ok: "✔", warn: "!", fail: "✘", info: "i" };
  const LEVEL_RANK = { debug: 0, info: 1, warning: 2, error: 3, critical: 4 };
  const LEVEL_TEXT = { debug: "调试", info: "信息", warning: "警告", error: "错误", critical: "严重" };
  const SOURCE_TEXT = { panel: "面板", engine: "导师", "engine-stderr": "导师输出", page: "页面" };
  const TASK_NAME = {
    checks: "自检", install_mod: "安装 Mod", export_mod: "生成安装包", download_model: "下载识别模型",
    install_qoder: "安装 Qoder", qoder_status: "检查 Qoder 登录", qoder_models: "读取 Qoder 模型", tts_test: "试听",
    mic_test: "麦克风测试", bench: "延迟测试", briefing_preview: "读取对局数据", sapi_voices: "读取系统语音",
  };
  const TASK_DONE = {
    checks: "检查完成", install_mod: "安装完成", export_mod: "安装包已生成", download_model: "下载完成",
    install_qoder: "安装完成", qoder_status: "已检查", qoder_models: "已读取", tts_test: "播放完成",
    mic_test: "测试完成", bench: "测试完成", briefing_preview: "已刷新", sapi_voices: "已读取",
  };

  // ---------------------------------------------------------------- state
  let S = null;
  let page = "home";
  let liveStatus = null;
  let activity = "idle";
  let hudHidden = false;
  let settingsDirty = false;
  let transcriptShown = false;
  let logsShown = false;
  let liveBubble = null;
  let problemCount = 0;
  const handled = {};
  const logs = [];
  const hideTimers = new Map();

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
    if (!transcriptShown) {
      renderTranscript();
      transcriptShown = true;
    }
    fillOptions();
    if (!settingsDirty) fillSettings();
    renderSecrets();
    renderMod();
    renderComponents();
    renderChecks();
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
  }
  for (const b of $$("#nav button")) b.addEventListener("click", () => go(b.dataset.page));
  for (const b of $$("[data-jump]")) b.addEventListener("click", () => $("#" + b.dataset.jump).scrollIntoView({ behavior: "smooth", block: "start" }));
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-open]");
    if (b) run("open_path", { which: b.dataset.open });
  });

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
      box.append(banner("error", "配置文件有错误，已按默认设置打开：" + S.config_error + "\n在“设置”页点保存会重写它（原文件备份为 mentor.toml.bak）。", "去设置", () => go("settings")));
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
    $("#activity-dot").className = "dot " + (activity === "listening" ? "listening" : tone === "gold" ? "starting" : running ? "running" : "");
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
      fix ? el("button", { class: "btn small" + (c.status === "fail" ? " primary" : ""), onclick: fix.run }, fix.label) : el("span"),
    );
  }

  const FIX = {
    set_openai_key: { label: "填写 key", run: () => { go("settings"); $("#openai-key").focus(); } },
    install_qoder: { label: "安装 Qoder", run: () => { go("components"); run("install_qoder"); } },
    qoder_login: { label: "登录 Qoder", run: () => run("qoder_login", {}, "已打开 Qoder 登录窗口，在浏览器里登录后点“检查登录”") },
    download_model: { label: "下载模型", run: () => { go("components"); run("download_model"); } },
    install_mod: { label: "一键安装", run: () => run("install_mod") },
    pick_audio: { label: "选择设备", run: () => { go("settings"); $("#sec-devices").scrollIntoView({ block: "start" }); } },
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
    setTile("activity", actText, activity === "idle" ? "按住说话键提问" : "", actTone);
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
    add("语音识别", (r.stt || []).join(" → ") || "不可用");
    add("语音合成", (r.tts || []).join(" → ") || "不可用");
    add("麦克风 / 扬声器", (r.mic ? "麦克风已打开" : "麦克风不可用") + "，" + (r.speaker ? "扬声器已打开" : "扬声器不可用"));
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
    liveBubble = null;
  }

  function chatEvent(ev) {
    switch (ev.type) {
      case "question":
        finishLive();
        bubble("you", "", ev.text, ev.source === "voice" ? "语音" : "打字");
        liveBubble = bubble("mentor pending", ROLE_TEXT[ev.role] || "导师", "");
        break;
      case "answer_partial":
        if (!liveBubble) liveBubble = bubble("mentor pending", "导师", "");
        setBubbleText(liveBubble, ev.text || "");
        break;
      case "answer_done":
        if (!liveBubble) liveBubble = bubble("mentor", ROLE_TEXT[ev.role] || "导师", "");
        setBubbleText(liveBubble, ev.text || "");
        finishLive([ev.backend, ev.seconds != null ? ev.seconds + " 秒" : ""].filter(Boolean).join(" · "));
        break;
      case "answer_cancelled":
        if (liveBubble && !liveBubble.querySelector(".text").textContent) setBubbleText(liveBubble, "（已打断）");
        finishLive("已打断");
        break;
      case "say":
        bubble("say", SAY_TEXT[ev.kind] || "导师", ev.text || "");
        break;
      case "error":
        if (liveBubble && !liveBubble.querySelector(".text").textContent) liveBubble.remove();
        liveBubble = null;
        bubble("error", "", ev.text || "出错了");
        break;
      default:
        break;
    }
  }

  function renderTranscript() {
    $("#chat").replaceChildren(el("div", { class: "chat-empty", id: "chat-empty" }, "启动导师后，在游戏里按住说话键提问，或者在下面打字。导师的回答和每回合提醒都会显示在这里。"));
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
  $("#btn-clear").addEventListener("click", async () => {
    if (await run("clear_history")) {
      transcriptShown = false;
      S.transcript = [];
      renderTranscript();
      transcriptShown = true;
    }
  });

  // Hold-to-talk button: the same as the in-game key.
  const talk = $("#btn-talk");
  let talking = false;
  function stopTalk() {
    if (!talking) return;
    talking = false;
    talk.classList.remove("active");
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
    talk.classList.add("active");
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

  function deviceLabel(name, virtual) {
    return virtual.includes(name) ? name + "  ⚠ 虚拟声卡" : name;
  }

  function fillOptions() {
    const o = S.options;
    const custom = ["__custom", "自定义（在右边编辑）"];
    setOptions($("#fast-preset"), [...o.fast_presets, custom]);
    setOptions($("#strategist-preset"), [...o.strategist_presets, custom]);
    setOptions($("#hotkey-preset"), [...o.hotkey_presets, custom]);
    setOptions(field("coach.teaching_level"), o.teaching_levels);
    const current = (name) => (settingsDirty ? field(name).value : S.settings[name]);
    setOptions(field("tts.edge_voice"), withCurrent(o.edge_voices, current("tts.edge_voice")));
    setOptions(field("tts.sapi_voice"), withCurrent([["", "自动（优先中文语音）"], ...(o.sapi_voices || []).map((v) => [v, v])], current("tts.sapi_voice")));
    const dev = o.devices || {};
    const virtual = dev.virtual || [];
    const def = (name) => (name ? `跟随系统默认（${deviceLabel(name, virtual)}）` : "跟随系统默认");
    setOptions(field("audio.input_device"), withCurrent([["", def(dev.default_input)], ...(dev.input || []).map((n) => [n, deviceLabel(n, virtual)])], current("audio.input_device")));
    setOptions(field("audio.output_device"), withCurrent([["", def(dev.default_output)], ...(dev.output || []).map((n) => [n, deviceLabel(n, virtual)])], current("audio.output_device")));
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
    updateDeviceHints();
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

  function updateDeviceHints() {
    const dev = (S.options && S.options.devices) || {};
    const virtual = dev.virtual || [];
    for (const [kind, hintId, what] of [["input", "#input-hint", "可能录不到你的声音"], ["output", "#output-hint", "玩游戏时可能听不到导师"]]) {
      const chosen = field("audio." + kind + "_device").value || dev["default_" + kind] || "";
      const hint = $(hintId);
      const isVirtual = chosen && virtual.some((n) => n === chosen || chosen.includes(n) || n.includes(chosen));
      hint.classList.toggle("hidden", !isVirtual);
      hint.textContent = isVirtual ? `“${chosen}”是远程桌面或虚拟声卡，${what}。请选你实际使用的设备。` : "";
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
      updateDeviceHints();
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
      await refresh();
    }
  });

  function renderSecrets() {
    const source = S.secrets.openai;
    const pill = $("#openai-key-state");
    pill.className = "pill " + (source ? "ok" : "warn");
    pill.textContent = source === "env" ? "来自环境变量 OPENAI_API_KEY" : source === "keyring" ? "已保存" : "未设置";
    $("#btn-key-delete").disabled = source !== "keyring";
  }
  $("#btn-key-save").addEventListener("click", async () => {
    const input = $("#openai-key");
    const value = input.value.trim();
    if (!value) {
      toast("先把 key 粘贴到输入框里", "warn");
      input.focus();
      return;
    }
    const result = await run("set_secret", { provider: "openai", value });
    if (!result) return;
    input.value = "";
    toast(result.restart_needed ? "OpenAI key 已保存。重启导师后生效。" : "OpenAI key 已保存", "ok");
  });
  $("#openai-key").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("#btn-key-save").click();
  });
  $("#btn-key-delete").addEventListener("click", async () => {
    if (!confirm("从凭据管理器删除 OpenAI key？")) return;
    await run("delete_secret", { provider: "openai" }, "OpenAI key 已删除");
  });
  $("#btn-refresh-devices").addEventListener("click", async () => {
    if (await run("refresh_devices", {}, "设备列表已刷新")) await refresh();
  });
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
    if (q.models && q.models.length) renderModels(q.models);
    const src = S.secrets.openai;
    setPill($("#openai-pill"), src ? "ok" : "warn", src ? "已配置 key" : "没有 key");
    setPill($("#agy-pill"), c.agy.cli ? "ok" : "", c.agy.cli ? "已安装" : "未安装（可选）");
    $("#agy-cli").textContent = c.agy.cli || "没有找到 agy";
  }

  function renderModels(models) {
    const box = $("#qoder-models");
    box.replaceChildren(
      el("div", { class: "muted small" }, "点一个模型复制它的写法（qodercn:模型名），可以粘贴到“设置 → 回答模型”里："),
      el("div", { class: "chips" }, models.map((m) => el("span", {
        class: "chip",
        title: "复制 qodercn:" + m,
        onclick: async () => {
          try {
            await navigator.clipboard.writeText("qodercn:" + m);
            toast("已复制 qodercn:" + m, "ok");
          } catch (err) {
            toast("复制失败：" + err.message, "error");
          }
        },
      }, m))),
    );
  }

  $("#btn-sv-download").addEventListener("click", () => run("download_model", { proxy: $("#sv-proxy").value.trim(), force: !!S.components.sensevoice.ready }));
  $("#btn-sv-mirror").addEventListener("click", () => run("download_model", { mirror: "https://hf-mirror.com", proxy: $("#sv-proxy").value.trim(), force: !!S.components.sensevoice.ready }));
  $("#btn-qoder-install").addEventListener("click", () => run("install_qoder"));
  $("#btn-qoder-login").addEventListener("click", () => run("qoder_login", {}, "已打开 Qoder 登录窗口：在浏览器里登录，完成后点“检查登录”"));
  $("#btn-qoder-status").addEventListener("click", () => run("qoder_status"));
  $("#btn-qoder-models").addEventListener("click", () => run("qoder_models"));
  $("#btn-goto-key").addEventListener("click", () => {
    go("settings");
    $("#openai-key").focus();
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

  // ---------------------------------------------------------------- tools
  $("#btn-tts").addEventListener("click", () => run("tts_test", { text: $("#tts-text").value }));
  $("#btn-mic").addEventListener("click", () => {
    if (S.engine.state === "running") toast("导师正在运行，也在用麦克风；测试一般没问题，若出错先停止导师", "warn");
    run("mic_test", { seconds: 3 });
  });
  $("#btn-bench").addEventListener("click", () => run("bench"));
  $("#btn-briefing-preview").addEventListener("click", () => run("briefing_preview"));
  $("#btn-shortcut").addEventListener("click", async () => {
    const result = await run("create_shortcut");
    if (result) toast("已在桌面创建快捷方式：" + result.path, "ok");
  });

  function renderMic(r) {
    const box = $("#mic-result");
    box.replaceChildren();
    if (!r) return;
    const pct = Math.max(0, Math.min(100, ((r.level_db + 60) / 60) * 100));
    const fill = el("div");
    fill.style.width = pct + "%";
    const verdict = r.level_db < -50 ? "几乎没有声音：检查麦克风有没有选对、是否被静音" : r.level_db < -38 ? "声音偏小：靠近一点或调高麦克风音量" : "音量正常";
    box.append(
      el("div", {}, "平均音量 ", el("b", {}, r.level_db + " dB"), "，", verdict),
      el("div", { class: "level-meter" }, fill),
      el("div", {}, r.text == null ? "（没有本地识别模型，没做识别）" : r.text ? ["识别结果：", el("b", {}, r.text)] : "没识别出文字"),
    );
  }

  function renderBench(r) {
    const box = $("#bench-result");
    box.replaceChildren();
    if (!r) return;
    if (r.tts) box.append(el("div", {}, `语音合成（${r.tts.engine}）：${r.tts.ms.join(" / ")} 毫秒`));
    if (r.fast) box.append(el("div", {}, `快速模型（${r.fast.backend || "?"}）：首字 ${r.fast.first_token_ms ?? "—"} 毫秒，全部 ${r.fast.total_ms} 毫秒`));
    if (!r.tts && !r.fast) box.append(el("div", { class: "muted" }, "没有可测的项目"));
    for (const n of r.notes || []) box.append(el("div", { class: "muted small" }, n));
  }

  // ---------------------------------------------------------------- tasks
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
    } else if (t && t.state === "failed" && !initial && handled[name] !== t.finished) {
      handled[name] = t.finished;
      toast((TASK_NAME[name] || name) + "失败：" + (t.message || ""), "error");
    }
  }

  function onTaskDone(name, r, quiet) {
    switch (name) {
      case "tts_test":
        $("#tts-result").textContent = r ? `${r.engine}：合成 ${r.synth_s} 秒，音频 ${r.audio_s} 秒` : "";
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
        if (r && r.length) renderModels(r);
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
      case "listening":
        activity = "listening";
        renderTiles();
        break;
      case "recognizing":
        activity = "recognizing";
        renderTiles();
        break;
      case "idle":
        activity = "idle";
        renderTiles();
        if (ev.reason === "too_short") toast("按键时间太短，没有录到话", "warn");
        else if (ev.reason === "nothing_heard") toast("没听清，请再说一次", "warn");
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

  let everOpen = false;
  function connect() {
    const es = new EventSource("/api/events?token=" + encodeURIComponent(TOKEN));
    es.onopen = () => {
      setConn(true);
      if (everOpen) {
        // We may have missed events while disconnected: start over from the server's state.
        transcriptShown = false;
        logsShown = false;
        refresh();
      }
      everOpen = true;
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
  async function screenshots() {
    await sleep(2500);
    const pages = ["home", "settings", "mod", "components", "checks", "tools", "logs"];
    for (const name of pages) {
      go(name);
      await sleep(800);
      await act("_shot", { page: name }).catch((err) => reportError("shot " + name + ": " + err.message));
    }
    go("settings");
    $("#main").style.scrollBehavior = "auto";
    $("#main").scrollTop = $("#main").scrollHeight;
    await sleep(600);
    await act("_shot", { page: "settings-bottom" }).catch(() => {});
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
