/* inputui.js — 输入映射面板（游戏键鼠/手柄设置那种）
 * 左边一张动作表，右边设备开关、点动参数与手柄实时测试；点键帽即可重新绑定，右键清除。
 */
(function (APP) {
  "use strict";
  var U = APP.util, store = APP.store, log = APP.log, bus = APP.bus;

  function devices() { return [{ id: "keyboard", name: "键盘" }, { id: "gamepad", name: "手柄" }, { id: "mouse", name: "鼠标" }]; }
  function labelOf(dev, actionId) {
    var IN = APP.input, m = IN.ensureMap();
    if (dev === "keyboard") return IN.keyLabel(m.keyboard[actionId]);
    if (dev === "gamepad") return IN.padLabel(m.gamepad[actionId]);
    return IN.mouseLabel(m.mouse[actionId]);
  }
  function hasBind(dev, actionId) {
    var m = APP.input.ensureMap();
    if (dev === "keyboard") return !!m.keyboard[actionId];
    if (dev === "gamepad") return !!m.gamepad[actionId];
    return m.mouse[actionId] != null;
  }

  function panel() {
    var IN = APP.input, ci = store.cfg.inputs;
    var wrap = U.el("div", "inp");
    var head = U.el("div", "inp-tabs");
    devices().forEach(function (d) {
      var lab = U.el("label", "inp-chip" + ((ci[d.id] && ci[d.id].enabled !== false) ? " on" : ""));
      var cb = U.el("input"); cb.type = "checkbox"; cb.checked = !(ci[d.id] && ci[d.id].enabled === false);
      cb.onchange = function () {
        ci[d.id] = ci[d.id] || {}; ci[d.id].enabled = cb.checked;
        lab.classList.toggle("on", cb.checked);
        store.save();
        log.info("输入设备 " + d.name + "：" + (cb.checked ? "启用" : "停用"));
      };
      lab.appendChild(cb);
      lab.appendChild(document.createTextNode(d.name));
      head.appendChild(lab);
    });
    wrap.appendChild(head);

    var cols = U.el("div", "inp-cols");
    var left = U.el("div", "inp-left");
    var grid = U.el("div", "inp-grid");
    var hdr = U.el("div", "inp-hrow");
    hdr.appendChild(U.el("div", "inp-hact", "动作"));
    devices().forEach(function (d) { hdr.appendChild(U.el("div", "inp-hcell", d.name)); });
    grid.appendChild(hdr);

    var cells = [];
    var groups = [{ id: "点动", label: "点动（作用于当前选中电机）" }, { id: "速度", label: "速度" }, { id: "安全", label: "安全" }, { id: "选择", label: "选择" }];
    var acts = IN.actions();
    groups.forEach(function (gg) {
      var g = gg.id;
      var rows = acts.filter(function (a) { return a.group === g; });
      if (!rows.length) return;
      var gh = U.el("div", "inp-group", gg.label);
      grid.appendChild(gh);
      rows.forEach(function (a) {
        var row = U.el("div", "inp-row");
        row.appendChild(U.el("div", "inp-act", a.label));
        devices().forEach(function (d) {
          var btn = U.el("button", "kcap" + (hasBind(d.id, a.id) ? "" : " empty"));
          btn.textContent = hasBind(d.id, a.id) ? labelOf(d.id, a.id) : "未绑定";
          btn.title = "左键重新绑定，右键清除";
          btn.onclick = function () { IN.startCapture(a.id, d.id); markCapture(a.id, d.id); };
          btn.oncontextmenu = function (ev) { ev.preventDefault(); IN.unbind(a.id, d.id); };
          row.appendChild(btn);
          cells.push({ btn: btn, dev: d.id, action: a.id });
        });
        grid.appendChild(row);
      });
    });
    left.appendChild(grid);

    function refreshCells() {
      cells.forEach(function (c) {
        var on = hasBind(c.dev, c.action);
        c.btn.textContent = on ? labelOf(c.dev, c.action) : "未绑定";
        c.btn.classList.toggle("empty", !on);
        var cap = IN.captureInfo();
        c.btn.classList.toggle("wait", !!(cap && cap.actionId === c.action && cap.device === c.dev));
      });
      refreshConflicts();
    }
    function markCapture(actionId, dev) {
      cells.forEach(function (c) {
        c.btn.classList.toggle("wait", c.action === actionId && c.dev === dev);
      });
    }
    bus.on("input-changed", refreshCells);
    bus.on("input-capture", refreshCells);

    /* 冲突检测 */
    var conflictBox = U.el("div", "inp-conflict");
    left.appendChild(conflictBox);
    function refreshConflicts() {
      conflictBox.innerHTML = "";
      var m = IN.ensureMap();
      var msgs = [];
      devices().forEach(function (d) {
        if (d.id === "gamepad") return;
        var map = m[d.id] || {}, seen = {};
        Object.keys(map).forEach(function (a) {
          var k = String(d.id === "keyboard" ? map[a] : map[a]);
          if (d.id === "gamepad") k = JSON.stringify(map[a]);
          (seen[k] = seen[k] || []).push(a);
        });
        Object.keys(seen).forEach(function (k) {
          if (seen[k].length < 2) return;
          var names = seen[k].map(function (a) { var x = IN.actionById(a); return x ? x.label : a; });
          msgs.push(d.name + " 绑定重复：" + names.join(" / "));
        });
      });
      if (msgs.length) {
        conflictBox.appendChild(U.el("div", "inp-warn", "有 " + msgs.length + " 处冲突，同一输入绑了多个动作："));
        msgs.forEach(function (s) { conflictBox.appendChild(U.el("div", "inp-warnline", "· " + s)); });
      }
    }

    var right = U.el("div", "inp-right");

    /* 配置文件：本界面只做配置，执行交给 Jetson 侧独立程序 */
    var card0 = U.el("div", "inp-card");
    card0.appendChild(U.el("div", "inp-cardtitle", "配置文件"));
    card0.appendChild(U.el("div", "inp-note", "本面板只负责配置。手柄接收器插在 Jetson 上时，由 Jetson 侧独立程序直接读手柄控臂，不依赖这个界面；把下面这份 JSON 拷过去即可。"));
    var expBtn = U.el("button", "ghost", "导出映射 JSON");
    expBtn.onclick = function () { IN.exportMap(); };
    var impBtn = U.el("button", "ghost", "导入映射 JSON");
    var fileIn = document.createElement("input");
    fileIn.type = "file"; fileIn.accept = ".json,application/json"; fileIn.style.display = "none";
    fileIn.onchange = function () {
      var f = fileIn.files && fileIn.files[0];
      if (!f) return;
      IN.importMap(f, function (res) {
        if (!res.ok) { log.error("导入失败：" + res.error); return; }
        refreshCells();
      });
      fileIn.value = "";
    };
    impBtn.onclick = function () { fileIn.click(); };
    var cbtn = U.el("div", "inp-btns"); cbtn.appendChild(expBtn); cbtn.appendChild(impBtn);
    card0.appendChild(cbtn);
    card0.appendChild(fileIn);
    right.appendChild(card0);

    /* 点动参数 */
    var card1 = U.el("div", "inp-card");
    card1.appendChild(U.el("div", "inp-cardtitle", "点动参数"));
    function numRow(label, val, step, onSet, unit) {
      var r = U.el("div", "row");
      r.appendChild(U.el("label", null, label));
      var i = U.el("input"); i.type = "number"; i.step = step || "1"; i.value = val;
      i.onchange = function () { onSet(parseFloat(i.value) || 0); };
      r.appendChild(i);
      if (unit) r.appendChild(U.el("span", "inp-unit", unit));
      card1.appendChild(r);
      return i;
    }
    numRow("步长", ci.jog.stepDeg, "0.1", function (v) { ci.jog.stepDeg = Math.max(0.01, v); store.save(); }, "°");
    numRow("连发频率", ci.jog.rateHz, "1", function (v) { ci.jog.rateHz = Math.max(1, v); store.save(); }, "Hz");
    numRow("加速倍率", ci.jog.fastMul, "0.5", function (v) { ci.jog.fastMul = Math.max(1, v); store.save(); }, "×");
    numRow("手柄死区", (ci.gamepad && ci.gamepad.deadzone) || 0.15, "0.05", function (v) { ci.gamepad.deadzone = Math.max(0.02, Math.min(0.6, v)); store.save(); });
    right.appendChild(card1);

    /* 手柄测试 */
    var card2 = U.el("div", "inp-card");
    card2.appendChild(U.el("div", "inp-cardtitle", "手柄测试"));
    var padLine = U.el("div", "inp-line"); padLine.setAttribute("data-input-live", "pad"); card2.appendChild(padLine);
    var axLine = U.el("div", "inp-line mono"); axLine.setAttribute("data-input-live", "axes"); card2.appendChild(axLine);
    card2.appendChild(U.el("div", "inp-note", "接收器插在 Jetson 上就是标准 HID（/dev/input/js0），这张表与平台无关。"));
    right.appendChild(card2);

    /* 实时 */
    var card3 = U.el("div", "inp-card");
    card3.appendChild(U.el("div", "inp-cardtitle", "实时状态"));
    var motorLine = U.el("div", "inp-line"); motorLine.setAttribute("data-input-live", "motor"); card3.appendChild(motorLine);
    var liveLine = U.el("div", "inp-line"); liveLine.setAttribute("data-input-live", "active"); card3.appendChild(liveLine);
    var capLine = U.el("div", "inp-line wait"); capLine.setAttribute("data-input-live", "capture"); card3.appendChild(capLine);
    right.appendChild(card3);

    /* 按钮 */
    var btns = U.el("div", "inp-btns");
    var reset = U.el("button", "ghost", "恢复默认映射");
    reset.onclick = function () { IN.clearAll(); refreshCells(); };
    btns.appendChild(reset);
    right.appendChild(btns);

    cols.appendChild(left);
    cols.appendChild(right);
    wrap.appendChild(cols);
    setTimeout(refreshCells, 0);
    return wrap;
  }

  APP.inputUI = { panel: panel };
})(window.APP);
