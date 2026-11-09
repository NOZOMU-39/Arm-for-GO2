/* ui.js — 布局（可拖拽/折叠面板）、左栏、上下文面板、曲线、日志 */
(function (APP) {
  "use strict";
  var U = APP.util, bus = APP.bus, log = APP.log, mock = APP.mock, store = APP.store;
  var UI = APP.ui = { sel: null, tab: "状态", chart: null };

  /* ---------- 可拖拽分隔条 ---------- */
  function initSplitters() {
    var root = document.documentElement;
    U.$$(".splitter").forEach(function (sp) {
      sp.addEventListener("pointerdown", function (ev) {
        ev.preventDefault();
        var key = sp.getAttribute("data-split");
        var vert = sp.classList.contains("v");
        sp.classList.add("drag");
        sp.setPointerCapture(ev.pointerId);
        var start = vert ? ev.clientX : ev.clientY;
        var cs = getComputedStyle(root);
        var cur = parseFloat(cs.getPropertyValue("--" + key)) || 0;
        function move(e) {
          var d = (vert ? e.clientX : e.clientY) - start;
          var v = key === "stageH" ? cur + d : cur + (key === "ctxW" ? -d : d);
          if (key === "sideW") v = U.clamp(v, 180, 520);
          if (key === "ctxW") v = U.clamp(v, 220, 620);
          if (key === "stageH") v = U.clamp(v, 120, window.innerHeight - 380);
          root.style.setProperty("--" + key, (key === "stageH" ? v + "px" : v + "px"));
          if (UI.chart) UI.chart.resize();
        }
        function up() {
          sp.classList.remove("drag");
          sp.removeEventListener("pointermove", move);
          sp.removeEventListener("pointerup", up);
        }
        sp.addEventListener("pointermove", move);
        sp.addEventListener("pointerup", up);
      });
    });
  }

  /* ---------- 折叠区 ---------- */
  function section(title, status, bodyNodes, open) {
    var d = U.el("details", "sec");
    if (open) d.open = true;
    var s = U.el("summary");
    var t = U.el("span", null, title);
    var st = U.el("span", "st", status || "");
    s.appendChild(t); s.appendChild(st);
    d.appendChild(s);
    var b = U.el("div", "sec-body");
    bodyNodes.forEach(function (n) { b.appendChild(n); });
    d.appendChild(b);
    return d;
  }
  function row(label, input) {
    var r = U.el("div", "row");
    var l = U.el("label", null, label);
    r.appendChild(l); r.appendChild(input);
    return r;
  }
  function hint(text, cls) { return U.el("div", "hint" + (cls ? " " + cls : ""), text); }

  /* ---------- 左栏 ---------- */
  UI.renderSidebar = function () {
    var cfg = store.cfg;
    var host = U.$("#sidebarBody");
    host.innerHTML = "";

    /* ① 连接 */
    var sel = U.el("select");
    [["usb", "USB 直连（ZLG）"], ["wifi", "ESP32 无线"], ["jetson", "Jetson TCP 网关"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (cfg.transport.type === o[0]) op.selected = true;
      sel.appendChild(op);
    });
    sel.onchange = function () { cfg.transport.type = sel.value; store.save(); log.info("连接方式切换为 " + sel.options[sel.selectedIndex].text + "（当前为虚拟数据）"); };
    var hostInput = U.el("input"); hostInput.placeholder = "IP（留空自动发现）"; hostInput.value = cfg.transport.host || "";
    hostInput.onchange = function () { cfg.transport.host = hostInput.value.trim(); store.save(); };
    var btnConn = U.el("button", "primary", "连接");
    btnConn.onclick = function () {
      if (cfg.mode === "mock") log.ok("虚拟模式：已连接模拟总线（" + mock.motors.length + " 台）");
      else APP.real.start();
    };
    var btnDisc = U.el("button", "ghost", "断开");
    btnDisc.onclick = function () { log.warn("已断开（虚拟模式下无副作用）"); };
    var connRow = U.el("div", "btnrow"); connRow.appendChild(btnConn); connRow.appendChild(btnDisc);
    host.appendChild(section("① 连接", cfg.mode === "mock" ? "虚拟" : "真机", [
      row("方式", sel), row("地址", hostInput), connRow,
      hint("设计边界：界面与本机外设隔离，只经一条 TCP 控制/显示；电机与 IMU 在 Jetson 上全速运行。")
    ], true));

    /* ② 速率 */
    var poll = U.el("input"); poll.type = "number"; poll.min = "5"; poll.step = "50"; poll.value = cfg.rates.motorPollMs;
    poll.onchange = function () {
      cfg.rates.motorPollMs = U.clamp(parseInt(poll.value, 10) || 500, 5, 60000);
      store.save(); mock.start(cfg); UI.renderSidebar();
    };
    var imuDev = U.el("input"); imuDev.value = cfg.rates.imuDeviceHz + " Hz（板上全速，只读）"; imuDev.disabled = true;
    var imuDisp = U.el("input"); imuDisp.type = "number"; imuDisp.min = "1"; imuDisp.max = "200"; imuDisp.value = cfg.rates.imuDisplayHz;
    imuDisp.onchange = function () { cfg.rates.imuDisplayHz = U.clamp(parseInt(imuDisp.value, 10) || 20, 1, 200); store.save(); };
    var uiHz = U.el("input"); uiHz.type = "number"; uiHz.min = "5"; uiHz.max = "100"; uiHz.value = cfg.rates.uiPushHz;
    uiHz.onchange = function () { cfg.rates.uiPushHz = U.clamp(parseInt(uiHz.value, 10) || 20, 5, 100); store.save(); mock.start(cfg); };
    var fps = mock.framesPerSec;
    var budget = Number(cfg.rates.busBudgetFps) || 200;
    var cls = fps > budget ? "err" : (fps > budget * 0.8 ? "warn" : "");
    host.appendChild(section("② 速率与预算", fps ? fps + " 帧/秒" : "未轮询", [
      row("电机轮询", poll), row("IMU 设备", imuDev), row("IMU 显示", imuDisp), row("界面推送", uiHz),
      hint("每台电机每轮 3 帧（9A/9C/92）；当前 " + mock.motors.length + " 台 → " + (mock.motors.length * 3) + " 帧/轮。", ""),
      hint("总线预算 " + fps + " / " + budget + " 帧/秒（有线实测上限）", cls),
      hint("硬约束：默认不写死延时；此值仅决定状态回读快慢，控制指令仍即时下发。")
    ], true));

    /* ③ 电机型号与 ID */
    var list = U.el("div", "mlist");
    mock.motors.forEach(function (m) {
      var it = U.el("div", "mitem" + (m.online ? " online" : "") + (UI.sel === m.id ? " active" : ""));
      it.appendChild(U.el("span", "dot"));
      var nm = U.el("span", "nm", "#" + m.id + " " + m.name);
      var meta = U.el("span", "meta", m.proto);
      it.appendChild(nm); it.appendChild(meta);
      it.onclick = function () { UI.sel = m.id; UI.renderSidebar(); UI.renderContext(); };
      list.appendChild(it);
    });
    var rowb = U.el("div", "btnrow");
    var bScan = U.el("button", "ghost", "扫描"); bScan.onclick = function () { mock.scan(); };
    var bAdd = U.el("button", "ghost", "＋ 电机"); bAdd.onclick = function () {
      var id = 1; while (mock.find(id)) id++;
      var m = new APP.Motor({ id: id, name: "新电机" + id, proto: "V44", note: "", gear: 1, dir: 1,
        E0: null, E4: 0, limMinDeg: -90, limMaxDeg: 90, defaultPosDeg: 0 });
      mock.motors.push(m); store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); });
      store.save(); mock.start(store.cfg); UI.renderSidebar(); log.ok("已新增电机 #" + id + "（在右侧改型号与参数）");
    };
    var bDel = U.el("button", "ghost", "删除选中"); bDel.onclick = function () {
      if (UI.sel == null) { log.warn("先选中一台电机"); return; }
      var idx = mock.motors.findIndex(function (x) { return x.id === UI.sel; });
      if (idx < 0) return;
      var nm = mock.motors[idx].name;
      mock.motors.splice(idx, 1); UI.sel = null;
      store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); });
      store.save(); mock.start(store.cfg); UI.renderSidebar(); UI.renderContext();
      log.warn("已删除电机 " + nm);
    };
    rowb.appendChild(bScan); rowb.appendChild(bAdd); rowb.appendChild(bDel);
    host.appendChild(section("③ 电机型号与 ID", mock.motors.length + " 台", [list, rowb], true));

    /* ④ IMU */
    var il = U.el("div", "mlist");
    (cfg.imus || []).forEach(function (im) {
      var it = U.el("div", "mitem online");
      it.appendChild(U.el("span", "dot"));
      it.appendChild(U.el("span", "nm", im.name + " · " + im.role));
      it.appendChild(U.el("span", "meta", im.deviceHz + " Hz"));
      il.appendChild(it);
    });
    host.appendChild(section("④ IMU", (cfg.imus || []).length + " 台", [
      il, hint("两路各自独立串口全速 1000 Hz（板上），界面只取降频快照。P2 接入姿态/角速度显示。")
    ], false));

    /* ⑤ 关节与 3D */
    var baseSel = U.el("select");
    [["fixed", "固定（世界水平）"], ["imu", "跟随底座 IMU"], ["manual", "手动欧拉角"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (cfg.robot.baseMode === o[0]) op.selected = true;
      baseSel.appendChild(op);
    });
    baseSel.onchange = function () { cfg.robot.baseMode = baseSel.value; store.save(); log.info("基座姿态：" + baseSel.options[baseSel.selectedIndex].text); };
    host.appendChild(section("⑤ 关节与 3D", (cfg.robot.joints || []).length + " 关节", [
      row("基座姿态", baseSel),
      hint("默认固定：便于通用化，且 IMU 前期待验证。P3 在此加关节树编辑与建模模式。")
    ], false));

    /* ⑥ 输入映射 */
    var gp = cfg.inputs.gamepad;
    host.appendChild(section("⑥ 输入映射", gp.enabled ? "已启用" : "未启用", [
      hint("型号：" + gp.model),
      hint("连接：" + gp.link + "（接收器可插 Windows 或 Jetson）"),
      hint("P4 实装：独立“控制器设置”页，按键/摇杆映射存 JSON。")
    ], false));
  };

  /* ---------- 右侧上下文面板 ---------- */
  UI.renderContext = function () {
    var host = U.$("#ctxBody"), title = U.$("#ctxTitle");
    var m = UI.sel == null ? null : mock.find(UI.sel);
    host.innerHTML = "";
    if (!m) { title.textContent = "未选择设备"; host.appendChild(hint("在左侧电机列表点一台电机。")); return; }
    title.textContent = "#" + m.id + " " + m.name;

    var tabs = ["状态", "控制", "安全", "标定", "原始"];
    var bar = U.el("div", "tabs");
    tabs.forEach(function (t) {
      var b = U.el("button", t === UI.tab ? "active" : "", t);
      b.onclick = function () { UI.tab = t; UI.renderContext(); };
      bar.appendChild(b);
    });
    host.appendChild(bar);

    function kv(o) {
      var d = U.el("div", "kv");
      Object.keys(o).forEach(function (k) {
        d.appendChild(U.el("div", "k", k));
        d.appendChild(U.el("div", "v", o[k]));
      });
      return d;
    }

    if (UI.tab === "状态") {
      var c = U.el("div", "card");
      c.appendChild(U.el("div", "big", U.fmt(m.angle(), 2) + "°"));
      c.appendChild(hint(m.online ? "在线 · 最近帧 " + (m.lastRx ? "刚收到" : "—") : "离线"));
      host.appendChild(c);
      host.appendChild(kv({
        "型号": m.proto + (m.note ? " / " + m.note : ""),
        "减速比": "1 : " + m.gear, "方向": m.dir > 0 ? "+1" : "−1",
        "固件角": U.fmt(m.raw, 2) + "°",
        "电流": U.fmt(m.current, 2) + " A", "温度": U.fmt(m.temp, 1) + " ℃",
        "软限位": (m.limMinDeg == null ? "—" : m.limMinDeg) + " ~ " + (m.limMaxDeg == null ? "—" : m.limMaxDeg) + "°",
        "告警": m.alarm || "无"
      }));
    }

    if (UI.tab === "控制") {
      var inp = U.el("input"); inp.type = "number"; inp.step = "1"; inp.value = U.fmt(m.angle(), 2);
      var go = U.el("button", "primary", "移动");
      go.onclick = function () { mock.moveTo(m.id, parseFloat(inp.value)); UI.renderContext(); };
      host.appendChild(U.el("div", "card"));
      host.lastChild.appendChild(U.el("h4", null, "位置控制（唯一控制方法）"));
      host.lastChild.appendChild(row("目标 °", inp));
      var br = U.el("div", "btnrow"); br.appendChild(go);
      var st = U.el("button", "ghost", "停止"); st.onclick = function () { mock.stop(m.id); };
      var dis = U.el("button", "danger", "失能"); dis.onclick = function () { mock.disable(m.id); };
      br.appendChild(st); br.appendChild(dis);
      host.lastChild.appendChild(br);
      host.lastChild.appendChild(hint("键盘 ↑/↓ 与手柄映射在 P4 接入；现在用按钮与输入框。"));
    }

    if (UI.tab === "安全") {
      var mn = U.el("input"); mn.type = "number"; mn.value = m.limMinDeg == null ? "" : m.limMinDeg;
      var mx = U.el("input"); mx.type = "number"; mx.value = m.limMaxDeg == null ? "" : m.limMaxDeg;
      var sv = U.el("button", "primary", "保存限位");
      sv.onclick = function () { mock.setLimits(m.id, parseFloat(mn.value), parseFloat(mx.value)); };
      var card = U.el("div", "card");
      card.appendChild(U.el("h4", null, "软件限位（发送前拦截 + 运行中监控）"));
      card.appendChild(row("最小 °", mn)); card.appendChild(row("最大 °", mx));
      var br2 = U.el("div", "btnrow"); br2.appendChild(sv); card.appendChild(br2);
      card.appendChild(hint("越限会先停止再告警，2° 死区回落解锁（沿用现有链）。"));
      host.appendChild(card);
    }

    if (UI.tab === "标定") {
      var x = U.el("input"); x.type = "number"; x.value = "0";
      var z = U.el("button", "primary", "设为零点");
      z.onclick = function () { mock.setZero(m.id, parseFloat(x.value)); UI.renderContext(); };
      var c1 = U.el("div", "card");
      c1.appendChild(U.el("h4", null, "零点（当前位置标定为输入值）"));
      c1.appendChild(row("输入值 °", x));
      var b1 = U.el("div", "btnrow"); b1.appendChild(z); c1.appendChild(b1);
      c1.appendChild(hint(m.proto === "V3" ? "V3：写 E0（纯显示层，不动固件）" : "V4：三步设零（失能→写零→复位）"));
      host.appendChild(c1);

      var c2 = U.el("div", "card");
      c2.appendChild(U.el("h4", null, "上电位置与默认位置"));
      c2.appendChild(kv({
        "上电位置": m.restDeg == null ? "未标定" : U.fmt(m.restDeg, 2) + "°（" + m.restDegDate + "）",
        "默认位置": m.defaultPosDeg == null ? "—" : U.fmt(m.defaultPosDeg, 2) + "°"
      }));
      var b2 = U.el("div", "btnrow");
      var mr = U.el("button", "ghost", "记为上电位置"); mr.onclick = function () { mock.markRest(m.id); UI.renderContext(); };
      var sd = U.el("button", "ghost", "设为默认位置"); sd.onclick = function () { mock.setDefault(m.id); UI.renderContext(); };
      var gd = U.el("button", "primary", "回默认位置"); gd.onclick = function () { mock.goDefault(m.id); };
      b2.appendChild(mr); b2.appendChild(sd); b2.appendChild(gd);
      c2.appendChild(b2);
      host.appendChild(c2);
    }

    if (UI.tab === "原始") {
      var t = U.el("table", "grid");
      var thead = U.el("thead"); var tr = U.el("tr");
      ["时间", "编号", "数据（模拟）"].forEach(function (h) { tr.appendChild(U.el("th", null, h)); });
      thead.appendChild(tr); t.appendChild(thead);
      var tb = U.el("tbody");
      for (var i = 0; i < 8; i++) {
        var r = U.el("tr");
        r.appendChild(U.el("td", null, U.now()));
        r.appendChild(U.el("td", null, "0x" + (0x140 + m.id).toString(16).toUpperCase()));
        var bytes = []; for (var k = 0; k < 8; k++) bytes.push((Math.random() * 255) | 0);
        r.appendChild(U.el("td", null, U.hex(bytes)));
        tb.appendChild(r);
      }
      t.appendChild(tb);
      var card = U.el("div", "card"); card.appendChild(U.el("h4", null, "最近帧（模拟）")); card.appendChild(t);
      host.appendChild(card);
      host.appendChild(hint("真机模式这里显示真实收发帧，可导出。日志窗格保留全量。") );
    }
  };

  /* ---------- 曲线 ---------- */
  function Chart(canvas) {
    this.cv = canvas; this.ctx = canvas.getContext("2d");
    this.buf = {}; this.max = 600; this.colors = ["#3ea6ff", "#3ecf8e", "#f5a524", "#c792ea", "#ff7b72", "#7ee787"];
  }
  Chart.prototype.resize = function () {
    var dpr = window.devicePixelRatio || 1;
    var r = this.cv.getBoundingClientRect();
    this.cv.width = Math.max(10, Math.floor(r.width * dpr));
    this.cv.height = Math.max(10, Math.floor(r.height * dpr));
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.draw();
  };
  Chart.prototype.push = function (motors) {
    var self = this;
    motors.forEach(function (m) {
      var b = self.buf[m.id] = self.buf[m.id] || [];
      b.push(m.angle());
      if (b.length > self.max) b.shift();
    });
    this.n = motors.length ? (this.n || 0) : 0;
  };
  Chart.prototype.draw = function () {
    var c = this.ctx, w = this.cv.clientWidth, h = this.cv.clientHeight;
    c.clearRect(0, 0, w, h);
    var pad = { l: 46, r: 10, t: 10, b: 18 };
    var iw = Math.max(10, w - pad.l - pad.r), ih = Math.max(10, h - pad.t - pad.b);
    var ids = Object.keys(this.buf);
    var min = Infinity, max = -Infinity;
    ids.forEach(function (id) {
      this.buf[id].forEach(function (v) { if (v < min) min = v; if (v > max) max = v; });
    }, this);
    if (!isFinite(min)) { min = -180; max = 180; }
    if (max - min < 4) { var mid = (max + min) / 2; min = mid - 2; max = mid + 2; }
    var span = max - min; min -= span * 0.08; max += span * 0.08;
    c.strokeStyle = "#232a33"; c.fillStyle = "#8b98a8"; c.font = "11px Consolas,monospace";
    c.lineWidth = 1;
    for (var g = 0; g <= 4; g++) {
      var y = pad.t + ih * g / 4;
      c.beginPath(); c.moveTo(pad.l, y); c.lineTo(pad.l + iw, y); c.stroke();
      var v = max - (max - min) * g / 4;
      c.fillText(U.fmt(v, 0) + "°", 4, y + 4);
    }
    ids.forEach(function (id, i) {
      var data = this.buf[id];
      if (!data || data.length < 2) return;
      c.strokeStyle = this.colors[i % this.colors.length];
      c.lineWidth = 1.4;
      c.beginPath();
      for (var k = 0; k < data.length; k++) {
        var x = pad.l + iw * k / (data.length - 1);
        var yy = pad.t + ih * (1 - (data[k] - min) / (max - min));
        if (k === 0) c.moveTo(x, yy); else c.lineTo(x, yy);
      }
      c.stroke();
    }, this);
    /* legend */
    var lx = pad.l + 6;
    ids.forEach(function (id, i) {
      var m = mock.find(Number(id));
      var label = (m ? "#" + m.id + " " + m.name : "#" + id);
      c.fillStyle = this.colors[i % this.colors.length];
      c.fillRect(lx, 2, 8, 8);
      c.fillStyle = "#aeb9c7";
      c.fillText(label, lx + 11, 10);
      lx += c.measureText(label).width + 30;
    }, this);
  };

  /* ---------- 日志 ---------- */
  function levelOk(level) {
    var f = U.$("#logLevel").value;
    if (f === "all") return true;
    if (f === "tx") return level === "tx";
    return level === f;
  }
  UI.renderLogAll = function () {
    var host = U.$("#logList"); host.innerHTML = "";
    var kw = (U.$("#logFilter").value || "").toLowerCase();
    log.items.forEach(function (it) {
      if (!levelOk(it.level)) return;
      if (kw && it.text.toLowerCase().indexOf(kw) < 0) return;
      var d = U.el("div", "log-line " + it.level);
      d.appendChild(U.el("span", "t", it.t));
      d.appendChild(document.createTextNode(it.text));
      host.appendChild(d);
    });
    host.scrollTop = host.scrollHeight;
  };
  UI.appendLog = function (it) {
    var host = U.$("#logList");
    if (!levelOk(it.level)) return;
    var kw = (U.$("#logFilter").value || "").toLowerCase();
    if (kw && it.text.toLowerCase().indexOf(kw) < 0) return;
    var d = U.el("div", "log-line " + it.level);
    d.appendChild(U.el("span", "t", it.t));
    d.appendChild(document.createTextNode(it.text));
    host.appendChild(d);
    while (host.childNodes.length > 700) host.removeChild(host.firstChild);
    host.scrollTop = host.scrollHeight;
  };

  function seedChart() {
    var now = Date.now();
    for (var k = 0; k < 240; k++) {
      mock.motors.forEach(function (m) {
        var t = (now - mock.t0) / 1000 - (240 - k) * 0.05;
        var lo = m.limMinDeg == null ? -30 : m.limMinDeg;
        var hi = m.limMaxDeg == null ? 30 : m.limMaxDeg;
        var v = lo + (hi - lo) / 2 + Math.sin(t * 0.5 + m.basePhase) * m.gain;
        var b = UI.chart.buf[m.id] = UI.chart.buf[m.id] || [];
        b.push(v);
        if (b.length > UI.chart.max) b.shift();
      });
    }
  }

  UI.init = function () {
    initSplitters();
    UI.chart = new Chart(U.$("#chartCanvas"));
    window.addEventListener("resize", function () { UI.chart.resize(); });
    wireTopbar();
    wireLog();
    if (UI.sel == null && mock.motors.length) UI.sel = mock.motors[0].id;
    seedChart();
    UI.renderSidebar();
    UI.renderContext();
    bus.on("ui-tick", function () {
      UI.chart.push(mock.motors);
      UI.chart.draw();
      U.$("#frameBadge").textContent = mock.framesPerSec + " 帧/秒";
      if (UI.sel != null && UI.tab === "状态") UI.renderContext();
    });
    bus.on("motors-changed", function () { if (UI.chart.resize) UI.chart.resize(); });
    bus.on("log", function (it) { UI.appendLog(it); });
    bus.on("log-clear", function () { U.$("#logList").innerHTML = ""; });
    setTimeout(function () { UI.chart.resize(); }, 60);
  };

  function wireTopbar() {
    var sw = U.$("#mockSwitch");
    sw.onchange = function () {
      store.cfg.mode = sw.checked ? "mock" : "real";
      store.save();
      var badge = U.$("#busBadge");
      if (sw.checked) { badge.textContent = "虚拟总线运行"; badge.className = "badge ok"; log.ok("切换到虚拟数据"); mock.start(store.cfg); }
      else { badge.textContent = "真机未接通"; badge.className = "badge warn"; APP.real.start(); sw.checked = true; store.cfg.mode = "mock"; store.save(); }
    };
    U.$("#btnDisableAll").onclick = function () {
      mock.motors.forEach(function (m) { mock.disable(m.id); });
      log.warn("一键失能：全部电机已发送 0x80（模拟）");
    };
    U.$("#btnGoDefault").onclick = function () {
      mock.goDefault(null);
      log.info("一键回默认位置：已对全部已设默认位置的电机发 0xA4（模拟）");
    };
    U.$("#btnSaveCfg").onclick = function () {
      store.cfg.motors = mock.motors.map(function (m) { return U.clone(m); });
      if (store.save()) log.ok("配置已保存到浏览器本地存储");
    };
    U.$("#btnExportCfg").onclick = function () {
      store.cfg.motors = mock.motors.map(function (m) { return U.clone(m); });
      var blob = new Blob([JSON.stringify(store.cfg, null, 2)], { type: "application/json" });
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "robot.demo.json";
      a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
      log.ok("已导出配置 robot.demo.json");
    };
    U.$("#btnImportCfg").onclick = function () { U.$("#fileCfg").click(); };
    U.$("#fileCfg").onchange = function (ev) {
      var f = ev.target.files && ev.target.files[0];
      if (!f) return;
      var rd = new FileReader();
      rd.onload = function () {
        try {
          var cfg = JSON.parse(rd.result);
          store.cfg = Object.assign(store.defaults(), cfg);
          store.save();
          mock.attach(store.cfg); mock.start(store.cfg);
          UI.sel = null; UI.renderSidebar(); UI.renderContext();
          log.ok("配置已导入并生效：" + f.name);
        } catch (e) { log.error("导入失败：" + e.message); }
      };
      rd.readAsText(f, "utf-8");
    };
  }

  function wireLog() {
    U.$("#logLevel").onchange = function () { UI.renderLogAll(); };
    U.$("#logFilter").oninput = function () { UI.renderLogAll(); };
    U.$("#logClear").onclick = function () { log.clear(); log.info("日志已清空"); };
  }
})(window.APP);