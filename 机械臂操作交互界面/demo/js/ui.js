/* ui.js v2 — 拖拽+折叠布局 / 左栏 / 选中设备 / 可切换曲线 / 日志 */
(function (APP) {
  "use strict";
  var U = APP.util, bus = APP.bus, log = APP.log, mock = APP.mock, store = APP.store;
  var UI = APP.ui = { sel: null, tab: "状态", chart: null };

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
        sp.setPointerCapture(ev.pointerId);
        function move(e) {
          var d = (vert ? e.clientX : e.clientY) - start, v;
          if (key === "sideW") v = U.clamp(cur + d, 180, 560);
          else if (key === "ctxW") v = U.clamp(cur - d, 220, 640);
          else if (key === "stageH") v = U.clamp(cur + d, 90, window.innerHeight - 320);
          else v = U.clamp(cur - d, 60, window.innerHeight - 300);
          root.style.setProperty("--" + key, v + "px");
          UI.chart.resize();
        }
        function up() { sp.removeEventListener("pointermove", move); sp.removeEventListener("pointerup", up); }
        sp.addEventListener("pointermove", move);
        sp.addEventListener("pointerup", up);
      });
      sp.addEventListener("dblclick", resetLayout);
    });
  }
  function setCollapsed(w, on) {
    document.body.classList.toggle("col-" + w, on);
    setTimeout(function () { UI.chart.resize(); }, 40);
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
    root.style.setProperty("--sideW", "270px");
    root.style.setProperty("--ctxW", "320px");
    root.style.setProperty("--stageH", "62%");
    root.style.setProperty("--logH", "150px");
    ["side", "ctx", "stage", "chart", "log"].forEach(function (w) { document.body.classList.remove("col-" + w); });
    setTimeout(function () { UI.chart.resize(); }, 40);
    log.info("已恢复默认视图布局");
  }

  function section(title, status, nodes, open) {
    var d = U.el("details", "sec");
    if (open) d.open = true;
    var s = U.el("summary");
    s.appendChild(U.el("span", null, title));
    s.appendChild(U.el("span", "st", status || ""));
    d.appendChild(s);
    var b = U.el("div", "sec-body");
    nodes.forEach(function (n) { if (n) b.appendChild(n); });
    d.appendChild(b);
    return d;
  }
  function row(label, input) {
    var r = U.el("div", "row");
    r.appendChild(U.el("label", null, label));
    r.appendChild(input);
    return r;
  }
  function hint(t, cls) { return U.el("div", "hint" + (cls ? " " + cls : ""), t); }

  UI.renderSidebar = function () {
    var cfg = store.cfg, host = U.$("#sidebarBody");
    host.innerHTML = "";

    var sel = U.el("select");
    [["usb", "USB 直连（ZLG）"], ["wifi", "ESP32 无线"], ["jetson", "Jetson TCP 网关"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (cfg.transport.type === o[0]) op.selected = true;
      sel.appendChild(op);
    });
    sel.onchange = function () { cfg.transport.type = sel.value; store.save(); log.info("连接方式：" + sel.options[sel.selectedIndex].text); };
    var hostIn = U.el("input"); hostIn.placeholder = "IP（留空自动发现）"; hostIn.value = cfg.transport.host || "";
    hostIn.onchange = function () { cfg.transport.host = hostIn.value.trim(); store.save(); };
    var cbtn = U.el("button", "primary", "连接");
    cbtn.onclick = function () { cfg.mode === "mock" ? log.ok("虚拟模式：已连接模拟总线（" + mock.motors.length + " 台电机）") : APP.real.start(); };
    var dbtn = U.el("button", "ghost", "断开");
    dbtn.onclick = function () { log.warn("已断开（虚拟模式无副作用）"); };
    var b1 = U.el("div", "btnrow"); b1.appendChild(cbtn); b1.appendChild(dbtn);
    host.appendChild(section("连接", cfg.mode === "mock" ? "虚拟" : "真机", [
      row("方式", sel), row("地址", hostIn), b1,
      hint("界面只经一条 TCP 与 Jetson 控制/显示；电机 CAN 与 IMU 串口在 Jetson 上全速运行。")
    ], true));

    var poll = U.el("input"); poll.type = "number"; poll.min = "5"; poll.step = "50"; poll.value = cfg.rates.motorPollMs;
    poll.onchange = function () {
      cfg.rates.motorPollMs = U.clamp(parseInt(poll.value, 10) || 500, 5, 60000);
      store.save(); mock.start(cfg); UI.renderSidebar();
    };
    var devHz = U.el("input"); devHz.value = "1000 Hz（板上全速，只读）"; devHz.disabled = true;
    var dispHz = U.el("input"); dispHz.type = "number"; dispHz.min = "1"; dispHz.max = "200"; dispHz.value = cfg.rates.imuDisplayHz;
    dispHz.onchange = function () { cfg.rates.imuDisplayHz = U.clamp(parseInt(dispHz.value, 10) || 20, 1, 200); store.save(); };
    var uiHz = U.el("input"); uiHz.type = "number"; uiHz.min = "5"; uiHz.max = "100"; uiHz.value = cfg.rates.uiPushHz;
    uiHz.onchange = function () { cfg.rates.uiPushHz = U.clamp(parseInt(uiHz.value, 10) || 20, 5, 100); store.save(); mock.start(cfg); };
    var fps = mock.framesPerSec, budget = Number(cfg.rates.busBudgetFps) || 200;
    var cls = fps > budget ? "err" : (fps > budget * 0.8 ? "warn" : "");
    host.appendChild(section("速率与预算", fps ? fps + " 帧/秒" : "未轮询", [
      row("电机轮询", poll), row("IMU 设备", devHz), row("IMU 显示", dispHz), row("界面推送", uiHz),
      hint("每台电机每轮 3 帧；当前 " + mock.motors.length + " 台 = " + (mock.motors.length * 3) + " 帧/轮。"),
      hint("总线占用 " + fps + " / " + budget + " 帧/秒", cls),
      hint("轮询只影响状态回读速度；控制指令始终即时下发。")
    ], true));

    var list = U.el("div", "mlist");
    mock.motors.forEach(function (m) {
      var it = U.el("div", "mitem" + (m.online ? " online" : "") + (UI.sel === m.id ? " active" : ""));
      it.appendChild(U.el("span", "dot"));
      it.appendChild(U.el("span", "nm", "#" + m.id + " " + m.name));
      it.appendChild(U.el("span", "meta", m.proto));
      it.onclick = function () { UI.sel = m.id; UI.tab = "状态"; UI.renderSidebar(); UI.renderContext(); };
      list.appendChild(it);
    });
    var bb = U.el("div", "btnrow");
    var bscan = U.el("button", "ghost", "扫描"); bscan.onclick = function () { mock.scan(); };
    var badd = U.el("button", "ghost", "＋ 电机"); badd.onclick = function () {
      var id = 1; while (mock.find(id)) id++;
      mock.motors.push(new APP.Motor({ id: id, name: "新电机" + id, proto: "V44", note: "", gear: 1, dir: 1,
        E0: null, E4: 0, limMinDeg: -90, limMaxDeg: 90, defaultPosDeg: 0 }));
      UI.sel = id; UI.tab = "设置";
      store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); }); store.save(); mock.start(store.cfg);
      UI.renderSidebar(); UI.renderContext(); log.ok("已新增电机 #" + id + "，请在右侧『设置』改参数");
    };
    var bdel = U.el("button", "ghost", "删除选中"); bdel.onclick = function () {
      if (UI.sel == null) { log.warn("先选中一台电机"); return; }
      var i = mock.motors.findIndex(function (x) { return x.id === UI.sel; });
      if (i < 0) return;
      var nm = mock.motors[i].name;
      mock.motors.splice(i, 1); UI.sel = null;
      store.cfg.motors = mock.motors.map(function (x) { return U.clone(x); }); store.save(); mock.start(store.cfg);
      UI.renderSidebar(); UI.renderContext(); log.warn("已删除电机 " + nm);
    };
    bb.appendChild(bscan); bb.appendChild(badd); bb.appendChild(bdel);
    host.appendChild(section("电机", mock.motors.length + " 台", [list, bb,
      hint("点一台进右侧『选中设备』：状态 / 控制 / 设置（型号、ID、减速比、方向、备注）/ 安全 / 标定 / 原始。")
    ], true));

    var il = U.el("div", "mlist");
    (mock.imus || []).forEach(function (im) {
      var it = U.el("div", "mitem online");
      it.appendChild(U.el("span", "dot"));
      it.appendChild(U.el("span", "nm", im.name + " · " + im.role));
      it.appendChild(U.el("span", "meta", "1000 Hz"));
      it.onclick = function () { UI.sel = "imu:" + im.id; UI.tab = "状态"; UI.renderContext(); };
      il.appendChild(it);
    });
    host.appendChild(section("IMU", (mock.imus || []).length + " 台", [il,
      hint("两路独立串口全速 1000 Hz（板上）；界面只取降频快照。曲线可切到 IMU 姿态/角速度。")
    ], false));

    var baseSel = U.el("select");
    [["fixed", "固定（世界水平）"], ["imu", "跟随底座 IMU"], ["manual", "手动欧拉角"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0];
      if (cfg.robot.baseMode === o[0]) op.selected = true;
      baseSel.appendChild(op);
    });
    baseSel.onchange = function () { cfg.robot.baseMode = baseSel.value; store.save(); log.info("基座姿态：" + baseSel.options[baseSel.selectedIndex].text); };
    host.appendChild(section("关节与 3D", (cfg.robot.joints || []).length + " 关节", [
      row("基座姿态", baseSel),
      hint("默认固定，便于通用化；IMU 前期待验证。P3 在这里加关节树编辑与建模模式。")
    ], false));

    var gp = cfg.inputs.gamepad;
    host.appendChild(section("输入映射", gp.enabled ? "已启用" : "未启用", [
      hint("手柄：" + gp.model), hint("连接：" + gp.link),
      hint("P4 做实装：独立控制器设置页，映射表存 JSON。")
    ], false));
  };

  function kvRow(label, valueId) {
    var r = U.el("div", "row");
    r.appendChild(U.el("label", null, label));
    var v = U.el("div", "v", "—"); v.id = valueId;
    r.appendChild(v);
    return r;
  }

  UI.renderContext = function () {
    var host = U.$("#ctxBody"), title = U.$("#ctxTitle");
    host.innerHTML = "";
    var m = (typeof UI.sel === "number") ? mock.find(UI.sel) : null;
    var im = (typeof UI.sel === "string" && UI.sel.indexOf("imu:") === 0)
      ? mock.imus.filter(function (x) { return x.id === UI.sel.slice(4); })[0] : null;
    if (!m && !im) {
      title.textContent = "未选择";
      host.appendChild(hint("点左侧『电机』列表里任意一台，这里显示并编辑它的参数；点『IMU』列表可看 IMU 数据。"));
      return;
    }
    if (im) {
      title.textContent = im.name;
      var ci = U.el("div", "card");
      ci.appendChild(U.el("h4", null, "IMU 实时（模拟）"));
      ci.appendChild(kvRow("Roll °", "imu_roll"));
      ci.appendChild(kvRow("Pitch °", "imu_pitch"));
      ci.appendChild(kvRow("Yaw °", "imu_yaw"));
      ci.appendChild(kvRow("角速度 °/s", "imu_gyr"));
      host.appendChild(ci);
      host.appendChild(hint("型号 " + im.model + " · UUID " + im.uuid + " · 板上 1000 Hz，界面 20 Hz 快照"));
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
      var inp = U.el("input"); inp.type = "number"; inp.step = "1"; inp.value = U.fmt(m.angle(), 2);
      var br = U.el("div", "btnrow");
      var go = U.el("button", "primary", "移动到该角度");
      go.onclick = function () { mock.moveTo(m.id, parseFloat(inp.value)); };
      var st = U.el("button", "ghost", "停止"); st.onclick = function () { mock.stop(m.id); };
      var def = U.el("button", "ghost", "移动到默认位置"); def.onclick = function () { mock.goDefault(m.id); };
      var dis = U.el("button", "danger", "失能"); dis.onclick = function () { mock.disable(m.id); };
      br.appendChild(go); br.appendChild(st); br.appendChild(def); br.appendChild(dis);
      var card = U.el("div", "card");
      card.appendChild(U.el("h4", null, "位置控制"));
      card.appendChild(row("目标 °", inp));
      card.appendChild(br);
      card.appendChild(hint("急停保持中时，这里的运动指令会被拦截。"));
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
      var fName = field("名称", m.name);
      var fId = field("ID", m.id, "number");
      var fProto = U.el("select");
      ["V3", "V43", "V44"].forEach(function (p) { var o = U.el("option", null, p); o.value = p; if (m.proto === p) o.selected = true; fProto.appendChild(o); });
      f.appendChild(row("协议", fProto));
      var fGear = field("减速比", m.gear, "number", "1");
      var fDir = U.el("select");
      [[1, "+1"], [-1, "−1"]].forEach(function (d) { var o = U.el("option", null, d[1]); o.value = d[0]; if (m.dir === d[0]) o.selected = true; fDir.appendChild(o); });
      f.appendChild(row("方向", fDir));
      var fNote = field("备注", m.note || "");
      var fMin = field("限位最小 °", m.limMinDeg, "number", "0.5");
      var fMax = field("限位最大 °", m.limMaxDeg, "number", "0.5");
      var fDef = field("默认位置 °", m.defaultPosDeg, "number", "0.5");
      var apply = U.el("button", "primary", "应用设置");
      apply.onclick = function () {
        var newId = parseInt(fId.value, 10) || m.id;
        mock.applyMotorCfg(m.id, {
          name: fName.value.trim() || m.name, id: newId, proto: fProto.value,
          gear: Math.max(1, parseInt(fGear.value, 10) || 1),
          dir: parseInt(fDir.value, 10) === -1 ? -1 : 1,
          note: fNote.value.trim(),
          limMinDeg: parseFloat(fMin.value), limMaxDeg: parseFloat(fMax.value),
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
      host.appendChild(hint("改完点『应用设置』；点顶栏『保存』才会写进导出文件。"));
    }

    if (UI.tab === "安全") {
      var mn = U.el("input"); mn.type = "number"; mn.value = m.limMinDeg == null ? "" : m.limMinDeg;
      var mx = U.el("input"); mx.type = "number"; mx.value = m.limMaxDeg == null ? "" : m.limMaxDeg;
      var sv = U.el("button", "primary", "保存限位");
      sv.onclick = function () { mock.setLimits(m.id, parseFloat(mn.value), parseFloat(mx.value)); UI.renderSidebar(); };
      var card3 = U.el("div", "card");
      card3.appendChild(U.el("h4", null, "软件限位（发送前拦截 + 运行中监控）"));
      card3.appendChild(row("最小 °", mn)); card3.appendChild(row("最大 °", mx));
      var bb2 = U.el("div", "btnrow"); bb2.appendChild(sv); card3.appendChild(bb2);
      host.appendChild(card3);
    }

    if (UI.tab === "标定") {
      var x = U.el("input"); x.type = "number"; x.value = "0";
      var z = U.el("button", "primary", "设为零点");
      z.onclick = function () { mock.setZero(m.id, parseFloat(x.value)); UI.renderContext(); };
      var c3 = U.el("div", "card");
      c3.appendChild(U.el("h4", null, "零点（当前位置标定为输入值）"));
      c3.appendChild(row("输入值 °", x));
      var b3 = U.el("div", "btnrow"); b3.appendChild(z); c3.appendChild(b3);
      host.appendChild(c3);
      var c4 = U.el("div", "card");
      c4.appendChild(U.el("h4", null, "上电位置 / 默认位置"));
      c4.appendChild(kvRow("上电位置", "live_rest"));
      c4.appendChild(kvRow("默认位置", "live_def"));
      var b4 = U.el("div", "btnrow");
      var mr = U.el("button", "ghost", "记录机械臂上电位置"); mr.onclick = function () { mock.markRest(m.id); UI.renderContext(); };
      var sd = U.el("button", "ghost", "设置当前位置为默认位置"); sd.onclick = function () { mock.setDefault(m.id); UI.renderContext(); };
      var gd = U.el("button", "primary", "移动到默认位置"); gd.onclick = function () { mock.goDefault(m.id); };
      b4.appendChild(mr); b4.appendChild(sd); b4.appendChild(gd);
      c4.appendChild(b4);
      host.appendChild(c4);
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
      set("live_angle", U.fmt(m.angle(), 2) + "°");
      set("live_online", m.online ? "在线" : "离线");
      set("live_raw", U.fmt(m.raw, 2) + "°");
      set("live_cur", U.fmt(m.current, 2) + " A");
      set("live_temp", U.fmt(m.temp, 1) + " ℃");
      set("live_lim", (m.limMinDeg == null ? "—" : m.limMinDeg) + " ~ " + (m.limMaxDeg == null ? "—" : m.limMaxDeg) + "°");
      set("live_alarm", m.alarm || "无");
      set("live_rest", m.restDeg == null ? "未标定" : U.fmt(m.restDeg, 2) + "°（" + (m.restDegDate || "") + "）");
      set("live_def", m.defaultPosDeg == null ? "—" : U.fmt(m.defaultPosDeg, 2) + "°");
    } else if (typeof UI.sel === "string" && UI.sel.indexOf("imu:") === 0) {
      var im = mock.imus.filter(function (x) { return x.id === UI.sel.slice(4); })[0];
      if (!im) return;
      set("imu_roll", U.fmt(im.roll, 2));
      set("imu_pitch", U.fmt(im.pitch, 2));
      set("imu_yaw", U.fmt(im.yaw, 2));
      set("imu_gyr", U.fmt(im.gx, 2) + " / " + U.fmt(im.gy, 2) + " / " + U.fmt(im.gz, 2));
    }
  };

  /* ================= 曲线 ================= */
  function Chart(cv) {
    this.cv = cv; this.ctx = cv.getContext("2d");
    this.buf = {}; this.max = 900;
    this.colors = ["#3ea6ff", "#3ecf8e", "#f5a524", "#c792ea", "#ff7b72", "#7ee787", "#79c0ff", "#ffa657"];
    this.unit = "mpos";
    this.sel = {};
  }
  Chart.prototype.resize = function () {
    var dpr = window.devicePixelRatio || 1, r = this.cv.getBoundingClientRect();
    this.cv.width = Math.max(10, Math.floor(r.width * dpr));
    this.cv.height = Math.max(10, Math.floor(r.height * dpr));
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.draw();
  };
  Chart.prototype.channels = function (unit) {
    var out = [];
    if (unit === "mpos" || unit === "mcur" || unit === "mtmp") {
      mock.motors.forEach(function (m) {
        out.push({
          id: unit + ":" + m.id, label: "#" + m.id + " " + m.name,
          get: function () { return unit === "mpos" ? m.angle() : (unit === "mcur" ? m.current : m.temp); }
        });
      });
    } else {
      ["roll", "pitch", "yaw"].forEach(function (ax) {
        mock.imus.forEach(function (im) {
          out.push({
            id: unit + ":" + im.id + ":" + ax, label: im.role + "." + ax,
            get: function () { return im[ax]; }
          });
        });
      });
    }
    return out;
  };
  Chart.prototype.push = function () {
    var self = this;
    this.channels(this.unit).forEach(function (ch) {
      if (!self.sel[ch.id]) return;
      var b = self.buf[ch.id] = self.buf[ch.id] || [];
      b.push(ch.get());
      if (b.length > self.max) b.shift();
    });
  };
  Chart.prototype.draw = function () {
    var c = this.ctx, w = this.cv.clientWidth, h = this.cv.clientHeight;
    c.clearRect(0, 0, w, h);
    var pad = { l: 48, r: 10, t: 12, b: 18 };
    var iw = Math.max(10, w - pad.l - pad.r), ih = Math.max(10, h - pad.t - pad.b);
    var keys = Object.keys(this.buf), min = Infinity, max = -Infinity;
    keys.forEach(function (k) { this.buf[k].forEach(function (v) { if (v < min) min = v; if (v > max) max = v; }); }, this);
    if (!isFinite(min)) { min = -180; max = 180; }
    if (max - min < 1e-6) { min -= 1; max += 1; }
    var span = max - min; min -= span * 0.08; max += span * 0.08;
    c.strokeStyle = "#232a33"; c.fillStyle = "#8b98a8"; c.font = "11px Consolas,monospace"; c.lineWidth = 1;
    for (var g = 0; g <= 4; g++) {
      var y = pad.t + ih * g / 4;
      c.beginPath(); c.moveTo(pad.l, y); c.lineTo(pad.l + iw, y); c.stroke();
      c.fillText(U.fmt(max - (max - min) * g / 4, 1), 4, y + 4);
    }
    var labelMap = {};
    this.channels(this.unit).forEach(function (ch) { labelMap[ch.id] = ch.label; });
    keys.forEach(function (k, i) {
      var data = this.buf[k];
      if (!data || data.length < 2) return;
      c.strokeStyle = this.colors[i % this.colors.length];
      c.lineWidth = 1.3;
      c.beginPath();
      for (var j = 0; j < data.length; j++) {
        var x = pad.l + iw * j / (data.length - 1);
        var yy = pad.t + ih * (1 - (data[j] - min) / (max - min));
        if (j === 0) c.moveTo(x, yy); else c.lineTo(x, yy);
      }
      c.stroke();
    }, this);
    var lx = pad.l + 4;
    keys.forEach(function (k, i) {
      var label = labelMap[k] || k;
      c.fillStyle = this.colors[i % this.colors.length];
      c.fillRect(lx, 1, 8, 8);
      c.fillStyle = "#aeb9c7";
      c.fillText(label, lx + 11, 9);
      lx += c.measureText(label).width + 26;
    }, this);
    if (!keys.length) {
      c.fillStyle = "#8b98a8";
      c.fillText("在上方选择要画哪个量（可多选）", pad.l + 8, pad.t + 22);
    }
  };

  UI.renderChartCtl = function () {
    var host = U.$("#chartCtl");
    host.innerHTML = "";
    var units = [["mpos", "电机位置 °"], ["mcur", "电机电流 A"], ["mtmp", "电机温度 ℃"], ["iatt", "IMU 姿态 °"], ["igyr", "IMU 角速度 °/s"]];
    var sel = U.el("select");
    units.forEach(function (u) {
      var o = U.el("option", null, u[1]); o.value = u[0];
      if (UI.chart.unit === u[0]) o.selected = true;
      sel.appendChild(o);
    });
    sel.onchange = function () {
      UI.chart.unit = sel.value;
      UI.chart.sel = {}; UI.chart.buf = {};
      UI.chart.channels(UI.chart.unit).slice(0, 6).forEach(function (ch) { UI.chart.sel[ch.id] = true; });
      UI.renderChartCtl(); UI.chart.draw();
    };
    host.appendChild(sel);
    UI.chart.channels(UI.chart.unit).forEach(function (ch) {
      var lab = U.el("label", "chk" + (UI.chart.sel[ch.id] ? " on" : ""));
      var cb = U.el("input"); cb.type = "checkbox"; cb.checked = !!UI.chart.sel[ch.id];
      cb.onchange = function () {
        if (cb.checked) UI.chart.sel[ch.id] = true;
        else { delete UI.chart.sel[ch.id]; delete UI.chart.buf[ch.id]; }
        lab.classList.toggle("on", cb.checked);
        UI.chart.draw();
      };
      lab.appendChild(cb); lab.appendChild(document.createTextNode(ch.label));
      host.appendChild(lab);
    });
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
    var now = Date.now();
    for (var k = 0; k < 300; k++) {
      var t = (now - mock.t0) / 1000 - (300 - k) * 0.05;
      mock.motors.forEach(function (m) {
        var key = "mpos:" + m.id;
        if (!UI.chart.sel[key]) return;
        var lo = m.limMinDeg == null ? -30 : m.limMinDeg;
        var hi = m.limMaxDeg == null ? 30 : m.limMaxDeg;
        var v = lo + (hi - lo) / 2 + Math.sin(t * 0.5 + m.basePhase) * m.gain;
        var b = UI.chart.buf[key] = UI.chart.buf[key] || [];
        b.push(v); if (b.length > UI.chart.max) b.shift();
      });
    }
  }

  UI.init = function () {
    initSplitters();
    wireCollapse();
    UI.chart = new Chart(U.$("#chartCanvas"));
    UI.chart.channels("mpos").forEach(function (ch) { UI.chart.sel[ch.id] = true; });
    UI.renderChartCtl();
    if (UI.sel == null && mock.motors.length) UI.sel = mock.motors[0].id;
    seedChart();
    UI.renderSidebar();
    UI.renderContext();
    wireTopbar();
    wireLog();
    window.addEventListener("resize", function () { UI.chart.resize(); });
    bus.on("ui-tick", function () {
      UI.chart.push(); UI.chart.draw();
      U.$("#frameBadge").textContent = mock.framesPerSec + " 帧/秒";
      if (UI.tab === "状态" || UI.tab === "标定") UI.updateLive();
    });
    bus.on("motors-changed", function () {
      UI.renderChartCtl();
      setTimeout(function () { UI.chart.resize(); }, 30);
    });
    bus.on("estop-changed", function (on) {
      var b = U.$("#btnEStop"), r = U.$("#btnRelease"), al = U.$("#alarmBadge");
      b.classList.toggle("latched", on);
      b.textContent = on ? "急停保持中" : "紧急停止（保持）";
      r.classList.toggle("hidden", !on);
      al.classList.toggle("hidden", !on);
      if (on) al.textContent = "急停保持";
    });
    bus.on("log", function (it) { UI.appendLog(it); });
    bus.on("log-clear", function () { U.$("#logList").innerHTML = ""; });
    setTimeout(function () { UI.chart.resize(); }, 60);
  };

  function wireTopbar() {
    U.$("#btnSaveCfg").onclick = function () {
      store.cfg.motors = mock.motors.map(function (m) { return U.clone(m); });
      if (store.save()) log.ok("配置已保存到本机（浏览器本地存储）");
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
          store.save(); mock.attach(store.cfg); mock.start(store.cfg);
          UI.sel = null; UI.renderSidebar(); UI.renderContext();
          log.ok("配置已导入：" + f.name);
        } catch (e) { log.error("导入失败：" + e.message); }
      };
      rd.readAsText(f, "utf-8");
    };
    U.$("#btnResetLayout").onclick = resetLayout;
    U.$("#btnEStop").onclick = function () { mock.setEstop(!mock.estop); };
    U.$("#btnRelease").onclick = function () { mock.setEstop(false); };
    U.$("#btnStopDisable").onclick = function () {
      mock.motors.forEach(function (m) { mock.disable(m.id); });
      log.warn("停止（失能）：全部电机已发 0x80（模拟）");
    };
    var sw = U.$("#mockSwitch");
    sw.onchange = function () {
      if (sw.checked) {
        store.cfg.mode = "mock"; store.save();
        U.$("#busBadge").textContent = "虚拟总线运行";
        U.$("#busBadge").className = "badge ok";
        mock.start(store.cfg); log.ok("切换到虚拟数据");
      } else {
        U.$("#busBadge").textContent = "真机未接通";
        U.$("#busBadge").className = "badge warn";
        APP.real.start(); sw.checked = true;
      }
    };
  }

  function wireLog() {
    U.$("#logLevel").onchange = function () { UI.renderLogAll(); };
    U.$("#logFilter").oninput = function () { UI.renderLogAll(); };
    U.$("#logClear").onclick = function () { log.clear(); log.info("日志已清空"); };
  }
})(window.APP);
