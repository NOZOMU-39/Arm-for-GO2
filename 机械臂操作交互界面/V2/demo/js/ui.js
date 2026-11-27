/* ui.js v2 — 拖拽+折叠布局 / 左栏 / 选中设备 / 可切换曲线 / 日志 */
(function (APP) {
  "use strict";
  var U = APP.util, bus = APP.bus, log = APP.log, mock = APP.mock, store = APP.store;
  var UI = APP.ui = { sel: null, tab: "状态", chart: null };
  /* 2026-11-25：会话列表原来每 5 秒无条件整栏重建，滚动条被弹回顶部；用户因此在读最下面
     那几行时手一抖误删了中间一个会话。修法两层：
     ① core.js 的 refreshSessions：内容签名不变就不 emit，不再无条件重画；
     ② 这里不再只记“像素位置”，而是记「顶部可见的那条会话名 + 它相对容器顶的偏移」，
        重建后按名字找回来——列表变长变短、行高变化都不会把位置弄丢。 */
  var REC_LIST_SCROLL = { top: 0, name: "", delta: 0 };
  var REC_TRASH_OPEN = false;

  /* 记录会话列表的滚动锚点：取第一条“底边还在容器可视区里”的会话行。 */
  function captureRecAnchor(wrap) {
    if (!wrap) return;
    REC_LIST_SCROLL.top = wrap.scrollTop;
    var cr = wrap.getBoundingClientRect();
    var rows = wrap.querySelectorAll(".rec-session[data-name]");
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i].getBoundingClientRect();
      if (r.bottom > cr.top + 1) {
        REC_LIST_SCROLL.name = rows[i].getAttribute("data-name") || "";
        REC_LIST_SCROLL.delta = r.top - cr.top;
        return;
      }
    }
  }

  /* 重建后按锚点会话名恢复；锚点行被删了就退回到原像素值（宁可小幅偏移也不跳顶）。 */
  function restoreRecAnchor(wrap) {
    if (!wrap) return;
    if (REC_LIST_SCROLL.name) {
      var rows = wrap.querySelectorAll(".rec-session[data-name]");
      for (var i = 0; i < rows.length; i++) {
        if (rows[i].getAttribute("data-name") !== REC_LIST_SCROLL.name) continue;
        var cr = wrap.getBoundingClientRect(), r = rows[i].getBoundingClientRect();
        wrap.scrollTop += (r.top - cr.top) - REC_LIST_SCROLL.delta;
        REC_LIST_SCROLL.top = wrap.scrollTop;
        return;
      }
    }
    if (REC_LIST_SCROLL.top > 0) {
      wrap.scrollTop = Math.min(REC_LIST_SCROLL.top, wrap.scrollHeight - wrap.clientHeight);
      REC_LIST_SCROLL.top = wrap.scrollTop;
    }
  }

  /* 只读栈判据走 core.js 的同一口径（mode=6 + lock_reason=3）：写路径未开启是当前配置，
     不是故障。顶栏这类“整组动作”在入口先拦，不留给 core 逐台重复拦。 */
  function readOnlyStackUI() {
    return !!(APP.real && APP.real.readOnlyStack && APP.real.readOnlyStack());
  }

  function initSplitters() {
    U.$$(".splitter").forEach(function (sp) {
      var key = sp.getAttribute("data-split"), vert = sp.classList.contains("v");
      sp.addEventListener("pointerdown", function (ev) {
        ev.preventDefault();
        var start = vert ? ev.clientX : ev.clientY, root = document.documentElement, cur;
        if (key === "stageH") cur = U.$("#stage").getBoundingClientRect().height;
        else if (key === "logH") cur = U.$("#logbar").getBoundingClientRect().height;
        else if (key === "sideW") cur = U.$("#sidebar").getBoundingClientRect().width;
        else cur = U.$("#context").getBoundingClientRect().width;
        try { sp.setPointerCapture(ev.pointerId); } catch (e0) {}
        function move(e) {
          var d = (vert ? e.clientX : e.clientY) - start, v;
          if (key === "sideW") v = U.clamp(cur + d, 180, 560);
          else if (key === "ctxW") v = U.clamp(cur - d, 220, 640);
          else if (key === "stageH") {
            /* 保证曲线区至少留 190px，避免把曲线挤没 */
            var centerH = (U.$("#center").getBoundingClientRect().height || window.innerHeight);
            v = U.clamp(cur + d, 90, Math.max(140, centerH - 190));
          }
          else {
            var wsH = (U.$("#workspace").getBoundingClientRect().height || window.innerHeight);
            v = U.clamp(cur - d, 60, Math.max(120, wsH - 300));
          }
          root.style.setProperty("--" + key, v + "px");
          applyLayout();
        }
        function up() { sp.removeEventListener("pointermove", move); sp.removeEventListener("pointerup", up); }
        sp.addEventListener("pointermove", move);
        sp.addEventListener("pointerup", up);
      });
      sp.addEventListener("dblclick", resetLayout);
    });
  }
  function defaultWidths() {
    var w = window.innerWidth || 1440;
    if (w <= 1000) return { side: 300, ctx: 240 };
    if (w <= 1250) return { side: 300, ctx: 260 };
    return { side: 360, ctx: 300 };
  }
  function applyLayout() {
    var b = document.body.classList, root = document.documentElement;
    function v(n, d) { return (root.style.getPropertyValue(n) || "").trim() || d; }
    var dw = defaultWidths();
    var sideW = b.contains("col-side") ? "30px" : v("--sideW", dw.side + "px");
    var ctxW = b.contains("col-ctx") ? "30px" : v("--ctxW", dw.ctx + "px");
    U.$("#layout").style.gridTemplateColumns = sideW + " 5px 1fr 5px " + ctxW;
    var stageCollapsed = b.contains("col-stage"), chartCollapsed = b.contains("col-chart");
    var stageH = stageCollapsed ? "30px" : (chartCollapsed ? "1fr" : v("--stageH", "62%"));
    var chartH = chartCollapsed ? "30px" : "1fr";
    U.$("#center").style.gridTemplateRows = stageH + " 5px " + chartH;
    var logH = b.contains("col-log") ? "30px" : v("--logH", "150px");
    U.$("#workspace").style.gridTemplateRows = "1fr 5px " + logH;
    setTimeout(function () { if (UI.chart) UI.chart.resize(); }, 40);
  }
  /* 左右折叠的栏用左右箭头；上下折叠的栏仍用下/右箭头 */
  function collapseGlyph(w, on) {
    if (w === "side") return on ? "▶" : "◀";
    if (w === "ctx") return on ? "◀" : "▶";
    return on ? "▶" : "▼";
  }
  function updateCollapseGlyphs() {
    U.$$("[data-collapse]").forEach(function (btn) {
      var w = btn.getAttribute("data-collapse");
      btn.textContent = collapseGlyph(w, document.body.classList.contains("col-" + w));
    });
  }
  function setCollapsed(w, on) {
    document.body.classList.toggle("col-" + w, on);
    var btn = document.querySelector('[data-collapse="' + w + '"]');
    if (btn) btn.textContent = collapseGlyph(w, on);
    applyLayout();
  }
  function wireCollapse() {
    U.$$("[data-collapse]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var w = btn.getAttribute("data-collapse");
        setCollapsed(w, !document.body.classList.contains("col-" + w));
      });
    });
  }

  function resetLayout() {
    var root = document.documentElement;
    var dw = defaultWidths();
    root.style.setProperty("--sideW", dw.side + "px");
    root.style.setProperty("--ctxW", dw.ctx + "px");
    root.style.setProperty("--stageH", "62%");
    root.style.setProperty("--logH", "150px");
    ["side", "ctx", "stage", "chart", "log"].forEach(function (w) { document.body.classList.remove("col-" + w); });
    updateCollapseGlyphs();
    applyLayout();
    log.info("已恢复默认视图布局");
  }

  function section(title, status, nodes, open) {
    var d = U.el("details", "sec");
    var st = UI.open ? UI.open[title] : undefined;
    d.open = (st === undefined) ? !!open : !!st;
    var s = U.el("summary");
    s.appendChild(U.el("span", null, title));
    s.appendChild(U.el("span", "st", status || ""));
    d.appendChild(s);
    var b = U.el("div", "sec-body");
    nodes.forEach(function (n) { if (n) b.appendChild(n); });
    d.appendChild(b);
    d.addEventListener("toggle", function () { UI.open = UI.open || {}; UI.open[title] = d.open; });
    return d;
  }
  function row(label, input) {
    var r = U.el("div", "row");
    r.appendChild(U.el("label", null, label));
    r.appendChild(input);
    return r;
  }
  function hint(t, cls) { return U.el("div", "hint" + (cls ? " " + cls : ""), t); }
  function chip(label, checked, onChange) {
    var lab = U.el("label", "chk" + (checked ? " on" : ""));
    var cb = U.el("input"); cb.type = "checkbox"; cb.checked = !!checked;
    cb.onchange = function () { lab.classList.toggle("on", cb.checked); onChange(cb.checked); };
    lab.appendChild(cb); lab.appendChild(document.createTextNode(label));
    return lab;
  }

  function updateTopRates() {
    var b = document.getElementById("frameBadge");
    if (!b) return;
    var isMock = (store.cfg.mode || "mock") === "mock";
    if (isMock) {
      var n = mock.framesPerSec || 0;
      b.style.display = "";
      b.textContent = "虚拟 " + n + " 帧/秒";
      b.title = "虚拟总线轮询预算：" + mock.motors.length + " 台 × 每轮 3 帧 × " + (mock.cfg && mock.cfg.rates ? Math.round(1000 / mock.cfg.rates.motorPollMs) : 0) + " 轮/秒；仅仿真，不占真实总线";
    } else {
      /* 真机模式不在顶栏放频率/年龄：这些数值看左侧「速率与预算」即可，避免像 UI FPS */
      b.style.display = "none";
      b.textContent = "";
      b.title = "";
    }
  }
  function refreshDataAge() {
    var el = document.getElementById("rateDataAge");
    if (!el) return;
    var isMock = (store.cfg.mode || "mock") === "mock";
    if (isMock || !APP.real || !APP.real.link || !APP.real.lastTelemetryMs) {
      el.value = "—"; el.style.color = "";
      return;
    }
    var age = Math.max(0, Date.now() - APP.real.lastTelemetryMs) / 1000;
    el.value = age < 10 ? age.toFixed(1) + " s" : Math.round(age) + " s";
    el.style.color = age < 1 ? "#3fbf7f" : (age < 2 ? "#d9a441" : "#e05a5a");
  }
  /* 顶部徽标的判定只写一处：updateTopMode（链路事件触发）与 refreshLinkBadge（按数据年龄定时刷新）
     都调用它，避免"事件路径"和"时间路径"两套文案对不上。
     2026-11-26 断网/靶场实测：浏览器↔bridge（127.0.0.1）是本地连接，网络差或 Jetson 失联时它**不会断**，
     所以只看 APP.real.link 会一直显示"真机已连接"。真正能反映"数据还来不来"的是 lastTelemetryMs，
     这里按它分两档：<=2 s 视为正常；>2 s 明确写出"无数据 N s"（靶场 STA 半死的正是这一档）。 */
  var LINK_STALE_MS = 2000;
  function linkBadgeState() {
    var isMock = (store.cfg.mode || "mock") === "mock";
    if (isMock) return { text: "虚拟总线运行", cls: "badge ok", title: "" };
    var real = APP.real;
    if (!real) return { text: "真机未接通", cls: "badge warn", title: "" };
    if (!real.link) {
      if (!real.active) return { text: "真机未接通", cls: "badge warn", title: "" };
      var netHint = real.net && real.net.hint;
      return { text: netHint ? "真机连接中 · 网络不通" : "真机连接中", cls: "badge warn",
               title: netHint || "桥正在重连 Jetson；若长时间不变，先确认电脑连的是哪个 WiFi" };
    }
    var ageMs = real.lastTelemetryMs ? (Date.now() - real.lastTelemetryMs) : null;
    if (ageMs != null && ageMs > LINK_STALE_MS) {
      var secs = Math.round(ageMs / 1000);
      return { text: "真机已连接 · 无数据 " + secs + " s", cls: "badge warn",
               title: "浏览器到 bridge 正常，但已 " + secs + " s 没收到遥测：Jetson 可能失联、网络卡顿，或电机/IMU 停推" };
    }
    return { text: "真机已连接", cls: "badge ok", title: "" };
  }
  function applyLinkBadge(badge) {
    if (!badge) return;
    var st = linkBadgeState();
    if (badge.textContent !== st.text) badge.textContent = st.text;
    if (badge.className !== st.cls) badge.className = st.cls;
    if (badge.title !== st.title) badge.title = st.title;
  }
  /* 给 500 ms 的数据年龄定时器调用：没有链路事件时，靠它把"无数据 N s"刷出来。 */
  function refreshLinkBadge() { applyLinkBadge(document.getElementById("busBadge")); }
  function updateTopMode() {
    var sw = document.getElementById("mockSwitch");
    var isMock = (store.cfg.mode || "mock") === "mock";
    if (sw) sw.checked = isMock;
    applyLinkBadge(document.getElementById("busBadge"));
    updateTopRates();
  }

  UI.renderSidebar = function () {
    var cfg = store.cfg, host = U.$("#sidebarBody");
    /* 重建 DOM 时保住用户当前的滚动位置：切换电机/重绘面板不应让侧栏自己漂 */
    var keepScrollTop = host.scrollTop;
    host.innerHTML = "";

    if (cfg.transport.type !== "usb" && cfg.transport.type !== "jetson") cfg.transport.type = "jetson";
    var sel = U.el("select");
    [["jetson", "Jetson TCP 网关"], ["usb", "USB 直连（纯电机调试）"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (cfg.transport.type === o[0]) op.selected = true;
      sel.appendChild(op);
    });
    var modeHint = hint("");
    function updateModeHint() {
      modeHint.textContent = cfg.transport.type === "usb"
        ? "USB 直连只用于纯电机调试，不支持 IMU、遥测与三维；完整操作请走 Jetson TCP 网关。"
        : "界面只经一条 TCP 与 Jetson 控制/显示；电机 CAN 与 IMU 串口在 Jetson 上全速运行。";
    }
    sel.onchange = function () {
      cfg.transport.type = sel.value;
      store.save();
      updateModeHint();
      log.info("连接方式：" + sel.options[sel.selectedIndex].text);
    };
    var hostIn = U.el("input"); hostIn.placeholder = "IP（留空自动发现）"; hostIn.value = cfg.transport.host || "";
    hostIn.onchange = function () { cfg.transport.host = hostIn.value.trim(); store.save(); };
    var cbtn = U.el("button", "primary", "连接");
    cbtn.onclick = function () {
      UI.connected = true;
      bus.emit("conn-changed", { connected: true, host: cfg.transport.host || "" });
      if ((cfg.mode || "mock") === "real") {
        if (!APP.real.start()) { UI.connected = false; return; }
        /* 连接前的曲线（若有）不是真机数据，连着看会误读，先清空。 */
        if (UI.chart && UI.chart.clear) UI.chart.clear();
        log.info("真机模式：曲线与状态来自 Jetson 推送；运动指令是否可用取决于 real_bridge 是否 --allow-commands");
      } else {
        log.ok("虚拟模式：已连接模拟总线（" + mock.motors.length + " 台电机）");
      }
      log.info("已连接；输入映射会随改动自动同步到 Jetson（端口 " + ((cfg.inputs.sync && cfg.inputs.sync.port) || 8899) + "）");
    };
    var dbtn = U.el("button", "ghost", "断开");
    dbtn.onclick = function () {
      UI.connected = false;
      bus.emit("conn-changed", { connected: false });
      if (APP.real && APP.real.active) { APP.real.stop(); log.warn("已断开真机遥测（未发送任何命令）"); }
      else log.warn("已断开（虚拟模式无副作用）");
      if (UI.chart && UI.chart.clear) UI.chart.clear();
    };
    var b1 = U.el("div", "btnrow"); b1.appendChild(cbtn); b1.appendChild(dbtn);
    updateModeHint();
    host.appendChild(section("连接", cfg.mode === "mock" ? "虚拟" : "真机", [
      row("方式", sel), row("地址", hostIn), b1,
      modeHint
    ], true));

    function ro(text) { var x = U.el("input"); x.value = text; x.disabled = true; return x; }
    var isReal = (cfg.mode || "mock") === "real";
    var poll = null;
    if (!isReal) {
      poll = U.el("input"); poll.type = "number"; poll.min = "5"; poll.step = "50"; poll.value = cfg.rates.motorPollMs;
      poll.onchange = function () {
        cfg.rates.motorPollMs = U.clamp(parseInt(poll.value, 10) || 500, 5, 60000);
        store.save(); mock.start(cfg); UI.renderSidebar();
      };
    }
    var devHz = ro(isReal ? "1000 Hz/路" : "1000 Hz/路（模拟）");
    var dispMs = U.el("input"); dispMs.type = "number"; dispMs.min = "50"; dispMs.step = "50"; dispMs.value = cfg.rates.imuDisplayMs;
    dispMs.title = "IMU 显示间隔（ms），最短 50 ms = 20 Hz；设备本身仍按 1000 Hz 采集";
    dispMs.onchange = function () {
      cfg.rates.imuDisplayMs = U.clamp(parseInt(dispMs.value, 10) || 50, 50, 60000);
      dispMs.value = cfg.rates.imuDisplayMs; store.save();
    };
    var uiMs = U.el("input"); uiMs.type = "number"; uiMs.min = "50"; uiMs.step = "50"; uiMs.value = cfg.rates.uiPushMs;
    uiMs.title = "界面刷新间隔（ms），最短 50 ms = 20 Hz；只影响画图，不影响样本率";
    uiMs.onchange = function () {
      cfg.rates.uiPushMs = U.clamp(parseInt(uiMs.value, 10) || 50, 50, 60000);
      uiMs.value = cfg.rates.uiPushMs; store.save(); mock.start(cfg);
      updateTopRates();
    };
    var ageIn = U.el("input"); ageIn.id = "rateDataAge"; ageIn.value = "—"; ageIn.readOnly = true;
    var fps = mock.framesPerSec, budget = Number(cfg.rates.busBudgetFps) || 200;
    var cls = fps > budget ? "err" : (fps > budget * 0.8 ? "warn" : "");
    var rows = isReal ? [
      row("Jetson 轮询", ro("20 ms/轮")),
      row("CAN 负载", ro("约550帧/s")),
      row("IMU 采集", devHz),
      row("IMU 传输", ro("50 Hz/路")),
      row("显示间隔", dispMs),
      row("界面刷新", uiMs),
      row("数据年龄", ageIn)
    ] : [
      row("电机轮询", poll),
      row("虚拟总线", ro((fps || 0) + " 帧/秒")),
      row("IMU 模拟", devHz),
      row("显示间隔", dispMs),
      row("界面刷新", uiMs)
    ];
    var hints = isReal ? [
      hint("真机链路只读：Jetson 轮询/总线/IMU 采集由板上 controller 与 gateway 决定，界面不参与实机轮询。"),
      hint("「IMU 传输」是 Jetson 网关按 50 Hz/路抽帧后发给界面的速率；设备仍在 1000 Hz/路采集。"),
      hint("显示间隔与界面刷新间隔最短 50 ms（20 Hz），避免界面拖慢实机链路。")
    ] : [
      hint("每台电机每轮 3 帧；当前 " + mock.motors.length + " 台 = " + (mock.motors.length * 3) + " 帧/轮。"),
      hint("虚拟总线 " + fps + " 帧/秒；仅仿真，不占真实总线。"),
      hint("轮询只影响状态回读速度；控制指令始终即时下发。")
    ];
    host.appendChild(section("速率与预算", isReal ? "真机" : "虚拟", rows.concat(hints), true));

    var list = U.el("div", "mlist");
    mock.motors.forEach(function (m) {
      var it = U.el("div", "mitem" + (m.online ? " online" : "") + (UI.sel === m.id ? " active" : ""));
      it.appendChild(U.el("span", "dot"));
      it.appendChild(U.el("span", "nm", "#" + m.id + " " + m.name));
      it.appendChild(U.el("span", "meta", m.proto));
      it.onclick = function () { UI.selKind = null; UI.selNode = null; UI.sel = m.id; UI.tab = "状态"; UI.renderSidebar(); UI.renderContext(); };
      list.appendChild(it);
    });
    var bb = U.el("div", "btnrow");
    var bscan = U.el("button", "ghost", "扫描"); bscan.onclick = function () { mock.scan(); };
    var badd = U.el("button", "ghost", "＋ 电机"); badd.onclick = function () {
      var id = 1; while (mock.find(id)) id++;
      var nm = new APP.Motor({ id: id, name: "新电机" + id, proto: "V44", note: "", gear: 1, dir: 1,
        E0: null, E4: 0, limMinDeg: -90, limMaxDeg: 90, defaultPosDeg: 0 });
      mock.motors.push(nm);
      UI.sel = id; UI.tab = "设置";
      store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); }); store.save(); mock.start(store.cfg);
      mock.pushMotorConfig(nm);
      UI.renderSidebar(); UI.renderContext(); log.ok("已新增电机 #" + id + "，请在右侧『设置』改参数");
    };
    var bdel = U.el("button", "ghost", "删除选中"); bdel.onclick = function () {
      if (UI.sel == null) { log.warn("先选中一台电机"); return; }
      var i = mock.motors.findIndex(function (x) { return x.id === UI.sel; });
      if (i < 0) return;
      var delId = mock.motors[i].id, nm = mock.motors[i].name;
      mock.motors.splice(i, 1); UI.sel = null;
      store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); }); store.save(); mock.start(store.cfg);
      mock.removeMotorConfig(delId);
      UI.renderSidebar(); UI.renderContext(); log.warn("已删除电机 " + nm);
    };
    bb.appendChild(bscan); bb.appendChild(badd); bb.appendChild(bdel);
    host.appendChild(section("电机", mock.motors.length + " 台", [list, bb,
      hint("点一台进右侧『选中设备』：状态 / 控制 / 设置（型号、ID、减速比、方向、备注）/ 安全 / 标定 / 原始。")
    ], true));

    var il = U.el("div", "mlist");
    (mock.imus || []).forEach(function (im) {
      var it = U.el("div", "mitem" + (im.enabled === false ? "" : " online") + (UI.sel === "imu:" + im.id ? " active" : ""));
      it.appendChild(U.el("span", "dot"));
      it.appendChild(U.el("span", "nm", "#" + im.id + " " + im.name));
      var shortModel = String(im.model || "").split(/[-\s]/)[0] || "—";
      var metaEl = U.el("span", "meta", shortModel);
      metaEl.title = "型号 " + (im.model || "—") + " · 板上速率 " + (im.rateHz || 0) + " Hz";
      it.appendChild(metaEl);
      it.onclick = function () { UI.selKind = null; UI.selNode = null; UI.sel = "imu:" + im.id; UI.tab = "状态"; UI.renderSidebar(); UI.renderContext(); };
      il.appendChild(it);
    });
    var bb2 = U.el("div", "btnrow");
    var iscan = U.el("button", "ghost", "扫描");
    iscan.onclick = function () { mock.scanImu(); UI.renderSidebar(); };
    var iadd = U.el("button", "ghost", "＋ IMU");
    iadd.onclick = function () { var dev = mock.addImu(); UI.sel = "imu:" + dev.id; UI.tab = "设置"; UI.renderSidebar(); UI.renderContext(); };
    var idel = U.el("button", "ghost", "删除选中");
    idel.onclick = function () {
      if (typeof UI.sel !== "string" || UI.sel.indexOf("imu:") !== 0) { log.warn("先在 IMU 列表里选中一台"); return; }
      var id = UI.sel.slice(4);
      var nm = (mock.imus.filter(function (x) { return x.id === id; })[0] || {}).name || id;
      mock.removeImu(id); UI.sel = null;
      UI.renderSidebar(); UI.renderContext(); log.warn("已删除 IMU " + nm);
    };
    bb2.appendChild(iscan); bb2.appendChild(iadd); bb2.appendChild(idel);
    host.appendChild(section("IMU", (mock.imus || []).length + " 台", [il, bb2,
      hint("点一台进右侧：状态 / 设置（ID、名称、型号、端口、波特率、速率、坐标系、备注）。名称本身就是用途标签。"),
      hint("IMU 的 ID 只是配置里的逻辑编号，不是 USB 口地址：端口留 auto 时按 UUID 认设备，换口/换插拔顺序都不用改。")
    ], true));

    var rc = store.cfg.record || (store.cfg.record = {});
    if (!rc.items) rc.items = [];
    function paramOpts(kind) {
      return kind === "imu"
        ? [["att", "姿态"], ["gyr", "角速度"], ["acc", "加计"]]
        : [["pos", "位置"], ["vel", "速度"], ["cur", "电流"], ["tmp", "温度"]];
    }
    function devOpts() {
      var out = [];
      mock.motors.forEach(function (m) { out.push({ kind: "motor", id: m.id, label: "#" + m.id + " " + m.name }); });
      mock.imus.forEach(function (im) { out.push({ kind: "imu", id: im.id, label: "#" + im.id + " " + im.name }); });
      return out;
    }
    var rowsWrap = U.el("div", "rec-rows");
    (rc.items || []).forEach(function (item, idx) {
      var r = U.el("div", "rec-row");
      var dsel = U.el("select");
      devOpts().forEach(function (o) {
        var op = U.el("option", null, o.label); op.value = o.kind + ":" + o.id;
        if (o.kind === item.kind && String(o.id) === String(item.id)) op.selected = true;
        dsel.appendChild(op);
      });
      var psel = U.el("select");
      paramOpts(item.kind).forEach(function (o) {
        var op = U.el("option", null, o[1]); op.value = o[0];
        if (o[0] === item.param) op.selected = true;
        psel.appendChild(op);
      });
      dsel.onchange = function () {
        var parts = dsel.value.split(":");
        item.kind = parts[0];
        item.id = parts[0] === "motor" ? parseInt(parts[1], 10) : parts[1];
        item.param = paramOpts(item.kind)[0][0];
        store.save(); UI.renderSidebar();
      };
      psel.onchange = function () { item.param = psel.value; store.save(); UI.renderSidebar(); };
      var del = U.el("button", "ghost", "×"); del.title = "删除这一行";
      del.onclick = function () { rc.items.splice(idx, 1); store.save(); UI.renderSidebar(); };
      r.appendChild(dsel); r.appendChild(psel); r.appendChild(del);
      rowsWrap.appendChild(r);
    });
    var addRow = U.el("button", "ghost", "＋ 添加录制通道");
    addRow.onclick = function () {
      var first = mock.motors[0];
      rc.items = rc.items || [];
      rc.items.push({ kind: "motor", id: first ? first.id : 1, param: "pos" });
      store.save(); UI.renderSidebar();
    };

    var chans = mock.recordChannels ? mock.recordChannels() : [];
    var isRealRec = !!(mock.rec.real && APP.real.active);
    var sumBox = U.el("div", "rec-summary");
    sumBox.id = "rec_summary";
    if (isRealRec) {
      sumBox.textContent = "真机录制：勾选的设备真的写盘（没勾的电机/IMU 那一路不写；原始帧全字段保留）";
      sumBox.className = "rec-summary ok";
    } else if (!(rc.items || []).length) {
      sumBox.textContent = "还没有任何录制通道 → 开始录制前先加一行";
      sumBox.className = "rec-summary warn";
    } else {
      var show = chans.slice(0, 5).join("、") + (chans.length > 5 ? " 等" : "");
      sumBox.textContent = "将录制 " + chans.length + " 个通道：" + show;
      sumBox.className = "rec-summary ok";
    }

    var rbtn = U.el("button", mock.rec.active ? "danger" : "primary", mock.rec.active ? "■ 停止录制" : "● 开始录制");
    rbtn.onclick = function () {
      if (mock.rec.active) mock.stopRecord(); else mock.startRecord();
      UI.renderSidebar(); UI.renderContext();
    };
    var rbr = U.el("div", "btnrow"); rbr.appendChild(rbtn);

    /* 下载位置：每次都弹选择框，默认停在上次那个目录（像 SW 另存为）。这里只显示上次用过哪。 */
    var dirText = U.el("span", "meta");
    dirText.id = "rec_download_dir";
    dirText.textContent = "上次保存到：" + (APP.real && APP.real.downloadDir ? APP.real.downloadDir : "（还没选过）")
      + " · 每次都弹框，默认停在这里";
    var dirRow = U.el("div", "hint");
    dirRow.appendChild(dirText);

    var rst = U.el("div", "hint"); rst.id = "rec_state";
    rst.textContent = mock.rec.active
      ? ("录制中：" + mock.rec.tag + (isRealRec ? " · 两路 IMU 原始数据" : " · " + ((mock.rec.channels || []).length) + " 通道"))
      : ("未录制 · " + (isRealRec ? "真机" : "") + "会话 " + mock.rec.sessions.length + " 个");

    var sesWrap = U.el("div", "mlist");
    sesWrap.onscroll = function () { captureRecAnchor(sesWrap); };
    /* 2026-11-25 用户定：显示全部会话（容器本身可滚动），不再只显示最近 8 个。 */
    (mock.rec.sessions || []).forEach(function (x) {
      var row = U.el("div", isRealRec ? "rec-session" : "mitem online");
      row.setAttribute("data-name", x.name || "");
      if (isRealRec) {
        var line1 = U.el("div", "rec-session-line");
        var nameEl = U.el("span", "nm", x.name);
        nameEl.title = x.name;
        line1.appendChild(nameEl);
        var kb = U.el("button", x.keep ? "warn" : "primary", x.keep ? "取消" : "保留");
        kb.title = x.keep ? "取消保留：配额清理时可以删" : "保留：配额清理不会删这个会话";
        kb.onclick = function (ev) { ev.stopPropagation(); mock.setKeep(x.name, !x.keep); };
        line1.appendChild(kb);
        var dl = U.el("button", "primary", "下载");
        dl.title = "下载到上面「保存到」那个目录（电机帧+IMU 帧+通道清单），逐文件核对 sha256";
        dl.onclick = function (ev) { ev.stopPropagation(); mock.downloadSession(x.name); };
        line1.appendChild(dl);
        var db = U.el("button", "ghost", "删除");
        db.title = "移入回收站：从 ~/arm_sessions 移到 _trash，保留 7 天可恢复（还没收尾的会被拒绝）";
        db.onclick = function (ev) { ev.stopPropagation(); mock.removeSession(x.name); };
        line1.appendChild(db);
        var metaEl = U.el("div", "rec-session-meta", U.fmt(x.sizeMB, 1) + " MB · " + (x.state === "recording" ? "录制中" : (x.state || "已关闭")) + (x.keep ? " · 锁定" : "") + (x.channels && x.channels.length ? " · " + x.channels.slice(0, 3).join(" / ") : ""));
        row.appendChild(line1); row.appendChild(metaEl);
      } else {
        row.appendChild(U.el("span", "nm", x.name));
        row.appendChild(U.el("span", "meta", U.fmt(x.dur, 1) + "s / " + U.fmt(x.sizeMB, 1) + "MB"));
        var kb0 = U.el("button", "primary", "导出");
        kb0.title = "把这个会话导出成文件（演示环境直接下载 JSON）";
        kb0.style.padding = "0 6px";
        kb0.onclick = function (ev) { ev.stopPropagation(); mock.saveSession(x.name); };
        row.appendChild(kb0);
        var db0 = U.el("button", "ghost", "删除");
        db0.title = "从列表里删除这个录制会话";
        db0.style.padding = "0 6px";
        db0.onclick = function (ev) { ev.stopPropagation(); mock.removeSession(x.name); UI.renderSidebar(); };
        row.appendChild(db0);
      }
      sesWrap.appendChild(row);
    });

    /* 回收站（2026-11-25）：删除 = 移入 _trash，保留 7 天；这里给出可恢复入口。
       默认收起，避免把正常列表挤没；条数一直显示，避免"删了却不知道去哪了"。 */
    var trashBox = null;
    if (isRealRec) {
      var tr = (mock.rec.trash || []);
      trashBox = U.el("div", "hint");
      trashBox.style.marginTop = "2px";
      var trBtn = U.el("button", "ghost",
        "回收站 " + tr.length + " 条" + (tr.length ? (" · 保留 " + (mock.rec.trashKeepDays || 7) + " 天，可恢复") : "（空）"));
      trBtn.style.fontSize = "11px";
      trBtn.onclick = function (ev) { ev.stopPropagation(); REC_TRASH_OPEN = !REC_TRASH_OPEN; UI.renderSidebar(); };
      trashBox.appendChild(trBtn);
      if (REC_TRASH_OPEN && tr.length) {
        var trList = U.el("div", "mlist");
        trList.style.maxHeight = "180px";
        tr.forEach(function (x) {
          var trow = U.el("div", "rec-session");
          trow.setAttribute("data-trash", x.trash || "");
          var tline = U.el("div", "rec-session-line");
          var tnm = U.el("span", "nm", x.session || x.trash);
          tnm.title = x.trash || "";
          tline.appendChild(tnm);
          var rb = U.el("button", "primary", "恢复");
          rb.title = "原样恢复到 ~/arm_sessions（重名时会拒绝，可先彻底删掉同名的另一条）";
          rb.onclick = function (ev) { ev.stopPropagation(); mock.restoreSession(x.trash); };
          tline.appendChild(rb);
          var pb = U.el("button", "ghost", "彻底删除");
          pb.title = "真正从磁盘删除，不可恢复；确认框会再问一次";
          pb.onclick = function (ev) { ev.stopPropagation(); mock.purgeTrash(x.trash); };
          tline.appendChild(pb);
          var tmeta = U.el("div", "rec-session-meta",
            "删除于 " + (x.deleted_utc || "—") + " · " + U.fmt((x.size || 0) / 1048576, 1) + " MB · " +
            (x.expired ? "已超过保留期（仍未被自动删除）" : ("剩 " + U.fmt((x.expires_in_s || 0) / 86400, 1) + " 天")));
          trow.appendChild(tline);
          trow.appendChild(tmeta);
          trList.appendChild(trow);
        });
        trashBox.appendChild(trList);
      }
    }

    host.appendChild(section("录制", isRealRec ? "真机" : (chans.length + " 通道"), [
      hint("一行 = 一台设备的一个参数。要同一台设备录位置和电流，就加两行。"),
      hint(isRealRec
        ? "真机录制写 Jetson ~/arm_sessions/<时间>_<tag>/（电机帧 + IMU 帧 + channels.json 通道清单）；勾选的设备才写盘。点会话行『下载』整段拉到本机并逐文件核对 sha256。"
        : "停止后这一行出现『导出』：点它把这段录制写成文件（演示环境直接下载 JSON）。"),
      rowsWrap, addRow, sumBox, rbr, dirRow, rst, sesWrap
    ].concat(trashBox ? [trashBox] : []), true));
    /* 恢复滚动位置：按「顶部可见会话名」找回来，删除/刷新后都不跳回顶部 */
    restoreRecAnchor(sesWrap);

    var baseSel = U.el("select");
    [["fixed", "固定（世界水平）"], ["input", "IMU 输入"], ["manual", "手动欧拉角"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if ((cfg.robot.baseSource || cfg.robot.baseMode) === o[0]) op.selected = true;
      baseSel.appendChild(op);
    });
    var baseDev = U.el("select");
    mock.imus.forEach(function (im) {
      var op = U.el("option", null, "#" + im.id + " " + im.name); op.value = im.id;
      if ((cfg.robot.baseImuId || "base") === im.id) op.selected = true;
      baseDev.appendChild(op);
    });
    var baseDevRow = null, baseSelRow = null, baseHint = null;
    function syncBaseRows() {
      var mode = cfg.robot.baseSource || "fixed";
      if (baseDevRow) baseDevRow.style.display = mode === "input" ? "" : "none";
      if (rpyWrap) rpyWrap.style.display = mode === "manual" ? "" : "none";
      if (baseHint) baseHint.textContent = mode === "fixed"
        ? "固定：基座按世界水平处理，不需要别的输入。"
        : mode === "input"
          ? "IMU 输入：把所选 IMU 的姿态当作基座输入量；IMU 掉线会自动回退固定并告警。"
          : "手动：用上面三个欧拉角作为基座姿态。";
    }
    baseSel.onchange = function () {
      cfg.robot.baseSource = baseSel.value;
      if (baseSel.value === "input") cfg.robot.baseImuId = cfg.robot.baseImuId || (mock.imus[0] && mock.imus[0].id) || "base";
      store.save();
      log.info("基座姿态输入：" + baseSel.options[baseSel.selectedIndex].text);
      if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.refreshBaseShow) APP.view3d.refreshBaseShow(); }
      UI.renderSidebar();
    };
    baseDev.onchange = function () {
      cfg.robot.baseImuId = baseDev.value; store.save();
      log.info("基座姿态输入设备：" + baseDev.options[baseDev.selectedIndex].text);
      if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.refreshBaseShow) APP.view3d.refreshBaseShow(); }
    };

    var rpy = cfg.robot.baseEuler || [0, 0, 0];
    var rpyWrap = U.el("div", "row");
    rpyWrap.appendChild(U.el("label", null, "手动 R/P/Y °"));
    ["roll", "pitch", "yaw"].forEach(function (k, i) {
      var inp = U.el("input"); inp.type = "number"; inp.step = "0.5"; inp.value = rpy[i];
      inp.style.maxWidth = "62px";

      inp.onchange = function () {
        cfg.robot.baseEuler = cfg.robot.baseEuler || [0, 0, 0];
        cfg.robot.baseEuler[i] = parseFloat(inp.value) || 0;
        store.save();
        if (APP.view3d) APP.view3d.refresh();
        log.info("手动欧拉角：" + cfg.robot.baseEuler.join(", "));
      };
      rpyWrap.appendChild(inp);
    });

    baseSelRow = row("基座姿态输入", baseSel);
    baseDevRow = row("输入设备", baseDev);
    baseHint = hint("");
    syncBaseRows();
    var cnt = sceneNodes(); var nj = cnt.filter(function(x){return x.type==="joint";}).length, nl = cnt.filter(function(x){return x.type==="link";}).length, ns = cnt.filter(function(x){return x.type==="sensor";}).length;
    host.appendChild(section("关节与 3D", nj + " 关节 · " + nl + " 连杆 · " + ns + " 传感器", [
      buildTree(),
      treeActions(),
      appearanceBox()
    ], true));

    var kbOn = cfg.inputs.keyboard.enabled !== false || cfg.inputs.mouse.enabled !== false;
    var inDevs = [];
    if (kbOn) inDevs.push("键鼠");
    if (cfg.inputs.gamepad.enabled !== false) inDevs.push("手柄");
    host.appendChild(section("输入映射", inDevs.length ? inDevs.join(" · ") : "全部停用", [
      (APP.inputUI ? APP.inputUI.panel() : hint("输入模块未加载"))
    ], kbOn));
    /* 刚重建的输入面板里实时行是空的：立刻补一次，避免推摇杆/换电机时字幕闪一下 */
    if (APP.input && APP.input.syncLive) APP.input.syncLive();
    host.scrollTop = keepScrollTop;
  };

  function kvRow(label, valueId) {
    var r = U.el("div", "row");
    r.appendChild(U.el("label", null, label));
    var v = U.el("div", "v", "—"); v.id = valueId;
    r.appendChild(v);
    return r;
  }

  /* ===== 场景树（Webots 式：base 是特殊 joint，节点分 joint / link / sensor） ===== */
  var TYPES = {
    joint: { tag: "J", cls: "tJ", label: "关节" },
    link: { tag: "L", cls: "tL", label: "连杆" },
    sensor: { tag: "S", cls: "tS", label: "传感器" }
  };
  function sceneNodes() { return (store.cfg.robot.scene && store.cfg.robot.scene.nodes) || []; }
  function nodeById(id) { return sceneNodes().filter(function (n) { return n.id === id; })[0] || null; }
  function childrenOf(id) { return sceneNodes().filter(function (n) { return (n.parent || null) === (id || null); }); }
  function collapsedMap() {
    var ui = store.cfg.ui || (store.cfg.ui = {});
    return ui.collapsed || (ui.collapsed = {});
  }
  function detailOf(n) {
    if (n.type === "joint") {
      if (n.special) return "世界根";
      if (n.motorId == null) return "无电机";
      var mo = (store.cfg.motors || []).filter(function (x) { return x.id === n.motorId; })[0];
      return mo ? mo.name : ("电机 #" + n.motorId);
    }
    if (n.type === "link") {
      var g = n.geometry || {};
      if (!g.shape || g.shape === "none") return "无模型";
      if (g.shape === "mesh") return "模型 " + (APP.mesh.names[n.id] || g.meshName || "(未载入)");
      if (g.shape === "cylinder") return "圆柱 r=" + U.fmt(g.r, 3) + " h=" + U.fmt(g.h, 3);
      if (g.shape === "capsule") return "胶囊 r=" + U.fmt(g.r, 3) + " h=" + U.fmt(g.h, 3);
      if (g.shape === "box") return "长方体 " + U.fmt(g.sx, 2) + "×" + U.fmt(g.sy, 2) + "×" + U.fmt(g.sz, 2);
      if (g.shape === "sphere") return "球 r=" + U.fmt(g.r, 3);
      return g.shape;
    }
    var s = n.sensor || {};
    var im = (store.cfg.imus || []).filter(function (x) { return s.uuid && x.uuid === s.uuid; })[0]
      || (store.cfg.imus || []).filter(function (x) { return s.role && x.role === s.role; })[0];
    return im ? im.name : (s.role || s.kind || "");
  }
  function ensureSelect(id) {
    UI.selNode = id;
    var n = nodeById(id);
    UI.selKind = null; UI.selNode = id;
    if (n && n.type === "joint" && n.motorId != null) { UI.sel = n.motorId; UI.tab = "状态"; }
  }

  function closeNodeMenu() {
    var m = document.getElementById("nodeMenu");
    if (m && m.parentNode) m.parentNode.removeChild(m);
  }
  function openNodeMenu(ev, n) {
    ev.stopPropagation();
    if (ev.preventDefault) ev.preventDefault();
    closeNodeMenu();
    var menu = U.el("div", "nodemenu"); menu.id = "nodeMenu";
    menu.style.left = Math.round(ev.clientX || 0) + "px";
    menu.style.top = Math.round(ev.clientY || 0) + "px";
    function item(text, fn, cls) {
      var b = U.el("div", "nodemenu-item " + (cls || ""), text);
      b.onclick = function (e) { e.stopPropagation(); closeNodeMenu(); fn(); };
      menu.appendChild(b);
    }
    item("编辑 " + (n.name || n.id), function () { ensureSelect(n.id); UI.renderSidebar(); UI.renderContext(); });
    if (n.type === "joint" || n.type === "link") {
      menu.appendChild(U.el("div", "nodemenu-sep"));
      item("添加关节 joint", function () { addSceneNode("joint", n.id); });
      item("添加连杆 link", function () { addSceneNode("link", n.id); });
    }
    if (n.type === "link") {
      item("添加传感器 sensor", function () { addSceneNode("sensor", n.id); });
      item("导入模型 STL/OBJ", function () { pickMesh(n.id); });
    }
    if (!n.special) {
      menu.appendChild(U.el("div", "nodemenu-sep"));
      item("删除（连同子节点）…", function () { confirmDeleteNode(n); }, "danger");
    }
    document.body.appendChild(menu);
    setTimeout(function () {
      function onDown(e) { if (menu.parentNode && menu.contains(e.target)) return; closeNodeMenu(); document.removeEventListener("pointerdown", onDown); }
      document.addEventListener("pointerdown", onDown);
    }, 0);
  }

  function addSceneNode(type, parentId) {
    if (!APP.scene.canAdd(type, parentId)) {
      var host = nodeById(parentId);
      log.warn("结构不允许：" + TYPES[type].label + " 不能挂在 " + (host ? (TYPES[host.type].label + " " + (host.name || host.id)) : parentId) + " 下。" +
        (type === "sensor" ? "sensor 必须是 link 的子节点（按构型画布）。" : "joint / link 只能挂在 joint 或 link 下。"));
      return;
    }
    var n = APP.scene.add(type, parentId);
    if (!n) { log.warn("不能挂到这个节点下：" + parentId); return; }
    store.save();
    if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.fit) APP.view3d.fit(); }
    ensureSelect(n.id);
    bus.emit("motors-changed");
    UI.renderSidebar(); UI.renderContext();
    log.ok("已添加" + TYPES[type].label + "：" + (n.name || n.id) + "（父节点 " + parentId + "）");
  }

  function confirmDialog(text, onYes) {
    var mask = U.el("div", "dlgmask");
    var box = U.el("div", "dlgbox");
    box.appendChild(U.el("div", "dlgtext", text));
    var rowb = U.el("div", "btnrow");
    var no = U.el("button", "ghost", "取消");
    var yes = U.el("button", "danger", "删除");
    no.onclick = function () { mask.parentNode && mask.parentNode.removeChild(mask); };
    yes.onclick = function () { mask.parentNode && mask.parentNode.removeChild(mask); onYes(); };
    rowb.appendChild(no); rowb.appendChild(yes);
    box.appendChild(rowb);
    mask.appendChild(box);
    mask.onclick = function (ev) { if (ev.target === mask) mask.parentNode.removeChild(mask); };
    document.body.appendChild(mask);
  }
  function subtreeCount(id) {
    var n = 1;
    childrenOf(id).forEach(function (c) { n += subtreeCount(c.id); });
    return n;
  }
  function confirmDeleteNode(node) {
    var cnt = subtreeCount(node.id);
    confirmDialog("删除 " + TYPES[node.type].label + "「" + (node.name || node.id) + "」" + (cnt > 1 ? "及其 " + (cnt - 1) + " 个子节点" : "") + "？", function () {
      deleteSceneNode(node.id);
    });
  }

  function deleteSceneNode(id) {
    var n = nodeById(id);
    if (!n || n.special) return;
    APP.scene.remove(id);
    store.save();
    if (UI.selNode === id) { UI.selNode = null; }
    if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.fit) APP.view3d.fit(); }
    bus.emit("motors-changed");
    UI.renderSidebar(); UI.renderContext();
    log.warn("已删除" + TYPES[n.type].label + "：" + (n.name || n.id) + "（含子节点）");
  }

  function sceneRow(n, depth) {
    var t = TYPES[n.type] || TYPES.link;
    var kids = childrenOf(n.id);
    var col = collapsedMap();
    var r = U.el("div", "trow tnode " + t.cls + (UI.selNode === n.id ? " active" : ""));
    r.style.paddingLeft = (6 + depth * 15) + "px";
    r.onclick = function (ev) { ev.stopPropagation(); ensureSelect(n.id); UI.renderSidebar(); UI.renderContext(); if (APP.view3d) APP.view3d.refresh(); };

    var ex = U.el("span", "texp", kids.length ? (col[n.id] ? "▸" : "▾") : "");
    ex.onclick = function (ev) {
      ev.stopPropagation();
      var m = collapsedMap();
      if (col[n.id]) delete m[n.id]; else m[n.id] = 1;
      store.save(); UI.renderSidebar();
    };
    r.appendChild(ex);

    r.appendChild(U.el("span", "tbadge " + t.cls, t.tag));
    r.appendChild(U.el("span", "tname", n.name || n.id));
    r.appendChild(U.el("span", "tmeta", detailOf(n)));
    r.oncontextmenu = function (ev) { openNodeMenu(ev, n); };
    r.title = "右键：编辑 / 添加子节点 / 删除";
    return r;
  }

  function buildTree() {
    var wrap = U.el("div", "tree scene");
    var base = nodeById("base");
    if (!base) { wrap.appendChild(hint("场景树未初始化")); return wrap; }
    var col = collapsedMap();
    var seen = {};
    function walk(n, depth) {
      if (seen[n.id]) return;
      seen[n.id] = true;
      wrap.appendChild(sceneRow(n, depth));
      if (col[n.id]) return;
      childrenOf(n.id).forEach(function (c) { walk(c, depth + 1); });
    }
    walk(base, 0);
    return wrap;
  }

  function treeActions() {
    return hint("右键节点：编辑 / 添加 / 删除");
  }

  var AP_DEFAULT = { joint: { color: "#3fbf7f", rScale: 1.6, hScale: 2.0 }, sensor: { color: "#ff8c00", size: 0.03 } };
  function appearanceBox() {
    var r = store.cfg.robot;
    var ap = r.appearance || (r.appearance = {});
    ap.joint = Object.assign({}, AP_DEFAULT.joint, ap.joint || {});
    ap.sensor = Object.assign({}, AP_DEFAULT.sensor, ap.sensor || {});
    var box = U.el("div", "apbox");
    var uiState = store.cfg.ui || (store.cfg.ui = {});
    var open = !!uiState.appearOpen;
    var head = U.el("div", "aptitle");
    head.textContent = (open ? "▼ " : "▶ ") + "外观设置（关节 / 传感器）";
    var body = U.el("div", "apbody");
    if (!open) body.style.display = "none";
    head.onclick = function () {
      uiState.appearOpen = !uiState.appearOpen;
      store.save();
      body.style.display = uiState.appearOpen ? "" : "none";
      head.textContent = (uiState.appearOpen ? "▼ " : "▶ ") + "外观设置（关节 / 传感器）";
    };
    box.appendChild(head);
    box.appendChild(body);
    var form = U.el("div", "form");
    function colorRow(label, val) {
      var i = U.el("input"); i.type = "color"; i.value = val; form.appendChild(row(label, i)); return i;
    }
    function numRow(label, val, step) {
      var i = U.el("input"); i.type = "number"; i.step = step || "0.1"; i.value = val; form.appendChild(row(label, i)); return i;
    }
    var jc = colorRow("关节颜色", ap.joint.color);
    var jr = numRow("关节块半径倍数（相对连杆半径）", ap.joint.rScale, "0.1");
    var jh = numRow("关节块厚度倍数", ap.joint.hScale, "0.1");
    var sc = colorRow("传感器颜色", ap.sensor.color);
    var ss = numRow("传感器边长 m", ap.sensor.size, "0.005");
    var apply = U.el("button", "primary", "应用外观");
    apply.onclick = function () {
      ap.joint.color = jc.value;
      ap.joint.rScale = Math.max(0.1, parseFloat(jr.value) || 1.6);
      ap.joint.hScale = Math.max(0.1, parseFloat(jh.value) || 2.0);
      ap.sensor.color = sc.value;
      ap.sensor.size = Math.max(0.001, parseFloat(ss.value) || 0.03);
      store.save();
      if (APP.view3d) APP.view3d.refresh();
      log.ok("外观已更新：关节 " + ap.joint.color + "，传感器 " + ap.sensor.color + " / " + ap.sensor.size.toFixed(3) + " m");
    };
    var rb = U.el("div", "btnrow"); rb.appendChild(apply);
    form.appendChild(rb);
    body.appendChild(form);
    return box;
  }

  /* key = 内存里的几何键（主几何用 link id，附加几何用 linkId:pid）；part 存在时只改这一块 */
  function pickMesh(linkId, part, key) {
    var inp = document.createElement("input");
    inp.type = "file"; inp.accept = ".stl,.obj";
    inp.onchange = function () {
      var f = inp.files && inp.files[0];
      if (!f) return;
      var memKey = key || linkId;
      APP.mesh.load(memKey, f, function (res) {
        if (!res.ok) { log.error("模型导入失败：" + res.error); return; }
        var n = nodeById(linkId);
        if (!n) return;
        if (part) { part.shape = "mesh"; part.meshName = res.name; part.meshSize = res.size; }
        else { n.geometry = n.geometry || {}; n.geometry.shape = "mesh"; n.geometry.meshName = res.name; n.geometry.meshSize = res.size; }
        store.save();
        if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.fit) APP.view3d.fit(); }
        UI.renderSidebar(); UI.renderContext();
        log.ok("模型已导入：" + res.name + "（" + res.count + " 个三角面），挂到 " + (n.name || linkId));
      });
    };
    inp.click();
  }

  /* 编辑器用的小控件：数值 / 向量 / 下拉 */
  function geomNum(form, label, val, step) {
    var i = U.el("input"); i.type = "number"; i.step = step || "0.01"; i.value = (val == null ? "" : val);
    form.appendChild(row(label, i)); return i;
  }
  function geomVec(form, label, arr) {
    var wrap = U.el("div", "row");
    wrap.appendChild(U.el("label", null, label));
    var out = [];
    [0, 1, 2].forEach(function (k) {
      var i = U.el("input"); i.type = "number"; i.step = "1"; i.value = (arr && arr[k] != null) ? arr[k] : 0;
      i.style.maxWidth = "60px";
      wrap.appendChild(i); out.push(i);
    });
    form.appendChild(wrap); return out;
  }
  function geomSel(form, label, opts, val) {
    var sel = U.el("select");
    opts.forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (String(o[0]) === String(val)) op.selected = true;
      sel.appendChild(op);
    });
    form.appendChild(row(label, sel)); return sel;
  }
  function renderSceneEditor(host, title) {
    var n = nodeById(UI.selNode);
    if (!n) { title.textContent = "未选择"; host.appendChild(hint("该节点已不存在，点左侧树重新选。")); return; }
    var t = TYPES[n.type] || TYPES.link;
    title.textContent = t.label + " " + (n.name || n.id);
    var form = U.el("div", "form");
    var nameIn = U.el("input"); nameIn.value = n.name || n.id; form.appendChild(row("名称", nameIn));
    var fields = {};

    if (n.type === "joint") {
      if (n.special) {
        form.appendChild(hint("base 是场景根节点，代表世界；子节点挂 joint / link。"));
        var bs = geomSel(form, "基座姿态输入", [["fixed", "固定（世界水平）"], ["input", "IMU 输入"], ["manual", "手动欧拉角"]], store.cfg.robot.baseSource || "fixed");
        var imuOpts = [];
        mock.imus.forEach(function (im) { imuOpts.push([im.id, "#" + im.id + " " + im.name]); });
        var bd = geomSel(form, "输入设备", imuOpts, store.cfg.robot.baseImuId || "base");
        var be = geomVec(form, "手动 R/P/Y °", store.cfg.robot.baseEuler || [0, 0, 0]);
        /* 基坐标的三根轴各对应 IMU 的哪根轴（就是“基坐标 X → IMU Y”这种说法）。
           界面按基坐标列，内部仍用 IMU→基坐标 的 mountMap 存。 */
        var AX_L = ["x", "y", "z"], AX_U = ["X", "Y", "Z"];
        var invMap = function (mp) {
          var out = ["+X", "+Y", "+Z"];
          for (var j = 0; j < 3; j++) {
            var s0 = String((mp && mp[j]) || "").trim();
            var k0 = AX_L.indexOf(s0.replace(/^[+-]/, "").toLowerCase());
            if (k0 >= 0) out[k0] = (s0.charAt(0) === "-" ? "-" : "+") + AX_U[j];
          }
          return out;
        };
        var fromInv = function (inv) {
          var out = ["+x", "+y", "+z"];
          for (var k1 = 0; k1 < 3; k1++) {
            var s1 = String(inv[k1] || "").trim();
            var j1 = AX_L.indexOf(s1.replace(/^[+-]/, "").toLowerCase());
            if (j1 >= 0) out[j1] = (s1.charAt(0) === "-" ? "-" : "+") + AX_L[k1];
          }
          return out;
        };
        var mapSels = [];
        ["X", "Y", "Z"].forEach(function (bn) {
          var row = U.el("div", "row");
          row.appendChild(U.el("label", null, "基坐标 " + bn + " →"));
          var s = U.el("select"); s.style.maxWidth = "110px";
          ["+X", "-X", "+Y", "-Y", "+Z", "-Z"].forEach(function (v) {
            var op = U.el("option", null, "IMU " + v); op.value = v; s.appendChild(op);
          });
          row.appendChild(s); mapSels.push(s); form.appendChild(row);
        });
        var liveHint = hint(""); liveHint.id = "base_live"; form.appendChild(liveHint);
        var curImu = function () {
          return mock.imus.filter(function (x) { return x.id === bd.value; })[0];
        };
        var syncMap = function () {
          var im = curImu(), mp = (im && im.mountMap) || ["+x", "+y", "+z"];
          var inv = invMap(mp), on = bs.value === "input";
          mapSels.forEach(function (s, k2) { s.value = inv[k2]; s.parentNode.style.display = on ? "" : "none"; });
          liveHint.style.display = on ? "" : "none";
        };
        /* 改一格就自动配平：被挤走的那根换到腾出来的轴上；若成了镜像
           （单根取反物理上不存在），把下一根一起取反，始终保持右手系。 */
        var flipSign = function (v) { return (v.charAt(0) === "-" ? "+" : "-") + v.replace(/^[+-]/, ""); };
        mapSels.forEach(function (s) {
          s.onchange = function () {
            var im = curImu(); if (!im) return;
            var inv = invMap(im.mountMap || ["+x", "+y", "+z"]);
            var k3 = mapSels.indexOf(s), v = s.value, old = inv[k3], clash = -1;
            for (var i2 = 0; i2 < 3; i2++) { if (i2 !== k3 && inv[i2].replace(/^[+-]/, "") === v.replace(/^[+-]/, "")) clash = i2; }
            inv[k3] = v;
            if (clash >= 0) inv[clash] = inv[clash].charAt(0) + old.replace(/^[+-]/, "");
            var paired = -1;
            if (!APP.view3d.mapValid(fromInv(inv))) {
              paired = (k3 + 1) % 3;
              inv[paired] = flipSign(inv[paired]);
            }
            var mp2 = fromInv(inv);
            if (!APP.view3d.mapValid(mp2)) { log.warn("这组对应用不了，请换一根"); syncMap(); return; }
            mock.setImuMap(im.id, mp2);
            log.ok("轴对应已保存：" + inv.map(function (v2, i3) { return "基坐标 " + AX_U[i3] + " → IMU " + v2; }).join(" ｜ ")
              + (paired >= 0 ? "（为保持右手系，已同时把 基坐标 " + AX_U[paired] + " 取反）" : ""));
            syncMap();
          };
        });
        var bdRow = bd.parentNode, beRow = be[0].parentNode;
        var syncBase = function () {
          bdRow.style.display = bs.value === "input" ? "" : "none";
          beRow.style.display = bs.value === "manual" ? "" : "none";
          syncMap();
        };
        bs.onchange = function () { store.cfg.robot.baseSource = bs.value; store.save(); syncBase(); if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.refreshBaseShow) APP.view3d.refreshBaseShow(); } log.info("基座姿态输入：" + bs.options[bs.selectedIndex].text); };
        bd.onchange = function () { store.cfg.robot.baseImuId = bd.value; store.save(); syncMap(); if (APP.view3d) { APP.view3d.refresh(); if (APP.view3d.refreshBaseShow) APP.view3d.refreshBaseShow(); } log.info("基座姿态输入设备：" + bd.options[bd.selectedIndex].text); };
        be.forEach(function (inp, i) { inp.onchange = function () { store.cfg.robot.baseEuler = store.cfg.robot.baseEuler || [0, 0, 0]; store.cfg.robot.baseEuler[i] = parseFloat(inp.value) || 0; store.save(); if (APP.view3d) APP.view3d.refresh(); log.info("手动欧拉角：" + store.cfg.robot.baseEuler.join(", ")); }; });
        syncBase();
      } else {
        var parentOpts = [];
        sceneNodes().forEach(function (x) {
          if (x.type === "joint" && x.id !== n.id) parentOpts.push([x.id, x.id + " " + (x.name || "")]);
        });
        fields.parent = geomSel(form, "父关节", parentOpts, n.parent || "base");
        fields.mount = geomVec(form, "安装位置 x/y/z m", n.mount || [0, 0, 0]);
        fields.axis = geomVec(form, "转轴（关节系）", n.axis || [0, 0, 1]);
        fields.origin = geomVec(form, "安装旋转 R/P/Y °", n.origin || [0, 0, 0]);
        fields.zero = geomNum(form, "零点 °", n.zero || 0, "0.1");
        fields.dir = geomSel(form, "方向", [[1, "+1"], [-1, "−1"]], n.dir || 1);
        var moOpts = [["", "（不绑定）"]];
        mock.motors.forEach(function (m) { moOpts.push([m.id, "#" + m.id + " " + m.name]); });
        fields.motor = geomSel(form, "对应电机", moOpts, n.motorId == null ? "" : n.motorId);
      }
    } else if (n.type === "link") {
      var g = n.geometry || (n.geometry = {});
      fields.shape = geomSel(form, "几何模型", [["none", "无（只验证关节关系）"], ["cylinder", "圆柱"], ["capsule", "胶囊"], ["box", "长方体"], ["sphere", "球"], ["mesh", "导入模型（STL/OBJ）"]], g.shape || "none");
      fields.shape.onchange = function () {
        g.shape = fields.shape.value; store.save();
        if (APP.view3d) APP.view3d.refresh();
        UI.renderContext();
      };
      var shp = fields.shape.value;
      if (shp === "none") {
        form.appendChild(hint("无模型：三维里这个连杆不画几何，只保留关节坐标与轴线，用来单独验证关节关系。"));
      } else if (shp === "cylinder") {
        fields.r = geomNum(form, "半径 m", g.r, "0.005");
        fields.h = geomNum(form, "高度 m", g.h, "0.005");
      } else if (shp === "capsule") {
        fields.r = geomNum(form, "半径 m", g.r, "0.005");
        fields.h = geomNum(form, "柱段高度 m（不含两端半球）", g.h, "0.005");
      } else if (shp === "box") {
        fields.sx = geomNum(form, "长 x m", g.sx, "0.005");
        fields.sy = geomNum(form, "宽 y m", g.sy, "0.005");
        fields.sz = geomNum(form, "高 z m", g.sz, "0.005");
      } else if (shp === "sphere") {
        fields.r = geomNum(form, "半径 m", g.r, "0.005");
      } else if (shp === "mesh") {
        var meshRow = U.el("div", "row");
        meshRow.appendChild(U.el("label", null, "模型文件"));
        meshRow.appendChild(U.el("div", "v", APP.mesh.names[n.id] || g.meshName || "（未载入）"));
        form.appendChild(meshRow);
        fields.scale = geomNum(form, "缩放（毫米模型填 0.001）", g.scale || 1, "0.001");
        var imp = U.el("button", "ghost", "导入 STL / OBJ");
        imp.onclick = function () { pickMesh(n.id); };
        form.appendChild(imp);
        form.appendChild(hint("模型只存在内存里：刷新页面后文件名还在，几何需要重新导入（浏览器不允许 file:// 页面持久存大块几何）。"));
        if (g.meshSize && g.meshSize.length === 3) {
          form.appendChild(hint("模型原始包围盒：" + g.meshSize.map(function (x) { return (Number(x) || 0).toFixed(3); }).join(" × ") + "（模型单位，乘上面的缩放后是米）"));
        }
      }
      fields.color = U.el("input");
      fields.color.type = "color";
      fields.color.value = g.color || "#5a6b7c";
      form.appendChild(row("外观颜色 RGB", fields.color));
      fields.offset = geomVec(form, "模型偏移 x/y/z m", g.offset || [0, 0, 0]);
      fields.rot = geomVec(form, "模型旋转 R/P/Y °", g.rot || [0, 0, 0]);

      /* ---- 附加几何：同一根杆可以挂多块（方管本体 + 两头法兰等） ---- */
      var partsArr = g.parts || (g.parts = []);
      form.appendChild(U.el("div", "parthead", "附加几何（可多个）"));
      fields.parts = [];
      partsArr.forEach(function (pt, pi) {
        if (!pt.pid) pt.pid = "p" + Math.random().toString(36).slice(2, 7);
        var card = U.el("div", "partcard");
        card.appendChild(U.el("div", "parttitle", "几何 " + (pi + 1) + "（" + (pt.shape || "cylinder") + "）"));
        var box1 = U.el("div", "form"); card.appendChild(box1);
        var pf = {};
        pf.shape = geomSel(box1, "形状", [["cylinder", "圆柱"], ["capsule", "胶囊"], ["box", "长方体"], ["sphere", "球"], ["mesh", "导入模型"]], pt.shape || "cylinder");
        var box2 = U.el("div", "form"); card.appendChild(box2);
        function rebuildSub() {
          box2.innerHTML = "";
          pf.r = pf.h = pf.sx = pf.sy = pf.sz = pf.scale = null;
          var sh = pf.shape.value;
          if (sh === "cylinder" || sh === "capsule") {
            pf.r = geomNum(box2, "半径 m", pt.r, "0.005");
            pf.h = geomNum(box2, sh === "capsule" ? "柱段高度 m" : "长度 m", pt.h, "0.005");
          } else if (sh === "box") {
            pf.sx = geomNum(box2, "长 x m", pt.sx, "0.005");
            pf.sy = geomNum(box2, "宽 y m", pt.sy, "0.005");
            pf.sz = geomNum(box2, "高 z m", pt.sz, "0.005");
          } else if (sh === "sphere") {
            pf.r = geomNum(box2, "半径 m", pt.r, "0.005");
          } else if (sh === "mesh") {
            pf.scale = geomNum(box2, "缩放（毫米模型填 0.001）", pt.scale || 1, "0.001");
            if (pt.meshSize && pt.meshSize.length === 3) box2.appendChild(hint("原始包围盒 " + pt.meshSize.map(function (x) { return (Number(x) || 0).toFixed(3); }).join(" × ")));
            var pb = U.el("button", "ghost", "导入 STL / OBJ");
            pb.onclick = function () { pickMesh(n.id, pt, n.id + ":" + pt.pid); };
            box2.appendChild(pb);
          }
        }
        pf.shape.onchange = function () { pt.shape = pf.shape.value; rebuildSub(); };
        rebuildSub();
        pf.offset = geomVec(box1, "偏移 x/y/z m", pt.offset || [0, 0, 0]);
        pf.rot = geomVec(box1, "旋转 R/P/Y °", pt.rot || [0, 0, 0]);
        pf.color = U.el("input"); pf.color.type = "color"; pf.color.value = pt.color || g.color || "#5a6b7c";
        box1.appendChild(row("颜色 RGB", pf.color));
        var del = U.el("button", "ghost", "删除这个几何");
        del.onclick = function () {
          var k = partsArr.indexOf(pt); if (k >= 0) partsArr.splice(k, 1);
          store.save(); if (APP.view3d) APP.view3d.refresh();
          log.info("已删除附加几何，剩 " + partsArr.length + " 块");
          UI.renderContext();
        };
        card.appendChild(del);
        form.appendChild(card);
        fields.parts.push({ part: pt, f: pf });
      });
      var addPart = U.el("button", "ghost", "＋ 添加附加几何");
      addPart.onclick = function () {
        partsArr.push({ pid: "p" + Math.random().toString(36).slice(2, 7), shape: "cylinder", r: 0.02, h: 0.05, offset: [0, 0, 0], rot: [0, 0, 0], color: g.color || "#5a6b7c" });
        store.save(); if (APP.view3d) APP.view3d.refresh();
        log.info("已添加附加几何，共 " + partsArr.length + " 块");
        UI.renderContext();
      };
      form.appendChild(addPart);
    } else {
      var s = n.sensor || (n.sensor = {});
      var linkOpts = [];
      sceneNodes().forEach(function (x) { if (x.type === "link") linkOpts.push([x.id, x.id + " " + (x.name || "")]); });
      fields.host = geomSel(form, "挂在（link）", linkOpts, n.parent || "");
      fields.kind = geomSel(form, "类型", [["imu", "IMU"], ["encoder", "编码器"], ["other", "其他"]], s.kind || "imu");
      var roleIn = U.el("input"); roleIn.value = s.role || ""; form.appendChild(row("角色", roleIn));
      var uuidIn = U.el("input"); uuidIn.value = s.uuid || ""; form.appendChild(row("UUID / 序号", uuidIn));
      fields.offset = geomVec(form, "安装偏移 x/y/z m", n.offset || [0, 0, 0]);
      fields.rot = geomVec(form, "安装旋转 R/P/Y °", n.rot || [0, 0, 0]);
    }

    var apply = U.el("button", "primary", "应用");
    apply.onclick = function () {
      n.name = (nameIn.value || n.id).trim();
      if (n.type === "joint") {
        if (n.special) {
          store.save(); UI.renderSidebar(); UI.renderContext();
          log.ok("已更新基座节点：" + n.name);
          return;
        }
        if (!APP.scene.reparent(n.id, fields.parent.value)) { log.warn("这个父节点会造成环，已拒绝"); return; }
        n.mount = fields.mount.map(function (i) { return parseFloat(i.value) || 0; });
        n.axis = fields.axis.map(function (i) { return parseFloat(i.value) || 0; });
        n.origin = fields.origin.map(function (i) { return parseFloat(i.value) || 0; });
        n.zero = parseFloat(fields.zero.value) || 0;
        n.dir = parseInt(fields.dir.value, 10) === -1 ? -1 : 1;
        n.motorId = fields.motor.value === "" ? null : parseInt(fields.motor.value, 10);
      } else if (n.type === "link") {
        var g2 = n.geometry || (n.geometry = {});
        g2.shape = fields.shape.value;
        if (fields.r) g2.r = Math.max(0.0001, parseFloat(fields.r.value) || 0.0001);
        if (fields.h) g2.h = Math.max(0.0001, parseFloat(fields.h.value) || 0.0001);
        if (fields.sx) g2.sx = Math.max(0.0001, parseFloat(fields.sx.value) || 0.0001);
        if (fields.sy) g2.sy = Math.max(0.0001, parseFloat(fields.sy.value) || 0.0001);
        if (fields.sz) g2.sz = Math.max(0.0001, parseFloat(fields.sz.value) || 0.0001);
        if (fields.scale) g2.scale = Math.max(0.000001, parseFloat(fields.scale.value) || 1);
        if (fields.color) g2.color = fields.color.value;
        g2.offset = fields.offset.map(function (i) { return parseFloat(i.value) || 0; });
        g2.rot = fields.rot.map(function (i) { return parseFloat(i.value) || 0; });
        if (fields.parts) {
          g2.parts = fields.parts.map(function (it) {
            var pt = it.part, f = it.f, sh = f.shape.value;
            pt.shape = sh;
            if (sh === "cylinder" || sh === "capsule") { pt.r = Math.max(0.0001, parseFloat(f.r.value) || 0.02); pt.h = Math.max(0.0001, parseFloat(f.h.value) || 0.05); }
            else if (sh === "box") { pt.sx = Math.max(0.0001, parseFloat(f.sx.value) || 0.05); pt.sy = Math.max(0.0001, parseFloat(f.sy.value) || 0.05); pt.sz = Math.max(0.0001, parseFloat(f.sz.value) || 0.05); }
            else if (sh === "sphere") { pt.r = Math.max(0.0001, parseFloat(f.r.value) || 0.02); }
            else if (sh === "mesh") { pt.scale = Math.max(0.000001, parseFloat(f.scale.value) || 1); }
            pt.offset = f.offset.map(function (i) { return parseFloat(i.value) || 0; });
            pt.rot = f.rot.map(function (i) { return parseFloat(i.value) || 0; });
            pt.color = f.color.value;
            return pt;
          });
        }
      } else if (n.type === "sensor") {
        if (fields.host && fields.host.value && fields.host.value !== n.parent && !APP.scene.reparent(n.id, fields.host.value)) {
          log.warn("sensor 只能挂在 link 下，已拒绝"); return;
        }
        var s2 = n.sensor || (n.sensor = {});
        s2.kind = fields.kind.value;
        s2.role = roleIn.value.trim();
        s2.uuid = uuidIn.value.trim();
        n.offset = fields.offset.map(function (i) { return parseFloat(i.value) || 0; });
        n.rot = fields.rot.map(function (i) { return parseFloat(i.value) || 0; });
      }
      store.save();
      if (APP.view3d) APP.view3d.refresh();
      bus.emit("motors-changed");
      log.ok("已应用" + t.label + "：" + (n.name || n.id));
      UI.renderSidebar(); UI.renderContext();
    };
    var back = U.el("button", "ghost", "返回");
    back.onclick = function () { UI.selNode = null; UI.renderSidebar(); UI.renderContext(); };
    var rb = U.el("div", "btnrow"); rb.appendChild(apply); rb.appendChild(back);
    form.appendChild(rb);
    if (n.type === "joint") form.appendChild(hint("转轴写关节系方向（URDF：z 为转轴）；安装旋转把关节系摆到父节点；连杆外形与朝向在它下面那根 link 里设。"));
    if (n.type === "sensor") form.appendChild(hint("sensor 是 link 的子类：它自己不产生运动，只是挂在父节点上的一个测点（IMU 装在哪就挂哪）。"));
    host.appendChild(form);
  }

  UI.renderContext = function () {
    var host = U.$("#ctxBody"), title = U.$("#ctxTitle");
    host.innerHTML = "";
    if (UI.selNode) { renderSceneEditor(host, title); return; }
    var m = (typeof UI.sel === "number") ? mock.find(UI.sel) : null;
    var im = (typeof UI.sel === "string" && UI.sel.indexOf("imu:") === 0)
      ? mock.imus.filter(function (x) { return x.id === UI.sel.slice(4); })[0] : null;
    /* 数值输入框统一两位小数；null/空仍显示空，避免“—”被当成数字。 */
    function num2(v) {
      return (v == null || v === "" || !isFinite(Number(v))) ? "" : U.fmt(v, 2);
    }
    if (!m && !im) {
      title.textContent = "未选择";
      host.appendChild(hint("点左侧『电机』列表里任意一台，这里显示并编辑它的参数；点『IMU』列表可看 IMU 数据。"));
      return;
    }
    if (im) {
      title.textContent = im.name;
      var tabsI = ["状态", "设置"];
      var barI = U.el("div", "tabs");
      tabsI.forEach(function (t) {
        var b = U.el("button", t === UI.tab ? "active" : "", t);
        b.onclick = function () { UI.tab = t; UI.renderContext(); };
        barI.appendChild(b);
      });
      host.appendChild(barI);

      if (UI.tab === "设置") {
        var fI = U.el("div", "form");
        function fld(label, value, type, step) {
          var i = U.el("input");
          if (type) i.type = type;
          if (step) i.step = step;
          i.value = value == null ? "" : value;
          fI.appendChild(row(label, i));
          return i;
        }
        var fId = fld("ID", im.id);
        var fName = fld("名称", im.name);
        var fModel = fld("型号", im.model);
        var fUuid = fld("UUID", im.uuid);
        var fPort = fld("端口", im.port);
        var fBaud = U.el("select");
        var bauds = [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000];
        if (bauds.indexOf(im.baud) < 0) bauds.push(im.baud);
        bauds.sort(function (a, b) { return a - b; });
        bauds.forEach(function (b) {
          var op = U.el("option", null, String(b)); op.value = String(b); if (b === im.baud) op.selected = true; fBaud.appendChild(op);
        });
        fI.appendChild(row("波特率", fBaud));
        var fRate = fld("速率 Hz", im.rateHz, "number", "1");
        var fCoord = U.el("select");
        var coords = ["ENU 世界系（东-北-天）", "NWU 世界系（北-西-天）", "自定义 URFR 码（如 024）"];
        if (coords.indexOf(im.coord) < 0) coords.push(im.coord);
        coords.forEach(function (c) {
          var op = U.el("option", null, c); op.value = c; if (im.coord === c) op.selected = true; fCoord.appendChild(op);
        });
        fI.appendChild(row("坐标系", fCoord));
        var fNote = fld("安装备注", im.mountNote);
        var apply = U.el("button", "primary", "应用设置");
        apply.onclick = function () {
          mock.applyImuCfg(im.id, {
            id: fId.value.trim() || im.id,
            name: fName.value.trim() || im.name,
            model: fModel.value.trim() || im.model,
            uuid: fUuid.value.trim(),
            port: fPort.value.trim() || "auto",
            baud: parseInt(fBaud.value, 10) || 921600,
            rateHz: U.clamp(parseInt(fRate.value, 10) || 1000, 1, 10000),
            coord: fCoord.value,
            mountNote: fNote.value.trim()
          });
          UI.sel = "imu:" + (fId.value.trim() || im.id);
          UI.renderSidebar(); UI.renderContext();
        };
        var delI = U.el("button", "danger", "删除这个 IMU");
        delI.onclick = function () { mock.removeImu(im.id); UI.sel = null; UI.renderSidebar(); UI.renderContext(); };
        var bbI = U.el("div", "btnrow"); bbI.appendChild(apply); bbI.appendChild(delI);
        fI.appendChild(bbI);
        var cardS = U.el("div", "card");
        cardS.appendChild(U.el("h4", null, "IMU 参数（可换型号、可改速率，不锁定 1000 Hz）"));
        cardS.appendChild(fI);
        host.appendChild(cardS);
        host.appendChild(hint("名称随便写（中文也行），它本身就是用途标签；将来 ROS 话题名用 ID，所以 ID 建议英文小写（如 base / muzzle），安装细节写备注。"));
        host.appendChild(hint("端口留 auto = 由驱动按 UUID 或物理口自动找；已知端口可直接填（如 1-3.2.1）。"));
        host.appendChild(hint("注意：这里的 ID 是配置里的逻辑编号，不是 USB 口地址。IMU 换口、换插拔顺序都不该影响谁是谁；识别靠 UUID（没有 UUID 的型号才退回到按物理口记，日志会标注『弱身份』）。"));
        host.appendChild(hint("波特率只能选设备支持的档位，不可超过设备规格；换型号按其手册的档位表选。"));
        return;
      }

      var ci = U.el("div", "card");
      ci.appendChild(U.el("h4", null, "姿态（欧拉 °）"));
      ci.appendChild(kvRow("Roll", "imu_roll"));
      ci.appendChild(kvRow("Pitch", "imu_pitch"));
      ci.appendChild(kvRow("Yaw", "imu_yaw"));
      host.appendChild(ci);
      var c2 = U.el("div", "card");
      c2.appendChild(U.el("h4", null, "角速度（°/s）与加计（g）"));
      c2.appendChild(kvRow("Gyro X/Y/Z", "imu_gyr"));
      c2.appendChild(kvRow("Acc X/Y/Z", "imu_acc"));
      c2.appendChild(kvRow("|a|", "imu_amag"));
      host.appendChild(c2);
      var c3 = U.el("div", "card");
      c3.appendChild(U.el("h4", null, "质量位（main_status 解析）"));
      c3.appendChild(kvRow("ACC_SAT", "imu_accsat"));
      c3.appendChild(kvRow("GYR_SAT", "imu_gyrsat"));
      c3.appendChild(kvRow("STATIC", "imu_static"));
      c3.appendChild(kvRow("温度", "imu_temp"));
      host.appendChild(c3);
      var c4 = U.el("div", "card");
      c4.appendChild(U.el("h4", null, "设备与录制"));
      c4.appendChild(kvRow("型号 / UUID", "imu_id"));
      c4.appendChild(kvRow("板上速率", "imu_rate"));
      c4.appendChild(kvRow("录制", "imu_rec"));
      host.appendChild(c4);
      host.appendChild(hint("录制入口统一在左侧『录制』分区（选设备与参数），这里只显示状态，避免两处按钮打架。"));
      host.appendChild(hint("双路时间差：当前显示模拟值 0.21 ms；真机由 Jetson 端给出实测（M3 结论：电学偏差 ≤0.5 ms）。"));
      UI.updateLive();
      return;
    }

    title.textContent = "#" + m.id + " " + m.name;
    var tabs = ["状态", "控制", "设置", "安全", "标定", "原始"], bar = U.el("div", "tabs");
    tabs.forEach(function (t) {
      var b = U.el("button", t === UI.tab ? "active" : "", t);
      b.onclick = function () { UI.tab = t; UI.renderContext(); };
      bar.appendChild(b);
    });
    host.appendChild(bar);

    if (UI.tab === "状态") {
      var c1 = U.el("div", "card");
      var big = U.el("div", "big", "—"); big.id = "live_angle"; c1.appendChild(big);
      var sub = U.el("div", "hint", "—"); sub.id = "live_online"; c1.appendChild(sub);
      host.appendChild(c1);
      var k = U.el("div", "kv");
      [["协议", m.proto], ["减速比", "1 : " + m.gear], ["方向", m.dir > 0 ? "+1" : "−1"], ["备注", m.note || "—"]].forEach(function (p) {
        k.appendChild(U.el("div", "k", p[0])); k.appendChild(U.el("div", "v", p[1]));
      });
      host.appendChild(k);
      var k2 = U.el("div", "kv");
      [["固件角", "live_raw"], ["电流", "live_cur"], ["温度", "live_temp"], ["软限位", "live_lim"], ["告警", "live_alarm"]].forEach(function (p) {
        k2.appendChild(U.el("div", "k", p[0]));
        var v = U.el("div", "v", "—"); v.id = p[1]; k2.appendChild(v);
      });
      host.appendChild(k2);
      host.appendChild(hint("数值按界面刷新率更新；切页签可操作。"));
      UI.updateLive();
    }

    if (UI.tab === "控制") {
      store.cfg.ui = store.cfg.ui || {};
      var mode = store.cfg.ui.moveMode || "abs";
      var inp = U.el("input"); inp.type = "number"; inp.step = "1"; inp.value = U.fmt(m.angle(), 2);
      var targetRow = row("目标 °", inp);
      var modeSel = U.el("select");
      [["abs", "绝对位置（以设定零点为基准）"], ["rel", "相对位置（以当前位置为基准）"]].forEach(function (o) {
        var op = U.el("option", null, o[1]); op.value = o[0];
        if (mode === o[0]) op.selected = true; modeSel.appendChild(op);
      });
      var br = U.el("div", "btnrow");
      var go = U.el("button", "primary", mode === "rel" ? "相对移动" : "移动到该角度");
      function syncMode() {
        targetRow.firstChild.textContent = (mode === "rel") ? "增量 °" : "目标 °";
        go.textContent = (mode === "rel") ? "相对移动" : "移动到该角度";
        inp.step = (mode === "rel") ? "0.5" : "1";
      }
      modeSel.onchange = function () { mode = modeSel.value; store.cfg.ui.moveMode = mode; store.save(); syncMode(); };
      syncMode();
      go.onclick = function () {
        var v = parseFloat(inp.value);
        if (isNaN(v)) { log.warn("目标角度不是数字"); return; }
        if (mode === "rel") mock.moveBy(m.id, v); else mock.moveTo(m.id, v);
      };
      var st = U.el("button", "ghost", "停止"); st.onclick = function () { mock.stop(m.id); };
      var def = U.el("button", "ghost", "移动到默认位置"); def.onclick = function () { mock.goDefault(m.id); };
      var dis = U.el("button", "danger", "失能"); dis.onclick = function () { mock.disable(m.id); };
      br.appendChild(go); br.appendChild(st); br.appendChild(def); br.appendChild(dis);
      var card = U.el("div", "card");
      card.appendChild(U.el("h4", null, "位置控制"));
      card.appendChild(row("模式", modeSel));
      card.appendChild(targetRow);
      card.appendChild(br);
      card.appendChild(hint("点动用输入映射里的「点动+ / 点动−」键；按住连续、松开立即 stop-hold。"));
      card.appendChild(hint("绝对 = 直接走到这个角度；相对 = 在当前角度上加减（到限位会被夹住）。"));
      card.appendChild(hint("锁定中时，这里的运动指令会被拦截。"));
      if (readOnlyStackUI()) {
        card.appendChild(hint("当前是只读栈（写路径未开启）：这里的定位 / 停止 / 失能 / 点动都会在界面侧被拦下，不会发给控制器。"));
      }
      host.appendChild(card);
    }

    if (UI.tab === "设置") {
      var f = U.el("div", "form");
      function field(label, value, type, step) {
        var i = U.el("input");
        if (type) i.type = type;
        if (step) i.step = step;
        i.value = value == null ? "" : value;
        f.appendChild(row(label, i));
        return i;
      }
      var fId = field("ID", m.id, "number");
      var fName = field("名称", m.name);
      var fProto = U.el("select");
      ["V3", "V43", "V44"].forEach(function (p) { var o = U.el("option", null, p); o.value = p; if (m.proto === p) o.selected = true; fProto.appendChild(o); });
      f.appendChild(row("协议", fProto));
      var fGear = field("减速比", m.gear, "number", "1");
      var fDir = U.el("select");
      [[1, "+1"], [-1, "−1"]].forEach(function (d) { var o = U.el("option", null, d[1]); o.value = d[0]; if (m.dir === d[0]) o.selected = true; fDir.appendChild(o); });
      f.appendChild(row("方向", fDir));
      var fNote = field("备注", m.note || "");
      var fDef = field("默认位置 °", num2(m.defaultPosDeg), "number", "0.5");
      var apply = U.el("button", "primary", "应用设置");
      apply.onclick = function () {
        var newId = parseInt(fId.value, 10) || m.id;
        mock.applyMotorCfg(m.id, {
          name: fName.value.trim() || m.name, id: newId, proto: fProto.value,
          gear: Math.max(1, parseInt(fGear.value, 10) || 1),
          dir: parseInt(fDir.value, 10) === -1 ? -1 : 1,
          note: fNote.value.trim(),
          defaultPosDeg: parseFloat(fDef.value)
        });
        UI.sel = newId;
        store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); }); store.save();
        mock.start(store.cfg); UI.renderSidebar(); UI.renderContext();
      };
      var b = U.el("div", "btnrow"); b.appendChild(apply); f.appendChild(b);
      var card2 = U.el("div", "card");
      card2.appendChild(U.el("h4", null, "电机参数（型号 / ID / 减速比 / 方向 / 备注 都在这里）"));
      card2.appendChild(f);
      host.appendChild(card2);
      host.appendChild(hint("限位统一在『安全』页设置，这里不再重复。改完点『应用设置』会存到本机并同步控制器档案（真机在线时）；要给别人或换机器用，再点顶栏『导出』存成 json。"));
    }

    if (UI.tab === "安全") {
      var mn = U.el("input"); mn.type = "number"; mn.value = num2(m.limMinDeg);
      var mx = U.el("input"); mx.type = "number"; mx.value = num2(m.limMaxDeg);
      var ms = U.el("input"); ms.type = "number"; ms.placeholder = "留空 = 不检查"; ms.value = num2(m.limMaxSpd);
      var mi = U.el("input"); mi.type = "number"; mi.placeholder = "留空 = 不检查"; mi.value = num2(m.limMaxIq);
      var sv = U.el("button", "primary", "保存限位");
      sv.onclick = function () {
        if (mock.setLimits(m.id, parseFloat(mn.value), parseFloat(mx.value), ms.value, mi.value)) {
          UI.renderSidebar(); UI.renderContext();
        }
      };
      var card3 = U.el("div", "card");
      card3.appendChild(U.el("h4", null, "软件限位（发送前拦截 + 运行中监控）"));
      card3.appendChild(U.el("div", "hint", "整机只在这一处设限位；角度、速度、电流任一越限会先停止再报警，2° 回差解锁。"));
      card3.appendChild(row("最小 °", mn)); card3.appendChild(row("最大 °", mx));
      card3.appendChild(row("最大速度 °/s", ms)); card3.appendChild(row("最大电流 A", mi));
      var bb2 = U.el("div", "btnrow"); bb2.appendChild(sv); card3.appendChild(bb2);
      host.appendChild(card3);

      var card4 = U.el("div", "card");
      card4.appendChild(U.el("h4", null, "上电位置核对与显示校正"));
      card4.appendChild(U.el("div", "hint",
        "先把整臂人工摆到上电参考位，再点核对。核对用控制器档案（上电位置/一圈角度）与实机显示角算差：" +
        "差接近整数圈说明断电甩动丢了圈，可一键把显示坐标拨回。只改档案里的显示偏移，不写电机、不发运动。"));
      var restOut = U.el("div", "hint"); restOut.id = "restCheckResult"; restOut.textContent = "尚未核对";
      var restBtn = U.el("button", "ghost", "核对上电位置");
      restBtn.onclick = function () {
        UI.confirm("核对上电位置", "前提：整臂已人工摆到上电参考位。\n如果当前只是工作姿态，整数圈结果没有意义。", "继续核对").then(function (ok) {
          if (!ok) return;
          if (APP.real && APP.real.active && APP.real.link) {
            restOut.textContent = "核对中…";
            UI.restCheckReal(restOut);
            return;
          }
          var rs = mock.checkRest();
          restOut.innerHTML = "";
          if (!rs.length) { restOut.textContent = "没有可核对的 V4 上电位置档案"; return; }
          rs.forEach(function (r) {
            var line = U.el("div", null, r.text);
            line.style.color = (!r.ok || r.N !== 0 || r.stale) ? "#fbbf24" : "#8fd18f";
            restOut.appendChild(line);
          });
        });
      };
      var br = U.el("div", "btnrow"); br.appendChild(restBtn); card4.appendChild(br);
      card4.appendChild(restOut);
      host.appendChild(card4);
    }

    if (UI.tab === "标定") {
      var now = m.angle();
      var x = U.el("input"); x.type = "number"; x.value = "0"; x.step = "0.5";
      x.placeholder = "0";
      var z = U.el("button", "primary", "设为该角度");
      z.onclick = function () {
        var target = parseFloat(x.value);
        if (!isFinite(target)) { log.warn("标定角度不是数字"); return; }
        var cur = m.angle();
        var body = "将把 #" + m.id + " " + m.name + " 的当前位置（约 " + U.fmt(cur, 2) +
          "°）定义为 " + U.fmt(target, 2) + "°。\n" +
          "只更新控制器档案中的零点/偏移，不重写电机内部零位；限位、上电参考位、默认位置会同步平移。\n" +
          "确认当前电机处于你能接受的安全姿态，且标定后不会立即运动？";
        UI.confirm("标定当前位置", body, "确认标定", true).then(function (ok) {
          if (!ok) return;
          if (APP.real && APP.real.active) {
            z.disabled = true;
            var old = z.textContent; z.textContent = "标定中…";
            APP.real.setCalib(m.id, target).then(function (j) {
              if (!j || !j.ok) {
                log.error("标定失败：" + ((j && (j.error || j.msg)) || "控制器未确认"));
                return;
              }
              mock.applyCalibResult(m.id, j);
              log.ok("标定成功：#" + m.id + " 当前位置 = " + U.fmt(target, 2) + "°（档案已更新）");
              UI.renderContext();
            }).catch(function (e) {
              log.error("标定请求失败：" + e.message);
            }).finally(function () {
              z.disabled = false; z.textContent = old;
            });
          } else {
            if (mock.setZero(m.id, target)) UI.renderContext();
          }
        });
      };
      var c3 = U.el("div", "card");
      c3.appendChild(U.el("h4", null, "标定（把当前位置定义为所填角度）"));
      var calNow = U.el("div", "v", U.fmt(now, 2) + "°");
      calNow.id = "cal_now";
      c3.appendChild(row("当前读数 °", calNow));
      c3.appendChild(row("设为角度 °", x));
      var b3 = U.el("div", "btnrow"); b3.appendChild(z); c3.appendChild(b3);
      c3.appendChild(U.el("div", "hint", "填 0 就是设零；填其它角度就是偏移标定。只更新控制器档案，不重写电机内部零位；限位和参考位会同步平移。"));
      host.appendChild(c3);
      var c4 = U.el("div", "card");
      c4.appendChild(U.el("h4", null, "整机位置快照（顶栏三个按钮记录）"));
      c4.appendChild(kvRow("上电位置", "live_rest_snap"));
      c4.appendChild(kvRow("默认位置", "live_def_snap"));
      host.appendChild(c4);
      host.appendChild(hint("上电位置与默认位置都是『一组关节角』，一次记录整机；回默认位置按这组角一起下发。单台零点仍在这里设。"));
      UI.updateLive();
    }

    if (UI.tab === "原始") {
      var t = U.el("table", "grid");
      var th = U.el("thead"), tr = U.el("tr");
      ["时间", "CAN ID", "数据（模拟）"].forEach(function (h) { tr.appendChild(U.el("th", null, h)); });
      th.appendChild(tr); t.appendChild(th);
      var tb = U.el("tbody");
      for (var i = 0; i < 8; i++) {
        var r = U.el("tr");
        r.appendChild(U.el("td", null, U.now()));
        r.appendChild(U.el("td", null, "0x" + (0x140 + m.id).toString(16).toUpperCase()));
        var by = []; for (var kk = 0; kk < 8; kk++) by.push((Math.random() * 255) | 0);
        r.appendChild(U.el("td", null, U.hex(by)));
        tb.appendChild(r);
      }
      t.appendChild(tb);
      var c5 = U.el("div", "card"); c5.appendChild(U.el("h4", null, "最近帧（模拟）")); c5.appendChild(t);
      host.appendChild(c5);
    }
  };

  UI.updateLive = function () {
    function set(id, v) { var n = document.getElementById(id); if (n) n.textContent = v; }
    var m = (typeof UI.sel === "number") ? mock.find(UI.sel) : null;
    if (m) {
      /* 真机模式没有遥测时，不能把 Motor 默认的 0 当作真实角度显示。
         超过 2 s 无新帧统一显示“—”，避免用户误以为实机真的在 0°。 */
      var realMode = (store.cfg.mode === "real") && APP.real && APP.real.active;
      var fresh = !realMode || (APP.real.link && APP.real.lastTelemetryMs && (Date.now() - APP.real.lastTelemetryMs) < 2000);
      set("live_angle", fresh ? (U.fmt(m.angle(), 2) + "°") : "—");
      set("live_online", fresh ? (m.online ? "在线" : "离线") : "遥测断开");
      set("live_raw", fresh ? (U.fmt(m.raw, 2) + "°") : "—");
      set("live_cur", fresh ? (U.fmt(m.realCur != null ? m.realCur : m.current, 2) + " A") : "—");
      set("live_temp", fresh ? (U.fmt(m.temp, 1) + " ℃") : "—");
      set("live_lim", (m.limMinDeg == null ? "—" : U.fmt(m.limMinDeg, 2)) + " ~ " + (m.limMaxDeg == null ? "—" : U.fmt(m.limMaxDeg, 2)) + "°");
      var alarmText = fresh ? (m.alarm || "") : "";
      if (fresh && m.realErr) alarmText += (alarmText ? "；" : "") + "驱动器告警 0x" + Number(m.realErr).toString(16).toUpperCase().padStart(4, "0");
      set("live_alarm", fresh ? (alarmText || "无") : "—");
      set("live_rest", m.restDeg == null ? "未标定" : U.fmt(m.restDeg, 2) + "°（" + (m.restDegDate || "") + "）");
      set("live_def", m.defaultPosDeg == null ? "—" : U.fmt(m.defaultPosDeg, 2) + "°");
      set("cal_now", fresh ? (U.fmt(m.angle(), 2) + "°") : "—");
      var ps = mock.poses();
      set("live_rest_snap", mock.poseText(ps.rest));
      set("live_def_snap", mock.poseText(ps.def));
    } else if (typeof UI.sel === "string" && UI.sel.indexOf("imu:") === 0) {
      var im = mock.imus.filter(function (x) { return x.id === UI.sel.slice(4); })[0];
      if (!im) return;
      /* 真机模式：等第一条真数据；超过 2 s 没有新样本就显示“—”，
         避免把上一轮模拟值或掉线前的旧值当成实时值（用户 2026-11-11 要求）。 */
      var realMode = (store.cfg.mode === "real") && APP.real && APP.real.active;
      var fresh = !realMode || (im.realSeen && (Date.now() - im.lastRealMs) < 2000);
      var iv = function (v, d) { return fresh ? U.fmt(v, d) : "—"; };
      set("imu_roll", iv(im.roll, 2));
      set("imu_pitch", iv(im.pitch, 2));
      set("imu_yaw", iv(im.yaw, 2));
      set("imu_gyr", fresh ? (U.fmt(im.gx, 2) + " / " + U.fmt(im.gy, 2) + " / " + U.fmt(im.gz, 2)) : "—");
      set("imu_acc", fresh ? (U.fmt(im.ax, 3) + " / " + U.fmt(im.ay, 3) + " / " + U.fmt(im.az, 3)) : "—");
      set("imu_amag", fresh ? (U.fmt(Math.sqrt(im.ax * im.ax + im.ay * im.ay + im.az * im.az), 3) + " g") : "—");
      set("imu_accsat", fresh ? (im.accSat ? "是（饱和）" : "否") : "—");
      set("imu_gyrsat", fresh ? (im.gyrSat ? "是（饱和）" : "否") : "—");
      set("imu_static", fresh ? (im.isStatic ? "是（判静止）" : "否") : "—");
      set("imu_temp", fresh ? (U.fmt(im.temp, 1) + " ℃") : "—");
      set("imu_id", im.model + " / " + (im.realUuid || im.uuid));
      set("imu_rate", (im.realRateHz || im.rateHz || 1000) + " Hz（两路独立串口全速）");
      set("imu_rec", mock.rec.active ? ("录制中 " + mock.rec.tag) : ("未录制 · 会话 " + mock.rec.sessions.length + " 个"));
    }
    /* 基座编辑器里的实时读数：安装朝向生效后的姿态，与 IMU 原始读数并列，
       用户能一眼看出“翻转”是来自安装朝向还是来自 IMU 本身。 */
    var bLive = document.getElementById("base_live");
    if (bLive && APP.view3d && APP.view3d.baseState) {
      var bst = APP.view3d.baseState();
      var f1 = function (v) { return U.fmt(v, 1); };
      bLive.textContent = bst.imuEuler
        ? ("IMU 原始 R/P/Y：" + bst.imuEuler.map(f1).join(" / ") + "°　→　基座 R/P/Y：" + bst.euler.map(f1).join(" / ") + "°")
        : ("基座 R/P/Y：" + bst.euler.map(f1).join(" / ") + "°（未取 IMU 输入）");
    }
  };

  /* ================= 曲线（多个图表窗口，每个独立选变量） ================= */
  var charts = [], chartSeq = 0;
  var CHART_UNITS = [["mpos", "电机位置 °"], ["mvel", "电机速度 °/s"], ["mcur", "电机电流 A"], ["mtmp", "电机温度 ℃"], ["iatt", "IMU 姿态 °"], ["igyr", "IMU 角速度 °/s"]];
  var CHART_COLORS = ["#3ea6ff", "#3ecf8e", "#f5a524", "#c792ea", "#ff7b72", "#7ee787", "#79c0ff", "#ffa657"];

  /* 真机模式下、连接成功前，界面里的电机/IMU 仍是模拟值；如果照常采样，
     曲线就会先画一段虚拟正弦、连上真机后再一刀跳到真值（用户 2026-11-12 报的现象）。
     这里按“这一拍到底有没有真机数据”决定给值还是给 NaN：没有真数据就是断线，不画假点。 */
  function chartRealMode() {
    return (store.cfg.mode === "real") && !!(APP.real && APP.real.active);
  }
  function chartMotorFresh() {
    if (!chartRealMode()) return true;
    var t = APP.real.lastTelemetryMs;
    return !!(APP.real.link && t && (Date.now() - t) < 2000);
  }
  function chartImuFresh(im) {
    if (!chartRealMode()) return true;
    return !!(im.realSeen && im.lastRealMs && (Date.now() - im.lastRealMs) < 2000);
  }

  function chartChannels(item) {
    var unit = item.unit, out = [];
    if (unit === "mpos" || unit === "mvel" || unit === "mcur" || unit === "mtmp") {
      mock.motors.forEach(function (m) {
        out.push({
          id: unit + ":" + m.id, label: "#" + m.id + " " + m.name,
          get: function () {
            if (!chartMotorFresh()) return NaN;
            return unit === "mpos" ? m.angle() : (unit === "mvel" ? m.velDps : (unit === "mcur" ? m.current : m.temp));
          }
        });
      });
    } else {
      /* iatt = 姿态角(roll/pitch/yaw)；igyr = 角速度(gx/gy/gz)。
         igyr 以前错取 roll/pitch/yaw（画出来是姿态），2026-11-11 修。 */
      var src = unit === "igyr" ? ["gx", "gy", "gz"] : ["roll", "pitch", "yaw"];
      ["roll", "pitch", "yaw"].forEach(function (ax, idx) {
        mock.imus.forEach(function (im) {
          out.push({
            id: unit + ":" + im.id + ":" + ax, label: (im.role || im.id) + "." + ax,
            get: function () { return chartImuFresh(im) ? im[src[idx]] : NaN; }
          });
        });
      });
    }
    return out;
  }

  function makeChart(unit) {
    /* max=900 是 45 s@20Hz 的历史深度；默认视野只显示其中 1/3（约 15 s），
       滚轮可缩放看全量。2026-11-20 用户反馈"控制时曲线看起来反应慢"：
       实测数据侧是 25 Hz / 40 ms 更新，慢的观感来自 45 s 窗口把一次点动
       压成一条占宽 1/45 的小台阶。窗口缩短后同样的动作占比放大 3 倍。 */
    var item = { id: ++chartSeq, unit: unit || "mpos", sel: {}, buf: {}, t: [], max: 900,
                 zoom: 0.33, canvas: null, ctx: null };
    chartChannels(item).slice(0, 4).forEach(function (ch) { item.sel[ch.id] = true; });
    return item;
  }

  function chartPush(item) {
    if (item.paused) return;
    /* 每个图表只有一条时间轴 item.t，所有已选通道按同一下标对齐。
       中途勾选的通道用 NaN 补齐它勾选之前的时刻，只在右端开始画；
       这样新曲线不会被当成从左边老时刻开始。 */
    item.t = item.t || [];
    item.t.push(Date.now() / 1000);
    if (item.t.length > item.max) item.t.shift();
    chartChannels(item).forEach(function (ch) {
      if (!item.sel[ch.id]) return;
      var b = item.buf[ch.id] = item.buf[ch.id] || [];
      while (b.length < item.t.length - 1) b.push(NaN);
      b.push(ch.get());
      if (b.length > item.max) b.shift();
    });
  }

  function chartWindow(item) {
    var len = item.t ? item.t.length : 0;
    Object.keys(item.buf).forEach(function (k) { if (!item.t || !item.t.length) len = Math.max(len, item.buf[k].length); });
    if (!len) return { len: 0, start: 0, end: 0, n: 0 };
    var n = Math.max(10, Math.round(len * (item.zoom || 1)));
    if (n > len) n = len;
    var end = len - 1 - (item.offset || 0);
    if (end > len - 1) end = len - 1;
    if (end < 0) end = 0;
    var start = end - n + 1;
    if (start < 0) { start = 0; n = end - start + 1; }
    return { len: len, start: start, end: end, n: Math.max(1, n) };
  }

  function chartDraw(item) {
    var cv = item.canvas, c = item.ctx;
    if (!cv || !c || !cv.clientWidth) return;
    var w = cv.clientWidth, h = cv.clientHeight;
    c.clearRect(0, 0, w, h);
    var pad = { l: 48, r: 10, t: 12, b: 24 };
    var iw = Math.max(10, w - pad.l - pad.r), ih = Math.max(10, h - pad.t - pad.b);
    var win = chartWindow(item);
    var keys = Object.keys(item.buf);
    var min = Infinity, max = -Infinity;
    keys.forEach(function (k) {
      var d = item.buf[k];
      for (var i = win.start; i <= win.end && i < d.length; i++) {
        if (!isFinite(d[i])) continue;
        if (d[i] < min) min = d[i];
        if (d[i] > max) max = d[i];
      }
    });
    if (!isFinite(min)) { min = -180; max = 180; }
    if (max - min < 1e-6) { min -= 1; max += 1; }
    var sp = max - min; min -= sp * 0.08; max += sp * 0.08;
    c.fillStyle = "#8b98a8"; c.font = "11px Consolas,monospace"; c.lineWidth = 1;
    for (var g = 0; g <= 4; g++) {
      var y = pad.t + ih * g / 4;
      c.strokeStyle = "#232a33";
      c.beginPath(); c.moveTo(pad.l, y); c.lineTo(pad.l + iw, y); c.stroke();
      c.fillStyle = "#8b98a8";
      c.fillText(U.fmt(max - (max - min) * g / 4, 1), 4, y + 4);
    }
    var hz = 1000 / Math.max(50, Number(store.cfg.rates.uiPushMs) || 50);
    var count = win.n || 1;
    var t0 = (item.t && item.t[win.start] != null) ? item.t[win.start] : 0;
    var t1 = (item.t && item.t[win.end] != null) ? item.t[win.end] : 0;
    var useT = !!(item.t && t1 > t0);
    var spanT = useT ? (t1 - t0) : 0;
    c.textAlign = "center";
    for (var tx = 0; tx <= 4; tx++) {
      var tt = useT ? (t0 + spanT * tx / 4) : 0;
      var xx = useT ? (pad.l + iw * tx / 4) : (pad.l + iw * tx / 4);
      c.strokeStyle = "#1b232c";
      c.beginPath(); c.moveTo(xx, pad.t); c.lineTo(xx, pad.t + ih); c.stroke();
      var sec;
      if (useT) sec = tt - t1;
      else { var idx = win.start + Math.round((count - 1) * tx / 4); sec = (idx - (win.len - 1)) / hz; }
      c.fillStyle = "#8b98a8";
      c.fillText((Math.abs(sec) < 0.05 ? "0.0" : U.fmt(sec, 1)) + "s", xx, pad.t + ih + 13);
    }
    c.textAlign = "start";
    var labelMap = {};
    chartChannels(item).forEach(function (ch) { labelMap[ch.id] = ch.label; });
    keys.forEach(function (k, i) {
      var d = item.buf[k];
      if (!d || count < 2) return;
      c.strokeStyle = CHART_COLORS[i % CHART_COLORS.length];
      c.lineWidth = 1.3;
      c.beginPath();
      var began = false;
      for (var j = win.start; j <= win.end && j < d.length; j++) {
        if (!isFinite(d[j])) { began = false; continue; }
        var x = useT ? (pad.l + iw * (item.t[j] - t0) / spanT)
                     : (pad.l + iw * (j - win.start) / (count - 1));
        var yy = pad.t + ih * (1 - (d[j] - min) / (max - min));
        if (!began) { c.moveTo(x, yy); began = true; } else c.lineTo(x, yy);
      }
      c.stroke();
    });
    var lx = pad.l + 4;
    keys.forEach(function (k, i) {
      var label = labelMap[k] || k;
      c.fillStyle = CHART_COLORS[i % CHART_COLORS.length];
      c.fillRect(lx, 0, 8, 8);
      c.fillStyle = "#aeb9c7";
      c.fillText(label, lx + 11, 9);
      lx += c.measureText(label).width + 26;
    });
    if (!keys.length) { c.fillStyle = "#8b98a8"; c.fillText("勾选要画的数据", pad.l + 8, pad.t + 22); }
    if (item.paused) {
      c.fillStyle = "#f5a524"; c.font = "12px Consolas,monospace";
      c.fillText("已暂停（可缩放/拖动查看）", pad.l + 8, pad.t + ih - 6);
    }
  }

  function chartBind(item) {
    var cv = item.canvas;
    cv.addEventListener("wheel", function (ev) {
      ev.preventDefault();
      var win = chartWindow(item);
      var factor = ev.deltaY > 0 ? 1.2 : 1 / 1.2;
      var zoom = U.clamp((item.zoom || 1) * factor, 0.02, 1);
      var oldN = win.n || 1;
      var newN = Math.max(10, Math.round(win.len * zoom));
      var ratio = (ev.offsetX - 48) / Math.max(1, (cv.clientWidth - 58));
      var keep = win.start + Math.round((oldN - 1) * U.clamp(ratio, 0, 1));
      var newStart = keep - Math.round((newN - 1) * U.clamp(ratio, 0, 1));
      item.zoom = zoom;
      item.offset = U.clamp(win.len - 1 - (newStart + newN - 1), 0, Math.max(0, win.len - 1));
      chartDraw(item);
    }, { passive: false });
    var drag = null;
    cv.addEventListener("pointerdown", function (ev) {
      drag = { x: ev.clientX, offset: item.offset || 0, win: chartWindow(item) };
      try { cv.setPointerCapture(ev.pointerId); } catch (e) {}
      cv.style.cursor = "grabbing";
    });
    cv.addEventListener("pointermove", function (ev) {
      if (!drag) return;
      var pxPerSample = (cv.clientWidth - 58) / Math.max(1, drag.win.n - 1);
      var dSamples = Math.round((ev.clientX - drag.x) / pxPerSample);
      item.offset = U.clamp(drag.offset + dSamples, 0, Math.max(0, drag.win.len - 1));
      chartDraw(item);
    });
    cv.addEventListener("pointerup", function () { drag = null; cv.style.cursor = "grab"; });
    cv.style.cursor = "grab";
  }

  function chartResizeAll() {
    var dpr = window.devicePixelRatio || 1;
    charts.forEach(function (item) {
      if (!item.canvas) return;
      var r = item.canvas.getBoundingClientRect();
      item.canvas.width = Math.max(10, Math.floor(r.width * dpr));
      item.canvas.height = Math.max(10, Math.floor(r.height * dpr));
      item.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      chartDraw(item);
    });
  }

  function renderCharts() {
    var host = U.$("#chartList");
    if (!host) return;
    host.innerHTML = "";
    charts.forEach(function (item) {
      var card = U.el("div", "chart-card");
      var head = U.el("div", "chart-head");
      var sel = U.el("select");
      CHART_UNITS.forEach(function (u) {
        var o = U.el("option", null, u[1]); o.value = u[0];
        if (item.unit === u[0]) o.selected = true;
        sel.appendChild(o);
      });
      sel.onchange = function () {
        item.unit = sel.value; item.sel = {}; item.buf = {};
        chartChannels(item).slice(0, 4).forEach(function (ch) { item.sel[ch.id] = true; });
        renderCharts();
      };
      head.appendChild(sel);
      item.paused = item.paused || false;
      item.zoom = item.zoom || 1;
      item.offset = item.offset || 0;
      var pauseBtn = U.el("button", "ghost", item.paused ? "▶ 继续" : "⏸ 暂停");
      pauseBtn.title = "暂停/继续刷新；暂停后可滚轮缩放、拖动平移";
      pauseBtn.onclick = function () {
        item.paused = !item.paused;
        pauseBtn.textContent = item.paused ? "▶ 继续" : "⏸ 暂停";
        chartDraw(item);
      };
      head.appendChild(pauseBtn);
      var resetBtn = U.el("button", "ghost", "复位视图");
      resetBtn.title = "回到跟随最新数据";
      resetBtn.onclick = function () { item.zoom = 1; item.offset = 0; chartDraw(item); };
      head.appendChild(resetBtn);
      chartChannels(item).forEach(function (ch) {
        var lab = U.el("label", "chk" + (item.sel[ch.id] ? " on" : ""));
        var cb = U.el("input"); cb.type = "checkbox"; cb.checked = !!item.sel[ch.id];
        cb.onchange = function () {
          if (cb.checked) item.sel[ch.id] = true;
          else { delete item.sel[ch.id]; delete item.buf[ch.id]; }
          lab.classList.toggle("on", cb.checked);
          chartDraw(item);
        };
        lab.appendChild(cb); lab.appendChild(document.createTextNode(ch.label));
        head.appendChild(lab);
      });
      head.appendChild(U.el("span", "grow"));
      var x = U.el("button", "x", "×");
      x.title = "关闭这个图表";
      x.onclick = function () {
        charts = charts.filter(function (it) { return it.id !== item.id; });
        if (!charts.length) charts.push(makeChart("mpos"));
        renderCharts();
      };
      head.appendChild(x);
      var cv = U.el("canvas");
      card.appendChild(head); card.appendChild(cv);
      host.appendChild(card);
      item.canvas = cv; item.ctx = cv.getContext("2d"); chartBind(item);
    });
    setTimeout(chartResizeAll, 30);
  }

  /* 真机样本只更新 motor 当前值；曲线由 ui-tick 统一采样，避免各通道时间轴错位。 */
  UI.pushRealSample = function (obj) {
    void obj;
  };

  /* 真机 IMU 样本只更新 mock.imus 当前值；曲线由 ui-tick 统一采样。 */
  UI.pushRealImu = function (obj) {
    void obj;
  };

  UI.chart = {
    resize: chartResizeAll,
    push: function () { charts.forEach(chartPush); },
    draw: function () { charts.forEach(chartDraw); },
    /* 数据源切换（真机↔虚拟、连接/断开）时清空历史：
       旧曲线属于另一个来源，留着会和真数据接成一刀跳变。 */
    clear: function () {
      charts.forEach(function (it) { it.t = []; it.buf = {}; });
      charts.forEach(chartDraw);
    }
  };
  UI.renderCharts = renderCharts;
  UI.getCharts = function () { return charts; };
  UI.renderChartCtl = renderCharts;
  UI.addChart = function () {
    var last = charts[charts.length - 1];
    charts.push(makeChart(last ? last.unit : "mpos"));
    renderCharts();
    log.info("已添加一个图表窗口（共 " + charts.length + " 个）");
  };

  /* ================= 日志 ================= */
  function levelOk(level) {
    var f = U.$("#logLevel").value;
    if (f === "all") return true;
    if (f === "tx") return level === "tx";
    return level === f;
  }
  function logLine(it) {
    var d = U.el("div", "log-line " + it.level);
    d.appendChild(U.el("span", "t", it.t));
    d.appendChild(document.createTextNode(it.text));
    return d;
  }
  UI.renderLogAll = function () {
    var host = U.$("#logList"); host.innerHTML = "";
    var kw = (U.$("#logFilter").value || "").toLowerCase();
    log.items.forEach(function (it) {
      if (!levelOk(it.level)) return;
      if (kw && it.text.toLowerCase().indexOf(kw) < 0) return;
      host.appendChild(logLine(it));
    });
    host.scrollTop = host.scrollHeight;
  };
  UI.appendLog = function (it) {
    if (!levelOk(it.level)) return;
    var kw = (U.$("#logFilter").value || "").toLowerCase();
    if (kw && it.text.toLowerCase().indexOf(kw) < 0) return;
    var host = U.$("#logList");
    host.appendChild(logLine(it));
    while (host.childNodes.length > 800) host.removeChild(host.firstChild);
    host.scrollTop = host.scrollHeight;
  };

  /* ================= 启动 ================= */
  function seedChart() {
    charts.forEach(function (item) {
      if (item.unit !== "mpos") return;
      /* 真机模式不能用虚拟正弦垫底：那一段假历史会被当成真机数据画出来（用户 2026-11-12 报的现象）。
         虚拟模式仍保留垫底，但必须连时间戳一起垫——过去只塞数值不塞 item.t，
         缓冲区比时间轴多 300 点，曲线画的是 15 秒前的老值、时间标签却按新样本走。 */
      if (chartRealMode()) return;
      var now = Date.now() / 1000;
      for (var k = 0; k < 300; k++) {
        var ts = now - (300 - k) * 0.05;
        var t = ts - mock.t0 / 1000;
        item.t.push(ts);
        mock.motors.forEach(function (m) {
          var key = "mpos:" + m.id;
          if (!item.sel[key]) return;
          var lo = m.limMinDeg == null ? -30 : m.limMinDeg;
          var hi = m.limMaxDeg == null ? 30 : m.limMaxDeg;
          var v = lo + (hi - lo) / 2 + Math.sin(t * 0.5 + m.basePhase) * m.gain;
          var b = item.buf[key] = item.buf[key] || [];
          b.push(v); if (b.length > item.max) b.shift();
        });
      }
      while (item.t.length > item.max) item.t.shift();
    });
  }


  UI.limitModalId = null;
  UI._limitBannerTimer = null;
  UI._bannerSafety = false;
  UI.showLimitBanner = function (text, sticky) {
    var el = U.$("#limitBanner");
    if (!el) return;
    UI._bannerSafety = false;
    el.textContent = text || "";
    el.classList.remove("hidden");
    clearTimeout(UI._limitBannerTimer);
    if (!sticky) UI._limitBannerTimer = setTimeout(function () { UI.hideLimitBanner(); }, 5000);
  };
  /* 失能未确认的横幅必须一直留着，直到用户自己点掉；不能被 5 s 定时器或限幅解除顺手隐藏。 */
  UI.showSafetyBanner = function (text) {
    UI.showLimitBanner(text || "", true);
    UI._bannerSafety = true;
  };
  UI.hideLimitBanner = function () {
    var el = U.$("#limitBanner");
    if (el) el.classList.add("hidden");
  };
  /* 报警横幅只做“已读/消音”，不解除限幅锁存；真正的解锁仍是角度回到限幅内 2°。
     旧版横幅没有关闭入口，越限状态又必须保留，导致用户只能一直看着它。 */
  UI.dismissLimitBanner = function () {
    UI.hideLimitBanner();
    if (UI._bannerSafety) {
      UI._bannerSafety = false;
      log.warn("警告已收起；失能仍未确认，请立即锁定并检查控制器");
      return;
    }
    log.info("限幅横幅已收起；限幅锁存仍在，角度回到限幅内后会自动解除");
  };
  /* 整臂锁定（控制器档位 6）：全失联保护。与顶栏「锁定」是两件事——顶栏那个是浏览器
     本地的急停锁存，这个锁在控制器里，锁定期间所有运动指令都会被拒；界面必须常驻显示，
     并且只有控制器真的回到手动档才消失（不做“已读可关闭”，否则用户会以为已经没事）。 */
  UI.syncLockBanner = function (st) {
    var el = U.$("#lockBanner"), tx = U.$("#lockBannerText");
    if (!el || !tx) return;
    /* 掉电确认门开着时，确认框已经把「整臂被锁、先摆回上电位置再确认」说全了，
       再挂这条红条就是同一件事说两遍（用户 2026-11-12 明确要求去掉）。确认框收起后
       若整臂仍锁定，下一帧 lock-state 会把红条重新显示出来，不会丢提示。 */
    if (UI._gateDialogOpen) {
      el.classList.add("hidden");
      return;
    }
    var mode = st ? Number(st.mode) : 1;
    if (mode !== 6) {
      el.classList.add("hidden");
      UI._lockState = null;
      return;
    }
    var ids = (st.online_ids || []).map(function (x) { return "#" + x; }).join(" ");
    /* 只读栈（mode=6 + lock_reason=3）：这是当前配置，不是故障，写路径没开，
       「复位整臂锁定」永远不可能成功——别再给用户一个必然失败的按钮。
       安全闩锁（mode=6 + lock_reason=4）是写路径下的真故障，必须保留复位按钮：
       旧版只认 lock_reason=3，会把真闩锁也当成只读栈，按钮被藏、掉电门也不同步。 */
    var readOnly = Number(st.mode) === 6 && Number(st.lock_reason) === 3;
    var safetyLatch = Number(st.mode) === 6 && Number(st.lock_reason) === 4;
    var why = Number(st.lock_reason) === 1
      ? "全部电机曾同时掉线超过 2 秒（换电池、断电或总线断开都会触发）"
      : (safetyLatch
        ? "安全层已闩锁（通信静默或连续无回复），写路径已开启，可人工复位"
        : "安全保护已触发");
    var text = readOnly
      ? "ℹ 只读栈：运动已禁用（写路径未开启，不是故障，无需复位）。"
        + (ids ? "当前在线 " + ids : "当前没有电机在线，请先确认供电与接线")
      : "⛔ 整臂锁定：" + why + "。复位前所有运动指令都会被拒。"
        + (ids ? "当前在线 " + ids : "当前没有电机在线，请先确认供电与接线");
    var btn = U.$("#btnResetLock");
    if (btn) btn.classList.toggle("hidden", readOnly);
    if (tx.textContent !== text) tx.textContent = text;
    el.classList.remove("hidden");
    UI._lockState = st;
  };
  UI.resetArmLock = function () {
    /* 只有只读栈（mode=6 + lock_reason=3）才提前返回；安全闩锁（reason=4）
       必须继续走复位流程，否则界面给了按钮却没人去清闩锁。 */
    if (UI._lockState && Number(UI._lockState.mode) === 6
        && Number(UI._lockState.lock_reason) === 3) {
      log.info("只读栈：运动已禁用（写路径未开启），无需复位整臂锁定");
      return;
    }
    if (!APP.real || !APP.real.active) {
      log.warn("真机未连接，无法复位整臂锁定");
      return;
    }
    UI.confirm("复位整臂锁定",
      "复位只清掉控制器里的软件锁：不会让电机重新上力，也不会移动任何关节。\n\n"
      + "复位前确认：四台电机都已重新上电并在线，臂旁边没有人在操作。\n\n确认复位？",
      "复位").then(function (ok) {
        if (!ok) return;
        log.warn("整臂锁定：正在请求复位…");
        APP.real.resetSafety().then(function (j) {
          if (j && j.ok) {
            log.ok("整臂锁定已复位：" + (j.msg || "控制器已回到手动档"));
            UI.syncLockBanner({ mode: 1 });
          } else {
            log.error("整臂锁定复位失败：" + ((j && (j.error || j.msg)) || "控制器没有答应"));
          }
        }).catch(function (e) {
          log.error("整臂锁定复位请求失败：" + e.message);
        });
      });
  };
  UI.syncAlarmBadge = function () {
    var al = U.$("#alarmBadge");
    if (!al) return;
    var n = APP.limit ? APP.limit.activeCount() : 0;
    if (n > 0) {
      al.className = "badge warn";
      al.textContent = "限位告警 " + n;
      al.classList.remove("hidden");
    } else if (mock.estop) {
      al.className = "badge warn";
      al.textContent = "已锁定";
      al.classList.remove("hidden");
    } else {
      al.classList.add("hidden");
    }
  };
  UI.showLimitAlarm = function (d) {
    UI.limitModalId = d.motor_id;
    var t = U.$("#limitModalTitle"), msg = U.$("#limitModalMsg"), mask = U.$("#limitModalMask");
    if (t) t.textContent = "⛔ 限幅越限报警（" + (d.name || ("#" + d.motor_id)) + "）";
    if (msg) msg.textContent = (d.text || d.detail || "限幅越限") +
      "\n\n请选择恢复方式：\n· 🛑 失能本台：该电机失去输出力，关节可能因重力下落\n· 🏠 回默认位置：按末端→基座依次回默认位置；未设默认位置的电机停止保持\n· 关闭：保持停止与越限锁定（回到限幅内自动解锁）";
    if (mask) mask.classList.remove("hidden");
    UI.showLimitBanner(d.text || ("⛔ 限幅越限：" + (d.name || "")), false);
    UI.syncAlarmBadge();
  };
  UI.closeLimitModal = function () {
    var mask = U.$("#limitModalMask");
    if (mask) mask.classList.add("hidden");
  };


  /* 统一的居中确认框。不要再用浏览器 window.confirm：在 Edge 应用窗口里
     它像网页调试弹窗，和界面本身的安全弹窗不是一套。 */
  UI.confirm = function (title, message, okLabel, danger) {
    return new Promise(function (resolve) {
      var mask = U.$("#confirmModalMask");
      var t = U.$("#confirmModalTitle"), msg = U.$("#confirmModalMsg");
      var ok = U.$("#btnConfirmOk"), cancel = U.$("#btnConfirmCancel");
      if (!mask || !ok || !cancel) { resolve(window.confirm(message)); return; }
      if (t) t.textContent = title || "确认";
      if (msg) msg.textContent = message || "";
      ok.textContent = okLabel || "确定";
      ok.className = danger === false ? "warn" : "danger";
      mask.classList.remove("hidden");
      function close(v) {
        mask.classList.add("hidden");
        ok.onclick = null; cancel.onclick = null; mask.onclick = null;
        document.removeEventListener("keydown", onKey);
        UI._confirmClose = null;
        resolve(!!v);
      }
      /* 另一路确认成功时要能把框收起来（见 UI.confirmClose），所以把 close 挂到 UI 上。 */
      UI._confirmClose = close;
      function onKey(ev) {
        if (ev.key === "Escape") close(false);
        else if (ev.key === "Enter") close(true);
      }
      ok.onclick = function () { close(true); };
      cancel.onclick = function () { close(false); };
      mask.onclick = function (ev) { if (ev.target === mask) close(false); };
      document.addEventListener("keydown", onKey);
      setTimeout(function () { cancel.focus(); }, 0);
    });
  };

  /* 程序化收起确认框（Jetson 屏幕/手柄已确认时用），等同用户按取消；状态由事件总线同步。 */
  UI.confirmClose = function () { if (UI._confirmClose) UI._confirmClose(false); };

  UI.flashStopDisable = function (source) {
    var b = U.$("#btnStopDisable");
    if (!b) return;
    b.classList.add("latched");
    b.textContent = "失能已下发（" + (source || "输入") + "）";
    clearTimeout(UI._disTimer);
    UI._disTimer = setTimeout(function () {
      b.classList.remove("latched");
      b.textContent = "停止（失能）";
    }, 3000);
  };

  /* 真机核对上电位置：逐台 POST /rest/fix(apply=false)，判定全部在 Jetson 侧用控制器档案做。
     绿=与档案一致；黄=整数圈偏差（给「修正本台」）或非整圈；灰=控制器缺档案。 */
  UI.restCheckReal = function (out) {
    var list = mock.motors.filter(function (m) { return m.proto !== "V3"; });
    out.innerHTML = "";
    if (!list.length) { out.textContent = "没有可核对的电机档案"; return Promise.resolve(); }
    var rows = [], chain = Promise.resolve();
    list.forEach(function (m) {
      chain = chain.then(function () {
        return APP.real.restFix(m.id, false).then(function (r) {
          rows.push({ m: m, r: r || {} });
        }).catch(function (e) { rows.push({ m: m, r: { ok: false, error: e.message } }); });
      });
    });
    out.textContent = "核对中…";
    return chain.then(function () {
      out.innerHTML = "";
      var fixable = 0;
      rows.forEach(function (it) {
        var m = it.m, r = it.r, txt, color = "#9ca3af";
        var box = U.el("div");
        box.style.display = "flex"; box.style.alignItems = "center"; box.style.gap = "10px";
        var span = U.el("span");
        if (!r.ok) {
          txt = "#" + m.id + " " + m.name + "：" + (r.error || "核对失败"); color = "#f87171";
        } else if (r.status === "ok") {
          txt = "#" + m.id + " " + m.name + "：正常（差 " + U.fmt(r.short, 2) + "°，上电位置 " +
            U.fmt(r.rest, 2) + "°）";
          color = "#8fd18f";
        } else if (r.status === "fix") {
          var nearHome = (r.default != null && Math.abs(r.display - r.default) <= 3.0);
          if (nearHome) {
            /* 防呆：臂停在默认位置时「差一整圈」与「丢了圈」在数值上无法区分。
               2026-11-12 实况：#2 停在家位 83.02、参考位 93.76，差 10.73° 会被误判成少 1 圈。 */
            txt = "#" + m.id + " " + m.name + "：差 " + U.fmt(r.short, 2) + "°（接近整数圈），但当前姿态" +
              "就在默认位置 " + U.fmt(r.default, 2) + "° 附近——先摆到上电参考位再核对";
            color = "#fbbf24"; r.nearHome = true;
          } else {
            txt = "#" + m.id + " " + m.name + "：疑似" + (r.turns > 0 ? "少" : "多") + " " +
              Math.abs(r.turns) + " 圈（差 " + U.fmt(r.short, 2) + "°，残差 " + U.fmt(r.residual, 2) + "°）";
            color = "#fbbf24"; fixable++;
          }
        } else if (r.status === "not_integer") {
          txt = "#" + m.id + " " + m.name + "：差 " + U.fmt(r.short, 2) + "°（非整圈，残差 " +
            U.fmt(r.residual, 2) + "°）；可能不在上电参考位或档案过期";
          color = "#fbbf24";
        } else if (r.status === "no_archive") {
          txt = "#" + m.id + " " + m.name + "：控制器没有这台的档案（确认在参考位后点顶栏「记录上电位置」补）";
        } else {
          txt = "#" + m.id + " " + m.name + "：无法核对（" + (r.status || "未知") + "）";
        }
        span.textContent = txt; span.style.color = color;
        box.appendChild(span);
        if (r.ok && r.status === "fix" && !r.nearHome) {
          var b = U.el("button", "warn", "修正本台");
          b.onclick = function () { UI.restFixOne(m, r, out); };
          box.appendChild(b);
        }
        out.appendChild(box);
      });
      if (fixable) log.warn("上电位置核对：" + fixable + " 台疑似丢圈；确认臂在参考位后可逐台修正");
      else log.info("上电位置核对完成");
    });
  };

  UI.restFixOne = function (m, r, out) {
    var msg = "#" + m.id + " " + m.name + " 的显示角比上电位置" + (r.turns > 0 ? "少" : "多") + " " +
      Math.abs(r.turns) + " 圈：" + U.fmt(r.short, 2) + "°。\n" +
      "修正会把档案里的显示偏移从 " + U.fmt(r.e4, 2) + "° 改成 " + U.fmt(r.new_e4, 2) + "°；" +
      "不改限位、不写电机、不发运动。\n确认整臂确实在上电参考位？";
    UI.confirm("修正显示偏移", msg, "修正").then(function (ok) {
      if (!ok) return;
      return APP.real.restFix(m.id, true).then(function (res) {
        if (!res || !res.ok) {
          log.error("修正失败：" + ((res && (res.error || res.msg)) || "控制器未确认"));
          return;
        }
        log.ok("已修正 #" + m.id + " " + m.name + " 的显示偏移：" + U.fmt(res.e4, 2) + " → " +
          U.fmt(res.new_e4, 2) + "°；显示应回到 " + U.fmt(r.rest, 2) + "°");
        return UI.restCheckReal(out);
      }).catch(function (e) { log.error("修正失败：" + e.message); });
    });
  };

  /* ---------- 断电丢圈 ----------
     2026-11-12 起「断电丢圈」和「掉电强制确认」合并成一条门（见下面的 UI.onRestGate）：
     确认统一写 ctl 的 restConfirm → Jetson 本地 GetRegistry → rest_check → SetRegistry → /safety_reset。
     浏览器不再自己写 E4，避免两个写者同时改档案；原来的 onBusLost 弹框路径已删除。
     UI.autoRestCheck 仍保留：安全页「核对上电位置」按钮，以及 Jetson 没在跑时由界面兜底。 */

  /* 用户已确认「整臂在上电参考位」，所以这里不再用近默认位置防呆：
     物理姿态由人确认，数值上「差一整圈」就该按丢圈处理。 */
  UI.autoRestCheck = function () {
    /* 两段式：先全部只读核对，再决定要不要写。
       只要有一台「非整圈」（说明整臂根本不在参考位），就一台都不改；
       没有任何一台能「ok」确认姿态时，也拒绝自动修正——否则会把工作姿态当参考位。 */
    var list = mock.motors.filter(function (m) { return m.proto !== "V3"; });
    var results = [];
    var chain = Promise.resolve();
    list.forEach(function (m) {
      chain = chain.then(function () {
        return APP.real.restFix(m.id, false).then(function (r) {
          results.push({ m: m, r: r || { ok: false, error: "无法核对" } });
        }).catch(function (e) {
          results.push({ m: m, r: { ok: false, error: e.message } });
        });
      });
    });
    return chain.then(function () {
      var bad = results.filter(function (x) {
        var s = x.r && x.r.status;
        return s === "not_integer" || s === "bad_turn";
      });
      var normal = results.filter(function (x) { return x.r && x.r.status === "ok"; }).length;
      var fixes = results.filter(function (x) { return x.r && x.r.status === "fix"; });
      if (bad.length) {
        log.error("整臂不在上电参考位，未做任何修正：" + bad.map(function (x) {
          return "#" + x.m.id + " 差 " + U.fmt(x.r.short, 2) + "°（非整圈）";
        }).join("；") + "——请把各轴摆到参考位后重新核对");
        return { ok: false };
      }
      if (!normal && fixes.length) {
        log.error("没有任何一台能确认已在参考位（全部差整圈），拒绝自动修正——请先摆好再核对");
        return { ok: false };
      }
      var seq = Promise.resolve(), fixed = 0;
      fixes.forEach(function (x) {
        seq = seq.then(function () {
          var r = x.r;
          return APP.real.restFix(r.motor_id, true).then(function (res) {
            if (!res || !res.ok) {
              log.warn("#" + x.m.id + " 修正未被确认：" + (res && res.error || ""));
              return;
            }
            fixed++;
            log.ok("#" + x.m.id + " " + x.m.name + "：检测到差 " + U.fmt(r.short, 2) + "°（" +
              Math.abs(r.turns) + " 圈），已自动修正显示偏移 " + U.fmt(res.e4, 2) + " → " +
              U.fmt(res.new_e4, 2) + "°，显示回到 " + U.fmt(r.rest, 2) + "°");
          });
        });
      });
      return seq.then(function () {
        log.info("断电丢圈核对完成：" + normal + " 台正常、" + fixed + " 台已自动修正" +
          (fixes.length > fixed ? "；" + (fixes.length - fixed) + " 台修正未确认" : ""));
        return { ok: true };
      });
    });
  };

  /* ---------- 掉电强制确认门（单台/部分掉线 与 整臂掉电共用同一条） ---------- */
  /* 2026-11-20：确认动作改走新栈网关 0x0F（上电参考位核对），不再依赖 Jetson 8899。
     旧链路是「界面写 8899 restConfirm → gamepad_node 消费 → 广播 rest_ok」；新栈没有
     gamepad_node（input-map-sync/gamepad 都已停），8899 不通时确认永远发不出去，
     确认门关不掉又拦着所有运动——比"没有门"更糟。网关 0x0F 用控制器自己的档案判定，
     与旧实现同源（rest_check），且只读档案、不发运动。
     判定：逐台 apply=false，全部 status=ok 才算通过；fix/not_integer/no_data/no_archive
     一律算未通过（保持门开，摆正后重新确认）。V3 台没有 E4/参考位，按原有 REST 逻辑跳过。 */
  UI.restGateCheckByGateway = function () {
    var list = (mock.motors || []).filter(function (m) { return m.proto !== "V3"; });
    if (!list.length) return Promise.reject(new Error("没有可核对的上电参考位档案"));
    var bad = [], chain = Promise.resolve();
    list.forEach(function (m) {
      chain = chain.then(function () {
        return APP.real.restFix(m.id, false).then(function (r) {
          if (!r || !r.ok) {
            bad.push("#" + m.id + " " + ((r && (r.error || r.msg)) || "核对请求失败"));
          } else if (r.status === "ok") {
            return;
          } else if (r.status === "no_archive") {
            bad.push("#" + m.id + " 控制器没有档案（确认在参考位后点顶栏「记录上电位置」补）");
          } else if (r.status === "no_data") {
            bad.push("#" + m.id + " 没有角度数据（先确认这台在线）");
          } else if (r.status === "fix") {
            var nearHome = (r.default != null && Math.abs(r.display - r.default) <= 3.0);
            bad.push("#" + m.id + (nearHome
              ? " 停在默认位置附近，差 " + U.fmt(r.short, 2) + "°——先摆到上电参考位"
              : " 疑似" + (r.turns > 0 ? "少" : "多") + " " + Math.abs(r.turns) +
                " 圈（差 " + U.fmt(r.short, 2) + "°）"));
          } else if (r.status === "not_integer") {
            bad.push("#" + m.id + " 差 " + U.fmt(r.short, 2) + "°（非整圈，残差 " +
              U.fmt(r.residual, 2) + "°）——可能不在上电参考位");
          } else {
            bad.push("#" + m.id + " 无法核对（" + (r.status || "未知") + "）");
          }
        }).catch(function (e) {
          bad.push("#" + m.id + " " + ((e && e.message) || "核对请求失败"));
        });
      });
    });
    return chain.then(function () { return bad; });
  };

  UI._restGateBusy = false;
  UI._remoteGateConfirm = false;

  UI.onRestGate = function (d) {
    if (UI._restGateBusy) return;
    if (!APP.real || !APP.real.active) return;
    UI._restGateBusy = true;
    UI._remoteGateConfirm = false;
    var lost = (d && d.lost) || [];
    var who = ((d && d.all) || !lost.length)
      ? "整臂掉电（电机全部失联）"
      : "电机异常掉线：" + lost.map(function (i) { return "#" + i; }).join("、");
    var msg = "检测到" + who + "\n\n" +
      "掉电后电机会自由下落，可能已经丢圈（界面显示的角度会与真实姿态差整数圈）。\n" +
      "请先把整臂摆到上电位置——就是上次「记录上电位置」时的姿态，各轴对好——\n" +
      "再点下面的「已摆好，确认并核对」。\n\n" +
      "点确认后界面会让 Jetson 逐个电机核对上电参考位（0x0F，只读控制器档案、不发运动）；" +
      "核对通过后整臂仍然保持锁定，需要你再点一次「解除锁定」才能操作。\n" +
      "确认前所有运动指令都会被拦下。";
    setTimeout(function () {
      UI._gateDialogOpen = true;
      UI.confirm("上电位置确认（掉电强制）", msg, "已摆好，确认并核对").then(function (ok) {
        UI._gateDialogOpen = false;
        UI._restGateBusy = false;
        if (!ok) {
          if (UI._remoteGateConfirm) {
            UI._remoteGateConfirm = false;
            log.ok("另一路（屏幕按钮/手柄）已确认上电位置，界面同步解除拦截");
          } else {
            log.warn("未确认上电位置：运动指令继续被拦截");
          }
          return;
        }
        /* 不在这里解除拦截：用户的实际流程常是「断电 → 点确认 → 上电」，此时电机还没上线，
           Jetson 会先记下这次确认、等整臂上线后再自动核对（见 gamepad_node._poll_pending_confirm）。
           界面必须继续拦运动，等节点广播 rest_ok 才解除——core.js 收到 rest_ok 会清 REAL.restGate。
           也绝不在这里再跑一次 UI.autoRestCheck()：那会变成第二个写 E4 的人，和节点抢着写档案。 */
        /* 2026-11-20 新栈：确认走网关 0x0F（上电参考位核对），不再写 8899。
           旧链路（8899 → gamepad_node 消费 restConfirm → 广播 rest_ok）在新栈下没有
           消费者：input-map-sync/gamepad 都已停，确认发不出去、门也关不掉。
           通道换了但安全语义不变：核对全过才清门，任一台不过就保持门开并给原因。 */
        if (APP.real && typeof APP.real.restFix === "function") {
          log.info("正在核对上电参考位（网关 0x0F，只读档案）…");
          UI.restGateCheckByGateway().then(function (bad) {
            if (!bad.length) {
              APP.real.clearRestGate();
              /* 2026-11-20：把门状态写回 Jetson 控制文件，否则 8899 上那份旧值
                 （restGate=true）会在下一次 readGamepadCtl 时把门重新顶开——
                 实测表现就是"点完确认两秒后又弹掉电提示"。 */
              if (APP.real.gamepadCtl) {
                APP.real.gamepadCtl({ restGate: false, restGateReason: "" }).catch(function () {});
              }
              bus.emit("rest-gate-cleared", { text: "上电参考位核对通过（0x0F）" });
            } else {
              log.warn("上电参考位核对未通过：" + bad.join("；")
                + "；运动继续被拦截，摆正后重新确认");
              bus.emit("rest-gate-failed", { text: bad.join("；") });
            }
          }).catch(function (e) {
            log.warn("核对请求失败：" + ((e && e.message) || "真机未连接")
              + "；运动继续被拦截");
            bus.emit("rest-gate-failed", { text: (e && e.message) || "核对请求失败" });
          });
          return;
        }
        /* 旧栈兜底（8899 + gamepad_node）：新栈下这条链没有消费者，保留只为可回退。 */
        var post = APP.real.gamepadCtl
          ? APP.real.gamepadCtl({ restConfirm: String(Date.now()), restConfirmBy: "windows-ui" })
          : null;
        log.ok("已确认上电位置：Jetson 正在核对圈数；核对通过后整臂仍锁定，需再解除一次（屏幕 / 手柄同样可以确认）");
        var warnTimer = null, settled = false;
        function onCleared() {
          settled = true;
          clearTimeout(warnTimer);
          bus.off("rest-gate-cleared", onCleared);
          bus.off("rest-gate-failed", onFailed);
        }
        function onFailed(ev) {
          settled = true;
          clearTimeout(warnTimer);
          bus.off("rest-gate-cleared", onCleared);
          bus.off("rest-gate-failed", onFailed);
          log.warn("上电位置核对未通过：" + ((ev && ev.text) || "整臂不在上电参考位")
            + "；整臂仍锁定，摆正后可重新确认");
        }
        bus.on("rest-gate-cleared", onCleared);
        bus.on("rest-gate-failed", onFailed);
        warnTimer = setTimeout(function () {
          bus.off("rest-gate-cleared", onCleared);
          bus.off("rest-gate-failed", onFailed);
          if (settled || !APP.real || !APP.real.active) return;
          log.warn("Jetson 还没回确认结果：确认门仍在，运动继续被拦。若刚刚断电，"
            + "请给整臂上电——Jetson 会在电机全部上线后自动核对；也可用屏幕按钮 / 手柄 Back+Start 再确认");
        }, 15000);
        if (post && post.then) {
          post.then(function (r) {
            if (r && r.ok === false) {
              clearTimeout(warnTimer);
              bus.off("rest-gate-cleared", onCleared);
              bus.off("rest-gate-failed", onFailed);
              log.warn("确认请求没送到 Jetson：" + ((r && r.error) || "端口 8899 不通"));
            }
          });
        }
      });
    }, 300);
  };

  /* 另一路（Jetson 屏幕按钮 / 手柄 Back+Start）确认成功后，节点会广播 rest_ok；
     浏览器这边把确认框自己收起，否则用户会以为还要再点一次。 */
  bus.on("rest-gate-status", function (d) {
    if (d && d.text) log.info("上电位置确认：" + d.text);
  });

  bus.on("rest-gate-cleared", function (d) {
    // 核对通过 ≠ 解锁：整臂仍保持锁定（用户 2026-11-12 的安全要求），这里只收起确认框。
    // passive 表示门是被别的路径关掉的（不是本页核对通过），不冒充“核对通过”。
    if (!(d && d.passive)) {
      log.ok("上电位置核对通过：" + ((d && d.text) || "圈数已核对")
        + "；整臂仍保持锁定，请点顶部「解除锁定」（或手柄双击 Start）后再操作");
    }
    if (!UI._gateDialogOpen) return;   // 只收确认门这个框，别把用户正在操作的其它确认框关掉
    UI._remoteGateConfirm = true;
    UI.confirmClose();
  });

  UI.init = function () {
    updateCollapseGlyphs();
    initSplitters();
    wireCollapse();
    applyLayout();
    charts.push(makeChart("mpos"));
    renderCharts();
    if (UI.sel == null && mock.motors.length) UI.sel = mock.motors[0].id;
    seedChart();
    UI.renderSidebar();
    UI.renderContext();
    wireTopbar();
    wireLog();
    /* 500 ms：数据年龄是"有没有数据"的直接证据，徽标必须跟着它走，不能只靠链路事件。 */
    if (!UI._ageTimer) UI._ageTimer = setInterval(function () { refreshDataAge(); refreshLinkBadge(); }, 500);
    updateTopRates();
    refreshDataAge();
    window.addEventListener("resize", function () { UI.chart.resize(); });
    bus.on("real-link", updateTopMode);
    bus.on("rest-gate", UI.onRestGate);
    bus.on("rec-changed", function () {
      if (UI.renderSidebar) UI.renderSidebar();
    });
    bus.on("ui-tick", function () {
      UI.chart.push(); UI.chart.draw();
      updateTopRates();
      var rs = document.getElementById("rec_state");
      if (rs) rs.textContent = mock.rec.active ? ("录制中：" + mock.rec.tag + " · " + U.fmt((Date.now() - mock.rec.startedAt) / 1000, 1) + " s") : ((mock.rec.real ? "真机" : "") + "会话 " + mock.rec.sessions.length + " 个");
      if (UI.tab === "状态" || UI.tab === "标定") UI.updateLive();
    });
    bus.on("motors-changed", function () {
      UI.renderChartCtl();
      setTimeout(function () { UI.chart.resize(); }, 30);
    });
    bus.on("gamepad-disable", function (d) { UI.flashStopDisable(d && d.source); });
    bus.on("limit-alarm", function (d) { UI.showLimitAlarm(d || {}); });
    bus.on("limit-block", function (d) { if (d && d.msg) UI.showLimitBanner(d.msg, false); });
    bus.on("disable-failed", function (d) {
      /* 网关级拒收拿不到具体台号（ACK 的 motor_id 是 0）：不写 "#null"，只报整臂；
         正常路径仍是原来的 "#3 失能没有成功：…"。 */
      var mid = (d && d.motor_id != null && Number(d.motor_id) > 0) ? ("#" + d.motor_id + " ") : "";
      UI.showSafetyBanner("⛔ " + mid + "失能没有成功：" +
        ((d && d.reason) || "没收到电机确认") + "；请立即锁定并检查总线");
    });
    bus.on("limit-clear", function (d) {
      if (!APP.limit || APP.limit.activeCount() === 0) {
        if (!UI._bannerSafety) UI.hideLimitBanner();
        UI.closeLimitModal();
      }
      UI.syncAlarmBadge();
    });
    var _lb = U.$("#limitBanner");
    if (_lb) _lb.addEventListener("click", function () { UI.dismissLimitBanner(); });
    /* 整臂锁定横幅：状态由遥测推来（每秒一条），只有控制器回手动档才消失 */
    bus.on("lock-state", function (st) { UI.syncLockBanner(st); });
    var _rl = U.$("#btnResetLock");
    if (_rl) _rl.onclick = function () { UI.resetArmLock(); };
    if (APP.real && APP.real.status) UI.syncLockBanner(APP.real.status);
    bus.on("estop-changed", function (on) {
      var b = U.$("#btnEStop"), r = U.$("#btnRelease");
      b.classList.toggle("latched", on);
      b.textContent = on ? "已锁定" : "锁定";
      r.classList.toggle("hidden", !on);
      UI.syncAlarmBadge();
    });
    bus.on("saved", function (at) {
      var s = document.getElementById("saveState");
      if (!s) return;
      var d = new Date(at);
      function p(n) { return String(n).length < 2 ? "0" + n : String(n); }
      s.textContent = "已自动保存 " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
      s.classList.add("on");
      clearTimeout(UI.saveTimer);
      UI.saveTimer = setTimeout(function () { s.classList.remove("on"); }, 1500);
    });
    bus.on("log", function (it) { UI.appendLog(it); });
    bus.on("log-clear", function () { U.$("#logList").innerHTML = ""; });
    setTimeout(function () { UI.chart.resize(); }, 60);
  };

  function wireTopbar() {
    U.$("#btnSaveCfg").onclick = function () {
      store.cfg.motors = mock.motors.map(function (m) { return U.clone(m); });
      /* 用户显式点保存 = 确认当前场景树，清掉「重建未确认」标记 */
      if (APP.scene) APP.scene._rebuiltConfirmed = true;
      if (store.save(true)) log.ok("配置已保存到本机（浏览器本地存储）");
    };
    U.$("#btnExportCfg").onclick = function () {
      store.cfg.motors = mock.motors.map(function (m) { return U.clone(m); });
      var blob = new Blob([JSON.stringify(store.cfg, null, 2)], { type: "application/json" });
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob); a.download = "robot.demo.json"; a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
      log.ok("已导出 robot.demo.json");
    };
    U.$("#btnImportCfg").onclick = function () { U.$("#fileCfg").click(); };
    U.$("#fileCfg").onchange = function (ev) {
      var f = ev.target.files && ev.target.files[0]; if (!f) return;
      var rd = new FileReader();
      rd.onload = function () {
        try {
          var cfg = JSON.parse(rd.result);
          store.cfg = Object.assign(store.defaults(), cfg);
          /* 导入是用户显式动作：把导入的场景树视为已确认，允许落盘 */
          if (APP.scene) { APP.scene._rebuiltConfirmed = true; APP.scene._lastAction = "keep"; }
          store.save(true); mock.attach(store.cfg); mock.start(store.cfg);
          UI.sel = null; UI.renderSidebar(); UI.renderContext();
          log.ok("配置已导入：" + f.name);
        } catch (e) { log.error("导入失败：" + e.message); }
      };
      rd.readAsText(f, "utf-8");
    };
    U.$("#btnResetLayout").onclick = resetLayout;
    U.$("#btnEStop").onclick = function () {
      /* 锁定是锁存动作：再点一次不能解除，避免按钮“不灵敏”时连点两下把锁定解掉；
         解除只走单独的「解除锁定」。 */
      if (mock.estop) { log.warn("已锁定；要解除请按「解除锁定」"); return; }
      mock.setEstop(true);
    };
    U.$("#btnRelease").onclick = function () { mock.setEstop(false); };
    U.$("#btnLimitClose").onclick = function () { UI.closeLimitModal(); };
    U.$("#btnLimitDisable").onclick = function () {
      var mid = UI.limitModalId;
      UI.closeLimitModal();
      if (mid != null) { mock.disable(mid); log.warn("限幅越限：用户选择失能 #" + mid); }
    };
    U.$("#btnLimitHome").onclick = function () {
      var mid = UI.limitModalId;
      UI.closeLimitModal();
      UI.confirm("回默认位置", "按末端→基座顺序回默认位置，未设默认位置的电机停止保持。\n确认移动路径上无障碍？", "回默认").then(function (ok) {
        if (!ok) return;
        if (APP.limit) APP.limit.recoverDefault();
        log.warn("限幅恢复：用户选择回默认位置（来源 #" + mid + "）");
      });
    };
    U.$("#btnStopDisable").onclick = function () {
      /* 只读栈：界面和手柄都发不出失能（手柄整组失能也会被节点拒），
         在入口拦住，别让按钮闪光与日志把“没发”说成“已下发”。 */
      if (readOnlyStackUI()) {
        log.error("只读栈：失能未下发（写路径未开启，不是故障）；整臂不会因这个按钮失能，需现场断电或急停处理");
        return;
      }
      mock.motors.forEach(function (m) { mock.disable(m.id); });
      if (APP.real && APP.real.gamepadCtl) APP.real.gamepadCtl({ stopDisable: true });
      UI.flashStopDisable("界面");
      log.warn("停止（失能）：全部失能指令已下发，等待逐台确认；手柄本地也同步失能");
    };
    U.$("#btnMarkRestAll").onclick = function () {
      /* 旧界面「记录机械臂上电位置」是先弹确认再写（用户 2026-11-12 要求对齐）：
         这一下会把当前姿态固化成丢圈核对的基准，误点就会把基准带偏，所以必须先让人看清每台读数。
         只列参与核对的那几台（基座这类没有多圈计圈的机型记了也不参与判定）。 */
      var list = mock.motors.filter(function (m) { return m.proto !== "V3"; });
      if (!list.length) { log.error("没有可记录上电位置的电机（当前机型都不参与丢圈核对）"); return; }
      var staleN = list.filter(function (m) { return m.restStale; }).length;
      var rows = list.map(function (m) {
        return "  #" + m.id + "  " + (m.name || "未命名") + "：" + U.fmt(m.angle(), 2) + "°" +
          (m.restStale ? "（需重标）" : "");
      });
      UI.confirm("记录上电位置",
        "把下面 " + list.length + " 台电机的当前角度记录为整臂上电位置：\n\n" + rows.join("\n") +
        (staleN ? "\n\n其中 " + staleN + " 台标着「需重标」，会一并更新。" : "") +
        "\n\n用途：每次上电前人工把整臂摆到这个姿态，核对时以它为准，用来判断急停/掉电是否丢了整圈。\n" +
        "请先确认整臂确实已经摆在参考位、周围无人。记录只写角度，不会让电机运动。",
        "记录")
        .then(function (ok) {
          if (!ok) return;
          mock.markRestAll(list.map(function (m) { return m.id; }));
          UI.renderContext();
        });
    };
    U.$("#btnSetDefaultAll").onclick = function () {
      /* 旧界面就是先确认再记录（用户 2026-11-12 要求恢复）：这一步会把当前姿态写成
         「回默认位置」的目标，随手点到就会改掉全机安全姿态，必须先让人看清角度。
         文案按电机列表生成（不写死台数），每台一行——对话框 CSS 用 pre-line 保留换行。 */
      var list = mock.motors.map(function (m) {
        return "  #" + m.id + "  " + (m.name || "未命名") + "：" + U.fmt(m.angle(), 2) + "°";
      });
      UI.confirm("设为默认位置",
        "将把 " + list.length + " 台电机的当前位置记为整机默认位置（低势能安全姿态）：\n\n" +
        list.join("\n") +
        "\n\n记录后「回默认位置」按这个姿态逐台回去；同步成功时手柄脱离界面也回同一姿态。\n" +
        "请确认整臂周围无人、移动路径无障碍。", "设为默认")
        .then(function (ok) {
          if (!ok) return;
          mock.setDefaultAll();
          UI.renderContext();
        });
    };
    U.$("#btnGoDefaultAll").onclick = function () {
      /* 顶栏也走“末端→基座逐台”的序列；过去这里调 goDefaultAll() 会四台同时下发，
         大臂/小臂一起动，路径不可控。回默认是运动指令，先确认路径无障碍。 */
      if (mock.estop) { log.error("已锁定：已拦截回默认位置"); return; }
      if (readOnlyStackUI()) {
        log.error("只读栈：回默认位置未下发（写路径未开启，不是故障）；不会移动任何关节");
        return;
      }
      UI.confirm("回默认位置", "按末端→基座顺序逐台回默认位置，间隔 1 秒。\n确认移动路径上无障碍？", "回默认").then(function (ok) {
        if (!ok) return;
        mock.goDefaultAllSeq(1000);
      });
    };
    U.$("#btnAddChart").onclick = function () { UI.addChart(); };
    var sw = U.$("#mockSwitch");
    sw.onchange = function () {
      if (sw.checked) {
        if (APP.real && APP.real.active) APP.real.stop();
        store.cfg.mode = "mock"; store.save();
        mock.start(store.cfg);
        if (UI.chart && UI.chart.clear) UI.chart.clear();
        log.ok("已切到虚拟数据");
      } else {
        store.cfg.mode = "real"; store.save();
        if (!APP.real.start()) {
          store.cfg.mode = "mock"; store.save();
          sw.checked = true;
          log.error("切真机失败：当前浏览器不支持 EventSource");
        } else {
          if (UI.chart && UI.chart.clear) UI.chart.clear();
          log.info("已切到真机：等待遥测桥连接");
        }
      }
      updateTopMode();
      UI.renderSidebar();
    };
    updateTopMode();
    var resizeTimer = null;
    window.addEventListener("resize", function () {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(applyLayout, 120);
    });

    /* 桌面启动器固定真机：?real=1 时不再让用户切虚拟数据，避免演示时误切。 */
    var qs = (typeof URLSearchParams !== "undefined") ? new URLSearchParams(location.search) : null;
    if (qs && qs.get("real") === "1") {
      var sw2 = U.$("#mockSwitch");
      if (sw2) {
        sw2.checked = false;
        var lab2 = sw2.closest ? sw2.closest("label") : null;
        if (lab2) lab2.style.display = "none";
      }
      store.cfg.mode = "real";
      /* 2026-11-27：这里原来无条件 store.save()。而 UI.init 紧跟在 scene.init 之后，
         scene 刚被"重建"（原场景树不可用、当前显示的是默认模型）时，这一次保存会把默认模型永久写盘
         ——11-25、11-27 各发生过一次。重建未确认前，只切模式、不写盘。 */
      if (!(APP.scene && APP.scene._lastAction === "rebuilt")) store.save();
      if (!APP.real.start()) {
        log.error("启动器：真机连接启动失败（浏览器不支持 EventSource？）");
      } else {
        UI.connected = true;
        /* 启动器固定真机：开图时 store 里可能还是“虚拟”，seedChart 会垫一段虚拟正弦；
           连上真机后必须清掉，曲线只能从真机样本开始。 */
        if (UI.chart && UI.chart.clear) UI.chart.clear();
        log.info("启动器：已固定真机模式，等待 real_bridge 遥测；首次运动自动停止保持恢复上力");
      }
      updateTopMode(); UI.renderSidebar();
    }
  }

  function wireLog() {
    U.$("#logLevel").onchange = function () { UI.renderLogAll(); };
    U.$("#logFilter").oninput = function () { UI.renderLogAll(); };
    U.$("#logClear").onclick = function () { log.clear(); log.info("日志已清空"); };
  }
  /* 安全包装：渲染入口出错时把函数名和真实消息写进日志（file:// 下外部脚本异常会被抹成 Script error） */
  (function () {
    var rc = UI.renderContext, rs = UI.renderSidebar, ul = UI.updateLive;
    function safe(name, fn) {
      return function () {
        try { return fn.apply(this, arguments); }
        catch (e) {
          log.error("界面错误[" + name + "]：" + (e && e.message || e) + (e && e.stack ? " @" + String(e.stack).split("\n")[1].trim() : ""));
          try { console.error(name, e); } catch (x) {}
        }
      };
    }
    UI.renderContext = safe("renderContext", rc);
    UI.renderSidebar = safe("renderSidebar", rs);
    if (ul) UI.updateLive = safe("updateLive", ul);
    UI.__safeWrapped = true;
  })();
})(window.APP);
