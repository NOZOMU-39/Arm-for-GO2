/* inputui.js — 输入映射面板（游戏键鼠/手柄设置那种）
 * 左边一张动作表，右边设备开关、点动参数与手柄实时测试；点键帽即可重新绑定，右键清除。
 */
(function (APP) {
  "use strict";
  var U = APP.util, store = APP.store, log = APP.log, bus = APP.bus;

  /* 键盘与鼠标合成一列「键鼠」；手柄一列；第三列是触发方式 */
  function devices() { return [{ id: "kb", name: "键鼠" }, { id: "gamepad", name: "手柄" }]; }
  function labelOf(dev, actionId) {
    var IN = APP.input, m = IN.ensureMap();
    if (dev === "gamepad") return IN.padLabel(m.gamepad[actionId]);
    if (m.keyboard[actionId]) return IN.keyLabel(m.keyboard[actionId]);
    if (m.mouse[actionId] != null) return IN.mouseLabel(m.mouse[actionId]);
    return "未绑定";
  }
  function hasBind(dev, actionId) {
    var m = APP.input.ensureMap();
    if (dev === "gamepad") return !!m.gamepad[actionId];
    return !!m.keyboard[actionId] || m.mouse[actionId] != null;
  }

  function triggerCell(a) {
    var IN = APP.input;
    if (IN.edgeActions().indexOf(a.id) < 0) return U.el("span", "inp-trig-fixed", "按住");
    var sel = U.el("select", "inp-trig");
    [["click", "单击"], ["double", "双击"], ["hold", "长按"]].forEach(function (o) {
      var op = U.el("option", null, o[1]); op.value = o[0]; sel.appendChild(op);
    });
    sel.value = IN.triggerOf(a.id);
    sel.title = "这个功能要按几下 / 按多久触发；长按约 2 秒";
    sel.onchange = function () { IN.setTrigger(a.id, sel.value); };
    return sel;
  }

  function panel() {
    var IN = APP.input, ci = store.cfg.inputs;
    var wrap = U.el("div", "inp");
    /* 2026-11-12：去掉“键鼠 / 手柄”两个启用勾选。它们只是本地执行开关，
       实际使用中一直全开，留着反而会因残留的关闭状态把手柄静默关掉。 */

    var cols = U.el("div", "inp-cols");
    var left = U.el("div", "inp-left");
    var grid = U.el("div", "inp-grid");
    var hdr = U.el("div", "inp-hrow");
    hdr.appendChild(U.el("div", "inp-hact", "动作"));
    devices().forEach(function (d) { hdr.appendChild(U.el("div", "inp-hcell", d.name)); });
    hdr.appendChild(U.el("div", "inp-hcell", "触发方式"));
    grid.appendChild(hdr);

    var cells = [];
    var acts = IN.actions();
    acts.forEach(function (a) {
        var row = U.el("div", "inp-row");
        var nm = U.el("div", "inp-act");
        nm.appendChild(U.el("div", "inp-actname", a.label));
        nm.title = a.desc ? (a.label + "：" + a.desc) : a.label;
        row.appendChild(nm);
        devices().forEach(function (d) {
          var btn = U.el("button", "kcap" + (hasBind(d.id, a.id) ? "" : " empty"));
          btn.textContent = hasBind(d.id, a.id) ? labelOf(d.id, a.id) : "未绑定";
          btn.title = "左键重新绑定（键盘按键或鼠标中键/侧键），右键清除";
          btn.onclick = function () { IN.startCapture(a.id, d.id); markCapture(a.id, d.id); };
          btn.oncontextmenu = function (ev) { ev.preventDefault(); IN.unbind(a.id, d.id); };
          row.appendChild(btn);
          cells.push({ btn: btn, dev: d.id, action: a.id });
        });
        row.appendChild(triggerCell(a));
        grid.appendChild(row);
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
        var seen = {};
        [["keyboard", m.keyboard], ["mouse", m.mouse]].forEach(function (pair) {
          var map = pair[1] || {};
          Object.keys(map).forEach(function (a) {
            var k = "mouse:" + map[a];
            (seen[k] = seen[k] || []).push(a);
          });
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
    card0.appendChild(U.el("div", "inp-note", "只做配置；连上 Jetson 后自动同步。导出 JSON 仅作备份或换机；手柄执行不依赖本界面。"));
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
    /* 统一格式：名称 + 滑动条 + 可直接编辑的数字框（两处联动） */
    function sliderRow(label, opt) {
      var r = U.el("div", "row inp-slide");
      r.appendChild(U.el("label", null, label));
      var range = U.el("input", "inp-range"); range.type = "range";
      var num = U.el("input", "inp-num"); num.type = "number";
      [range, num].forEach(function (el) { el.min = opt.min; el.max = opt.max; el.step = opt.step; });
      function clamp(v) {
        var x = Number(v);
        if (!isFinite(x)) x = opt.value;
        return Math.max(opt.min, Math.min(opt.max, x));
      }
      function show(v) {
        var x = clamp(v);
        range.value = x;
        num.value = x.toFixed(opt.digits);
      }
      range.oninput = function () { var v = clamp(range.value); num.value = v.toFixed(opt.digits); opt.onSet(v); };
      num.onchange = function () { var v = clamp(num.value); show(v); opt.onSet(v); };
      r.appendChild(range);
      r.appendChild(num);
      if (opt.unit) r.appendChild(U.el("span", "inp-unit", opt.unit));
      show(opt.value);
      card1.appendChild(r);
      return r;
    }
    card1.appendChild(U.el("div", "inp-note", "基础速度 10°/s，按住加速键按倍率提速，最高 50°/s（倍率 5 倍正好到顶）。"));
    sliderRow("加速倍率", {
      min: 1, max: 5, step: 0.1, digits: 1, unit: "×", value: Number(ci.jog.fastMul) || 1,
      onSet: function (v) {
        ci.jog.fastMul = Math.round(v * 10) / 10;
        store.save();
        if (IN.syncSchedule) IN.syncSchedule();
      }
    });
    sliderRow("摇杆死区", {
      min: 0.05, max: 0.6, step: 0.01, digits: 2, unit: "", value: Number(ci.gamepad && ci.gamepad.deadzone) || 0.35,
      onSet: function (v) {
        ci.gamepad = ci.gamepad || {};
        ci.gamepad.deadzone = Math.round(v * 100) / 100;
        store.save();
        if (IN.syncSchedule) IN.syncSchedule();
      }
    });
    card1.appendChild(U.el("div", "inp-note", "死区越大越不灵敏：推过死区才算按下，退回死区的六成才算松开。斜推只认一个方向；一旦拨动，必须回正到中心后才能换方向（不能从上直接转到右）。Jetson 手柄同样生效，改完约 1 秒同步到板上；切换电机另有 180ms 冷却。"));
    right.appendChild(card1);

    /* 手柄测试 */
    var card2 = U.el("div", "inp-card wide");
    card2.appendChild(U.el("div", "inp-cardtitle", "手柄测试"));
    var padLine = U.el("div", "inp-line"); padLine.setAttribute("data-input-live", "pad"); card2.appendChild(padLine);
    var axLine = U.el("div", "inp-line mono"); axLine.setAttribute("data-input-live", "axes"); card2.appendChild(axLine);
    card2.appendChild(U.el("div", "inp-note", "A=下方键 / B=右侧键 / X=左侧键 / Y=上方键；LB、RB=肩键；LT、RT=扳机；Start=菜单 / Back=视图；LS、RS=摇杆按下。"));
    card2.appendChild(U.el("div", "inp-note", "安全：绑定前先松开所有键和摇杆；点动只能绑左/右摇杆，不能绑 LT/RT（扳机静止值不为 0，会让点动常开）。"));
    card2.appendChild(U.el("div", "inp-note", "接收器插 Jetson 时，这里也能绑定；读数来自 Jetson 推送，执行由 gamepad_node 独立完成。"));
    right.appendChild(card2);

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
