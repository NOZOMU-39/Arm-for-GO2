/* input.js — 输入映射与点动（键盘 / 鼠标 / 手柄）
 * 参照游戏里的键鼠与手柄设置：一张动作表，每个动作绑一个键、一个手柄按钮或一根轴的方向；
 * 运行时按住连续点动（频率取 inputs.jog.rateHz），急停保持中一律拦截。
 * 映射存配置 inputs.map，与平台无关；手柄插 Jetson 时吃同一张表。
 */
(function (APP) {
  "use strict";
  var store = APP.store, mock = APP.mock, log = APP.log, bus = APP.bus;

  var KEY_LABEL = {
    Space: "空格", ShiftLeft: "左Shift", ShiftRight: "右Shift", ControlLeft: "左Ctrl", ControlRight: "右Ctrl",
    AltLeft: "左Alt", AltRight: "右Alt", ArrowUp: "上", ArrowDown: "下", ArrowLeft: "左", ArrowRight: "右",
    Enter: "回车", Escape: "Esc", Tab: "Tab", Backspace: "退格", CapsLock: "Caps",
    Minus: "减号", Equal: "等号", BracketLeft: "左方括号", BracketRight: "右方括号", Semicolon: "分号", Quote: "引号",
    Comma: "逗号", Period: "句号", Slash: "斜杠", Backquote: "反引号"
  };
  /* 列头已经写了「手柄」，键帽只给按键名，不加括号里的位置说明 */
  var PAD_BTN = ["A", "B", "X", "Y", "LB", "RB", "LT", "RT", "Back", "Start", "LS", "RS", "十字上", "十字下", "十字左", "十字右", "Home"];
  var PAD_AXIS = ["LX", "LY", "RX", "RY", "LT", "RT"];

  var pressedKeys = {};
  var pressedMouse = {};
  var capturing = null;
  var captureBase = null;
  var captureReadyAt = 0;
  var padState = { connected: false, id: "", buttons: [], axes: [] };
  /* Jetson 侧手柄（/dev/input/js0）经 SSE 推来的原始事件：让 Windows 界面也能做按键绑定 */
  var remotePad = { connected: false, id: "Jetson 手柄 (/dev/input/js0)", buttons: [], axes: [], last: 0 };
  var activeSet = {};
  var edgeSeen = {};
  var lastPress = {};
  var jogAcc = {};
  var jogLogged = {};
  var jogReal = { id: null, dir: 0 };   // 真机点动只发 start/stop，不逐帧发位置
  var rafId = null;
  var lastT = 0;

  function cfg() { return store.cfg.inputs; }
  function motors() { return mock.motors.slice(); }

  /* ---------- 动作表 ---------- */
  /* 动作表与型号无关：点动只分正反，作用在「当前选中电机」；换电机另有动作 */
  function actions() {
    var list = [];
    list.push({ id: "jog:+", label: "点动+", desc: "当前电机正方向连续转", group: "动作" });
    list.push({ id: "jog:-", label: "点动-", desc: "当前电机反方向连续转", group: "动作" });
    list.push({ id: "fast", label: "加速", desc: "按住时步长乘倍率", group: "动作" });
    list.push({ id: "prevMotor", label: "切换↑", desc: "当前电机换上一台（ID 从大到小）", group: "动作" });
    list.push({ id: "nextMotor", label: "切换↓", desc: "当前电机换下一台（ID 从小到大）", group: "动作" });
    list.push({ id: "estopToggle", label: "锁定/解除锁定", desc: "短按双击切换：双击锁定，再双击解除锁定（其它安全锁导致的锁定也一并解除）", group: "动作" });
    list.push({ id: "stopDisable", label: "停止(失能)", desc: "短按双击：全部电机失能", group: "动作" });
    list.push({ id: "goDefault", label: "回到默认位置", desc: "按电机编号从后往前依次回到默认位置", group: "动作" });
    return list;
  }
  function actionById(id) { return actions().filter(function (a) { return a.id === id; })[0]; }

  /* ---------- 触发方式（单击 / 双击 / 长按） ---------- */
  var EDGE_ACTIONS = ["nextMotor", "prevMotor", "estopToggle", "stopDisable", "goDefault"];
  function isEdgeAction(id) { return EDGE_ACTIONS.indexOf(id) >= 0; }
  function defaultTriggers() { return { nextMotor: "click", prevMotor: "click", estopToggle: "double", stopDisable: "double", goDefault: "double" }; }
  function ensureTriggers() {
    var c = cfg(), def = defaultTriggers();
    if (!c.triggers) c.triggers = def;
    EDGE_ACTIONS.forEach(function (a) { if (!c.triggers[a]) c.triggers[a] = def[a]; });
    /* 旧默认把 goDefault 写成单击；它会让一次误碰 Y 就整臂回默认。
       迁移一次成双击；之后用户在面板里仍可自己改。 */
    if (c.triggers._migrated !== 2) {
      c.triggers._migrated = 2;
      if (c.triggers.goDefault === "click") c.triggers.goDefault = "double";
      store.save();
    }
    return c.triggers;
  }
  function triggerOf(id) { if (!isEdgeAction(id)) return "hold"; return ensureTriggers()[id] || "click"; }
  function triggerLabel(v) { return v === "double" ? "双击" : v === "hold" ? "长按" : "单击"; }
  function setTrigger(id, v) {
    if (!isEdgeAction(id)) return false;
    if (v !== "click" && v !== "double" && v !== "hold") v = "click";
    ensureTriggers()[id] = v;
    store.save(); schedulePush();
    bus.emit("input-changed", { trigger: id });
    var a = actionById(id);
    log.info("触发方式：" + (a ? a.label : id) + " → " + triggerLabel(v));
    return true;
  }

  /* ---------- 默认映射 ---------- */
  function defaultMap() {
    return {
      keyboard: { "jog:+": "KeyE", "jog:-": "KeyQ", fast: "ShiftLeft", nextMotor: "KeyN", prevMotor: "KeyB", estopToggle: "Space", stopDisable: "KeyC", goDefault: "KeyR" },
      /* 手柄默认：左摇杆上下=点动，左右=换电机；A=加速，Start=急停，Back=失能，Y=回默认位置 */
      gamepad: {
        "jog:+": { type: "axis", index: 1, dir: -1 },
        "jog:-": { type: "axis", index: 1, dir: 1 },
        fast: { type: "button", index: 0, dir: 1 },
        nextMotor: { type: "axis", index: 0, dir: 1 },
        prevMotor: { type: "axis", index: 0, dir: -1 },
        estopToggle: { type: "button", index: 9, dir: 1 },
        stopDisable: { type: "button", index: 8, dir: 1 },
        goDefault: { type: "button", index: 3, dir: 1 }
      },
      mouse: {}
    };
  }

  function ensureDeadzone() {
    var c = cfg();
    if (c.deadzoneVersion === 3) return;
    c.gamepad = c.gamepad || {};
    var v = Number(c.gamepad.deadzone);
    /* 默认 0.15→0.28 仍偏灵敏，再迁一次到 0.35；用户手动调过的值（如 0.45/0.50）保留 */
    if (!isFinite(v) || Math.abs(v - 0.15) < 1e-6 || Math.abs(v - 0.28) < 1e-6) c.gamepad.deadzone = 0.35;
    c.deadzoneVersion = 3;
    store.save();
  }

  function gamepadMapUnsafe(map) {
    var g = (map && map.gamepad) || {};
    var a = g["jog:+"], b = g["jog:-"];
    function badAxis(x) { return x && x.type === "axis" && (Number(x.index) === 4 || Number(x.index) === 5); }
    if (badAxis(a) || badAxis(b)) return true;
    return !!(a && b && a.type === "axis" && b.type === "axis" &&
      Number(a.index) === Number(b.index) && Number(a.dir) === Number(b.dir));
  }

  function ensureMap() {
    var c = cfg();
    ensureDeadzone();
    /* 2026-11-11：旧配置里 rateHz=30 会在界面一连上就推回 Jetson，把板上刚改好的 10 Hz 又覆盖掉。 */
    var j = c.jog || (c.jog = {});
    if (j.rateMigrated !== 2) {
      if (!isFinite(Number(j.rateHz)) || Number(j.rateHz) === 30) j.rateHz = 10;
      j.rateMigrated = 2;
      store.save();
    }
    /* 2026-11-12：加速模型改为「基础 10°/s，倍率 1–5，上限 50°/s」；旧的倍率值一律回到 1。 */
    if (j.modelVersion !== 3) {
      if (!isFinite(Number(j.baseDps)) || Number(j.baseDps) <= 0) j.baseDps = 10;
      if (!isFinite(Number(j.maxDps)) || Number(j.maxDps) < Number(j.baseDps)) j.maxDps = 50;
      j.fastMul = 1;
      j.modelVersion = 3;
      store.save();
    }
    var broken = !c.map || !c.map.keyboard || !c.map.gamepad || !c.map.mouse || !c.map.keyboard["jog:+"];
    if (broken) {
      c.map = defaultMap(); c.mapVersion = 2; store.save();
    } else if (c.mapVersion !== 2) {
      /* 只迁移一次：旧版按电机逐条绑定、急停/解除/全停三个动作合并成双击切换 */
      var k = c.map.keyboard;
      if (k.estop || k.estopReset || k.stopAll || !k.estopToggle || !k.goDefault) c.map = defaultMap();
      c.mapVersion = 2; store.save();
    }
    /* 扳机（轴 4/5）静止值是 -1、按下往 +1 走，绑定方向必须是正向，否则静止时就算“已按下”。
       2026-11-12 用户报「不按加速反而更快」就是旧映射里 fast 绑成 LT 且 dir=-1 造成的。 */
    var trigFixed = 0;
    if (c.map && c.map.gamepad) {
      Object.keys(c.map.gamepad).forEach(function (a) {
        var b = c.map.gamepad[a];
        if (b && b.type === "axis" && (Number(b.index) === 4 || Number(b.index) === 5) && Number(b.dir) !== 1) {
          b.dir = 1; trigFixed += 1;
        }
      });
    }
    if (trigFixed) {
      store.save();
      schedulePush();
      log.warn("已纠正扳机绑定方向 " + trigFixed + " 处（扳机静止为 -1，必须按正向触发）");
    }
    if (gamepadMapUnsafe(c.map)) {
      /* 2026-11-11 事故：点动+/- 被绑成 LT-（扳机静止值 -1），点动永远有效；
         失能后下一帧又发速度。检测到这种映射直接恢复手柄默认，不让它再上线。 */
      c.map.gamepad = defaultMap().gamepad;
      store.save();
      log.error("检测到不安全的点动手柄映射（扳机或同轴同向），已恢复手柄默认映射；请重新绑定左摇杆");
    }
    ensureTriggers();
    return c.map;
  }
  if (APP.store && APP.store.cfg) ensureMap();   /* 脚本先于 store 装载时先跳过，init 时还会补 */

  /* ---------- 标签 ---------- */
  function keyLabel(code) {
    if (!code) return "未绑定";
    if (KEY_LABEL[code]) return KEY_LABEL[code];
    if (code.indexOf("Key") === 0) return code.slice(3);
    if (code.indexOf("Digit") === 0) return code.slice(5);
    if (/^F[0-9]+$/.test(code)) return code;
    return code;
  }
  /* 列头已经写了「手柄」，键帽里不再重复这两个字 */
  function padBtnName(i) { return PAD_BTN[i] || ("按钮" + i); }
  function padAxisName(i) { return PAD_AXIS[i] || ("轴" + i); }
  function padLabel(b) {
    if (!b) return "未绑定";
    if (b.type === "button") return padBtnName(b.index);
    var glyph;
    if (b.index === 0 || b.index === 2) glyph = b.dir < 0 ? "←" : "→";
    else if (b.index === 1 || b.index === 3) glyph = b.dir < 0 ? "↑" : "↓";
    else if (b.index === 4 || b.index === 5) glyph = "";   /* 扳机只有“按下”一个方向 */
    else glyph = b.dir < 0 ? "−" : "+";
    return padAxisName(b.index) + glyph;
  }
  function mouseLabel(b) { return b == null ? "未绑定" : ({ 1: "中键", 3: "侧键1", 4: "侧键2" }[b] || ("鼠标" + b)); }
  function bindingText(actionId) {
    var m = ensureMap(), out = [];
    if (m.keyboard[actionId]) out.push({ dev: "keyboard", text: keyLabel(m.keyboard[actionId]) });
    if (m.gamepad[actionId]) out.push({ dev: "gamepad", text: padLabel(m.gamepad[actionId]) });
    if (m.mouse[actionId] != null) out.push({ dev: "mouse", text: mouseLabel(m.mouse[actionId]) });
    return out;
  }

  /* ---------- 绑定 / 解绑 ---------- */
  function bind(actionId, device, value) {
    var m = ensureMap();
    if (device === "gamepad" && actionId.indexOf("jog:") === 0 && value && value.type === "axis") {
      if (Number(value.index) === 4 || Number(value.index) === 5) {
        log.error("点动不能绑定扳机（LT/RT）：扳机回弹值会让点动一直有效，已拒绝");
        return false;
      }
      var other = actionId === "jog:+" ? "jog:-" : "jog:+";
      var ob = m.gamepad[other];
      if (ob && ob.type === "axis" && Number(ob.index) === Number(value.index) && Number(ob.dir) === Number(value.dir)) {
        log.error("点动+和点动-不能绑到同一轴、同一方向，已拒绝");
        return false;
      }
    }
    if (device === "keyboard") m.keyboard[actionId] = value;
    else if (device === "gamepad") m.gamepad[actionId] = value;
    else if (device === "mouse") m.mouse[actionId] = value;
    store.save();
    schedulePush();
    bus.emit("input-changed", { actionId: actionId, device: device });
    var a = actionById(actionId);
    log.ok("已绑定：" + (a ? a.label : actionId) + "  ←  " + (device === "keyboard" ? keyLabel(value) : device === "gamepad" ? padLabel(value) : mouseLabel(value)));
    return true;
  }
  function unbind(actionId, device) {
    var m = ensureMap();
    if (device === "keyboard") delete m.keyboard[actionId];
    else if (device === "gamepad") delete m.gamepad[actionId];
    else if (device === "mouse") delete m.mouse[actionId];
    store.save();
    schedulePush();
    bus.emit("input-changed", { actionId: actionId, device: device });
    var a = actionById(actionId);
    log.info("已解绑：" + (a ? a.label : actionId));
  }
  function clearAll() {
    var c = cfg();
    c.map = defaultMap();
    store.save();
    schedulePush();
    bus.emit("input-changed", { reset: true });
    log.warn("输入映射已恢复默认");
  }

  /* ---------- 捕获 ---------- */
  function startCapture(actionId, device) {
    capturing = { actionId: actionId, device: device };
    captureBase = null;
    captureReadyAt = performance.now() + 300;   /* 先等手柄状态稳定，再取基线；不拿“当前已按住”当输入 */
    bus.emit("input-capture", capturing);
    var tip = device === "gamepad" ? "手柄按钮，或推一下摇杆" : "键盘按键，或鼠标中键 / 侧键（Esc 取消）";
    log.info("请按下要绑定的" + tip);
    /* 绑定期先把手柄动作从 Jetson 上摘掉，避免推杆绑定时机械臂真的动作 */
    if (device === "gamepad") schedulePush();
  }
  function cancelCapture() {
    if (!capturing) return;
    capturing = null;
    captureBase = null;
    bus.emit("input-capture", null);
    schedulePush();   /* 还原完整映射 */
  }

  /* ---------- 键盘 ---------- */
  function isTyping(e) {
    var t = e.target;
    if (!t) return false;
    var tag = (t.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || t.isContentEditable;
  }
  window.addEventListener("keydown", function (e) {
    if (capturing && (capturing.device === "keyboard" || capturing.device === "kb")) {
      e.preventDefault();
      if (e.code === "Escape") { cancelCapture(); return; }
      bind(capturing.actionId, "keyboard", e.code);
      cancelCapture();
      return;
    }
    if (isTyping(e)) return;
    pressedKeys[e.code] = true;
    // 被映射到动作的键要吃掉浏览器默认行为（左右键滚动、空格翻页等）；
    // 没被映射的键不拦，输入框里也照常打字。
    if (e.code === "Space" || actionsForInput("keyboard", e.code).length) e.preventDefault();
    if (!e.repeat) edgeFromInput("keyboard", e.code);
  }, true);
  window.addEventListener("keyup", function (e) {
    delete pressedKeys[e.code];
    actionsForInput("keyboard", e.code).forEach(function (a) { releaseAction(a, "keyboard"); });
  }, true);
  window.addEventListener("blur", function () { pressedKeys = {}; pressedMouse = {}; });

  /* ---------- 鼠标（只收中键/侧键，左右键留给三维操作） ---------- */
  window.addEventListener("mousedown", function (e) {
    if (capturing && (capturing.device === "mouse" || capturing.device === "kb")) {
      if (e.button === 0 || e.button === 2) { log.warn("左键/右键留给三维操作，请用中键或侧键"); return; }
      e.preventDefault();
      bind(capturing.actionId, "mouse", e.button);
      cancelCapture();
      return;
    }
    if (e.button === 1 || e.button === 3 || e.button === 4) { pressedMouse[e.button] = true; edgeFromInput("mouse", e.button); }
  }, true);
  window.addEventListener("mouseup", function (e) {
    delete pressedMouse[e.button];
    actionsForInput("mouse", e.button).forEach(function (a) { releaseAction(a, "mouse"); });
  }, true);

  /* ---------- 手柄 ---------- */
  function remotePadEvent(obj) {
    if (!obj) return;
    if (obj.connected === false) {
      remotePad.connected = false;
      return;
    }
    var i;
    if (obj.kind === "button") {
      i = Number(obj.index); if (!(i >= 0)) return;
      while (remotePad.buttons.length <= i) remotePad.buttons.push({ pressed: false, value: 0 });
      remotePad.buttons[i] = { pressed: !!Number(obj.value), value: Number(obj.value) ? 1 : 0 };
    } else if (obj.kind === "axis") {
      i = Number(obj.index); if (!(i >= 0)) return;
      while (remotePad.axes.length <= i) remotePad.axes.push(0);
      remotePad.axes[i] = Number(obj.value) || 0;
    } else {
      return;
    }
    remotePad.connected = true;
    remotePad.last = performance.now();
    /* 接收器插在 Jetson 上时浏览器看不到手柄，绑定只能靠这里推来的变化事件。
       不看基线：只认“按下 / 推过阈值”的这一刻——绑定开始前已经按住的键不会再产生事件，不会误绑。 */
    if (capturing && capturing.device === "gamepad" && performance.now() >= captureReadyAt) {
      if (obj.kind === "button" && Number(obj.value)) {
        if (bind(capturing.actionId, "gamepad", { type: "button", index: i, dir: 1 })) cancelCapture();
      } else if (obj.kind === "axis") {
        var av = remotePad.axes[i];
        var thr = Math.max(0.6, (Number(cfg().gamepad.deadzone) || 0.35) + 0.3);
        if (Math.abs(av) > thr) {
          if (bind(capturing.actionId, "gamepad", { type: "axis", index: i, dir: av > 0 ? 1 : -1 })) cancelCapture();
        }
      }
    }
  }

  function pollPad() {
    var pads = (navigator.getGamepads && navigator.getGamepads()) || [];
    var pad = null;
    for (var i = 0; i < pads.length; i++) { if (pads[i] && pads[i].connected) { pad = pads[i]; break; } }
    if (!pad && remotePad.connected) {
      /* 无本地手柄时用 Jetson 推来的原始状态；按钮/轴索引已按浏览器布局转换 */
      pad = { id: remotePad.id, connected: true, remote: true, buttons: remotePad.buttons, axes: remotePad.axes };
    }
    if (!pad) {
      if (padState.connected) { padState.connected = false; padState.id = ""; padState.buttons = []; padState.axes = []; log.warn("手柄已断开"); }
      return null;
    }
    if (!padState.connected) { padState.connected = true; padState.id = pad.id || "标准手柄"; log.ok("手柄已连接：" + padState.id); }
    padState.buttons = pad.buttons.map(function (b) { return b ? b.value : 0; });
    padState.axes = pad.axes.slice();
    /* 远程手柄（接收器在 Jetson）的绑定走 remotePadEvent，那边是事件驱动；
       这里只处理本机浏览器能看到的手柄，避免用稀疏数组取基线把远程绑定卡死。 */
    if (capturing && capturing.device === "gamepad" && !pad.remote) {
      var now = performance.now();
      if (now < captureReadyAt) return pad;
      /* 第一次采样只做基线：必须“从基线发生变化”才算用户输入。
         旧实现直接看“当前哪个轴非零”，扳机静止在 -1 时会立刻绑成 LT-，
         导致点动常开；这是 2026-11-11 #3 失控的直接原因。 */
      if (!captureBase) {
        if (pad.axes.length < 4 || pad.buttons.length < 8) return pad;  /* 远程手柄的轴/键还没铺满，先别取基线 */
        captureBase = {
          buttons: pad.buttons.map(function (b) { return !!(b && b.pressed); }),
          axes: pad.axes.slice()
        };
        return pad;
      }
      var bi2 = -1;
      for (var bi = 0; bi < pad.buttons.length; bi++) {
        if (!captureBase.buttons[bi] && pad.buttons[bi] && pad.buttons[bi].pressed) { bi2 = bi; break; }
      }
      if (bi2 >= 0) {
        if (bind(capturing.actionId, "gamepad", { type: "button", index: bi2, dir: 1 })) cancelCapture();
        return pad;
      }
      var dz = Math.max(0.2, Number(cfg().gamepad.deadzone) || 0.28);
      var bestAi = -1, bestDelta = 0, bestV = 0;
      for (var ai = 0; ai < pad.axes.length; ai++) {
        var v = Number(pad.axes[ai]) || 0;
        var base = Number(captureBase.axes[ai]) || 0;
        var d = Math.abs(v - base);
        if (d > bestDelta) { bestDelta = d; bestAi = ai; bestV = v; }
      }
      /* 必须从基线明显变化，且当前已过死区；取变化最大的轴，而不是像旧实现那样取第一个。 */
      if (bestAi >= 0 && bestDelta > 0.5 && Math.abs(bestV) > Math.max(0.6, dz + 0.3)) {
        if (bind(capturing.actionId, "gamepad", { type: "axis", index: bestAi, dir: bestV > 0 ? 1 : -1 })) cancelCapture();
      }
    }
    return pad;
  }

  /* ---------- 动作判定 ---------- */
  var axisHold = {};
  var axisLatch = {};
  function axisAllowed(pad, index) {
    /* 同一根摇杆 X/Y 互斥，且必须回正后才能换方向：0/1=左杆，2/3=右杆 */
    var pairMap = { 0: 1, 1: 0, 2: 3, 3: 2 };
    var pair = pairMap[index];
    if (pair == null) return true;
    var key = Math.min(index, pair);
    var dz = Number(cfg().gamepad.deadzone) || 0.35;
    var a = Math.abs((pad.axes && pad.axes[index]) || 0);
    var b = Math.abs((pad.axes && pad.axes[pair]) || 0);
    if (a <= dz * 0.4 && b <= dz * 0.4) { delete axisLatch[key]; return true; }
    var latched = axisLatch[key];
    if (latched == null) {
      if (Math.max(a, b) <= dz) return true;
      latched = Math.abs(a - b) < 1e-9 ? (index === 1 || index === 3 ? index : pair) : (a > b ? index : pair);
      axisLatch[key] = latched;
    }
    return index === latched;
  }
  function sourceActive(device, binding, pad, key) {
    if (binding == null) return false;
    if (device === "keyboard") return !!pressedKeys[binding];
    if (device === "mouse") return !!pressedMouse[binding];
    if (device === "gamepad") {
      if (!pad) return false;
      /* 手柄接收器在 Jetson 上时，执行归 gamepad_node，界面只做显示/绑定；
         否则界面和 node 会各执行一遍，切电机/点动互相打架。 */
      if (pad.remote) return false;
      if (binding.type === "button") return !!(pad.buttons[binding.index] && pad.buttons[binding.index].pressed);
      if (!axisAllowed(pad, binding.index)) return false;
      var v = pad.axes[binding.index] || 0;
      var dz = Number(cfg().gamepad.deadzone) || 0.35;
      var off = Math.max(0.20, dz * 0.8);   /* 2026-11-11 修正：0.35 倍太低，摇杆停在 0.2 仍锁存；改为死区 80% */
      var k = key || ("pad:" + binding.index + ":" + binding.dir);
      var on = !!axisHold[k];
      if (binding.dir < 0) { if (v < -dz) on = true; else if (v > -off) on = false; }
      else { if (v > dz) on = true; else if (v < off) on = false; }
      axisHold[k] = on;
      return on;
    }
    return false;
  }
  function padActive(pad) {
    var m = ensureMap().gamepad || {}, out = {};
    Object.keys(m).forEach(function (a) { if (sourceActive("gamepad", m[a], pad, a)) out[a] = true; });
    return out;
  }
  function computeActive(pad) {
    var m = ensureMap(), out = {};
    Object.keys(m.keyboard).forEach(function (a) { if (sourceActive("keyboard", m.keyboard[a], pad)) out[a] = true; });
    Object.keys(m.gamepad).forEach(function (a) { if (sourceActive("gamepad", m.gamepad[a], pad)) out[a] = true; });
    Object.keys(m.mouse).forEach(function (a) { if (sourceActive("mouse", m.mouse[a], pad)) out[a] = true; });
    return out;
  }
  function cycleMotor(dir) {
    var ms = motors(); if (!ms.length) return;
    var ids = ms.map(function (m) { return m.id; });
    var cur = (typeof APP.ui.sel === "number") ? ids.indexOf(APP.ui.sel) : -1;
    var idx = (cur + dir + ms.length) % ms.length;
    APP.ui.sel = ms[idx].id; APP.ui.selKind = null; APP.ui.selNode = null; APP.ui.tab = "状态";
    APP.ui.renderSidebar(); APP.ui.renderContext();
    log.info("输入映射选中电机：#" + ms[idx].id + " " + ms[idx].name);
  }
  /* 某个设备上的某个输入触发了哪些动作（一个输入可能被绑到多个动作） */
  function actionsForInput(dev, value) {
    var m = ensureMap(), map = m[dev] || {}, out = [];
    Object.keys(map).forEach(function (a) {
      var b = map[a];
      if (dev === "keyboard" && b === value) out.push(a);
      else if (dev === "mouse" && b === value) out.push(a);
    });
    return out;
  }
  var holdTimers = {};
  var HOLD_MS = 2000;
  function pressAction(a, dev) {
    if (!isEdgeAction(a)) { fireEdge(a); return; }
    var trig = triggerOf(a);
    if (trig === "double") {
      var key = dev + ":" + a, now = performance.now();
      if (lastPress[key] && now - lastPress[key] <= 900) { lastPress[key] = 0; fireEdge(a); }
      else lastPress[key] = now;
    } else if (trig === "hold") {
      var hk = dev + ":" + a;
      if (holdTimers[hk]) return;
      holdTimers[hk] = setTimeout(function () { delete holdTimers[hk]; fireEdge(a); }, HOLD_MS);
    } else {
      fireEdge(a);
    }
  }
  function releaseAction(a, dev) {
    var hk = dev + ":" + a;
    if (holdTimers[hk]) { clearTimeout(holdTimers[hk]); delete holdTimers[hk]; }
  }
  function edgeFromInput(dev, value) {
    actionsForInput(dev, value).forEach(function (a) { pressAction(a, dev); });
  }

  var lastSwitchAt = 0;
  function fireEdge(a) {
    // 遥控够用即可：切换电机加 180ms 冷却，键盘长按/手柄抖杆都不会连续跳台
    if (a === "nextMotor" || a === "prevMotor") {
      var now = performance.now();
      if (now - lastSwitchAt < 180) return;
      lastSwitchAt = now;
    }
    if (a === "estopToggle") {
      var on = !mock.estop;
      mock.setEstop(on);
      log.warn(on ? "已锁定：输入映射触发" : "已解除锁定：输入映射解除");
    } else if (a === "stopDisable") {
      mock.motors.forEach(function (m) { mock.disable(m.id); });
      log.warn("停止（失能）：输入映射触发，全部失能指令已下发，等待逐台确认");
    } else if (a === "goDefault") {
      mock.goDefaultAllSeq(1000);
    } else if (a === "nextMotor") cycleMotor(1);
    else if (a === "prevMotor") cycleMotor(-1);
  }

  /* ---------- 点动循环 ---------- */
  function tick(t) {
    rafId = requestAnimationFrame(tick);
    if (!lastT) lastT = t;
    var dt = Math.min(0.2, (t - lastT) / 1000);
    lastT = t;
    var pad = pollPad();
    var act = computeActive(pad);
    /* 手柄没有事件可听，只能在这里判边沿；键盘与鼠标在按下事件里已经处理过。
       注意必须只看手柄这一路的输入：act 是键盘/鼠标/手柄合并后的结果，拿它判会让键盘按一下也触发一次手柄动作 */
    var pAct = padActive(pad);
    ["nextMotor", "prevMotor", "goDefault", "estopToggle", "stopDisable"].forEach(function (a) {
      if (!(ensureMap().gamepad || {})[a]) return;
      if (pAct[a] && !edgeSeen[a]) { edgeSeen[a] = true; pressAction(a, "gamepad"); }
      if (!pAct[a] && edgeSeen[a]) { delete edgeSeen[a]; releaseAction(a, "gamepad"); }
    });
    activeSet = act;
    applyJog(act, dt);
  }

  function applyJog(act, dt) {
    var c = cfg();
    var jog = c.jog || {};
    var rate = Math.max(1, Number(jog.rateHz) || 10);
    var step = Math.max(0.01, Number(jog.stepDeg) || 1);
    /* 基础 10°/s；按住加速键乘倍率（1–5）；两者都受 maxDps（默认 50）上限约束。 */
    var baseDps = Math.max(0.5, Number(jog.baseDps) || 10);
    var maxDps = Math.max(baseDps, Number(jog.maxDps) || 50);
    var fMul = Math.min(5, Math.max(1, Number(jog.fastMul) || 1));
    var speedDps = Math.min(maxDps, act.fast ? baseDps * fMul : baseDps);
    var mul = speedDps / baseDps;
    var per = dt * rate;
    var jogKeys = Object.keys(act).filter(function (a) { return a.indexOf("jog:") === 0; });
    if (APP.real && APP.real.active) {
      // 真机：按住/松开只切换一次速度命令，由 core 的 jogStart/jogStop
      // 每 100 ms 刷新 0xA2 并在松手时重发 stop-hold。
      var mid = currentMotorId();
      var dir = 0;
      if (jogKeys.length && mid != null) dir = jogKeys[0] === "jog:+" ? 1 : -1;
      if (dir && (jogReal.id !== mid || jogReal.dir !== dir)) {
        if (jogReal.id != null) APP.jogStop(jogReal.id);
        if (APP.jogStart(mid, dir, speedDps)) { jogReal.id = mid; jogReal.dir = dir; }
        else { jogReal.id = mid; jogReal.dir = dir; }   // 启动失败也别每帧重试刷日志
      } else if (!dir && jogReal.id != null) {
        APP.jogStop(jogReal.id);
        jogReal.id = null; jogReal.dir = 0;
      }
      return;
    }
    Object.keys(act).forEach(function (a) {
      if (a.indexOf("jog:") !== 0) return;
      var mid = currentMotorId();
      if (mid == null) return;
      var dir = a === "jog:+" ? 1 : -1;
      jogAcc[a] = (jogAcc[a] || 0) + per;
      var n = Math.floor(jogAcc[a]);
      if (n <= 0) return;
      jogAcc[a] -= n;
      var res = mock.jogBy(mid, dir * step * mul * n);
      var key = "move" + mid;
      if (res === "estop") {
        if (!jogLogged.estop) { log.error("已锁定：点动被拦截（先解除锁定）"); jogLogged.estop = true; }
      } else if (res === "limit") {
        if (!jogLogged["lim" + mid]) { log.warn("电机 #" + mid + " 已到软限位，点动停止"); jogLogged["lim" + mid] = true; }
      } else if (res === "offline") {
        if (!jogLogged["off" + mid]) { log.error("电机 #" + mid + " 离线，点动无效"); jogLogged["off" + mid] = true; }
      } else if (!jogLogged[key]) {
        log.info("点动中：电机 #" + mid + " " + (dir > 0 ? "正转" : "反转") + "，每步 " + (step * mul).toFixed(2) + "°，" + rate + " Hz");
        jogLogged[key] = true;
      }
    });
    if (!Object.keys(act).some(function (a) { return a.indexOf("jog:") === 0; })) jogLogged = {};
  }

  /* 点动作用在「当前选中电机」：没选就用第一台 */
  function currentMotorId() {
    var ms = motors();
    if (!ms.length) return null;
    if (typeof APP.ui.sel === "number" && mock.find(APP.ui.sel)) return APP.ui.sel;
    return ms[0].id;
  }

  /* ---------- 实时状态刷新（面板在就更新） ---------- */
  function syncLive() {
    var nodes = document.querySelectorAll("[data-input-live]");
    if (!nodes.length) return;
    Array.prototype.forEach.call(nodes, function (n) {
      var k = n.getAttribute("data-input-live");
      if (k === "pad") n.textContent = padState.connected ? ("已连接 · " + (padState.id || "手柄")) : "未连接（插上后自动识别）";
      else if (k === "axes") {
        var a = padState.axes || [];
        n.textContent = ["LX", "LY", "RX", "RY", "LT", "RT"].map(function (nm, i) {
          return nm + " " + (a[i] == null ? 0 : a[i]).toFixed(2);
        }).join("   ");
      } else if (k === "sync") {
        n.textContent = syncState.msg;
      } else if (k === "motor") {
        var mid = currentMotorId();
        var m = mid == null ? null : mock.find(mid);
        n.textContent = m ? ("当前电机：#" + m.id + " " + m.name) : "当前电机：（未选）";
      } else if (k === "active") {
        var ids = Object.keys(activeSet);
        n.textContent = ids.length ? ids.map(function (id) { var a2 = actionById(id); return a2 ? a2.label : id; }).join("  +  ") : "（无）";
      } else if (k === "capture") {
        var a3 = capturing ? actionById(capturing.actionId) : null;
        n.textContent = capturing ? ("正在等输入：" + (a3 ? a3.label : capturing.actionId) + "，Esc 取消") : "";
      }
    });
  }

  /* ---------- 同步到 Jetson ---------- */
  var syncTimer = null;
  var syncState = { ok: null, msg: "未同步", at: 0 };
  function syncCfg() {
    var c = cfg();
    if (!c.sync) c.sync = { port: 8899 };
    if (c.sync.port == null) c.sync.port = 8899;
    return c.sync;
  }
  /* 地址 = 连接页里填的 Jetson 地址；真机桥模式下取 hello 里的 jetson 主机名 */
  function syncUrl() {
    var host = (APP.store.cfg.transport && APP.store.cfg.transport.host || "").trim();
    if (!host && APP.real && APP.real.active && APP.real.jetson) {
      host = String(APP.real.jetson).split(":")[0];
    }
    if (!host) return null;
    if (!(APP.ui && APP.ui.connected === true) && !(APP.real && APP.real.active)) return null;
    return "http://" + host + ":" + (syncCfg().port || 8899);
  }
  function syncEmit() { bus.emit("input-sync", syncState); syncLive(); }
  function pushMap() {
    var base0 = syncUrl();
    if (!base0) { syncState = { ok: null, msg: "未连接 Jetson", at: Date.now() }; syncEmit(); return; }
    syncState = { ok: null, msg: "同步中…", at: Date.now() }; syncEmit();
    var url = base0 + "/api/input-map";
    var body = JSON.stringify(snapshotMap());
    fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: body })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function () {
        syncState = { ok: true, msg: "已同步到 Jetson（" + new Date().toLocaleTimeString() + "）", at: Date.now() };
        log.ok("输入映射已自动同步到 Jetson：" + base0);
        syncEmit();
      })
      .catch(function (e) {
        syncState = { ok: false, msg: "同步失败：" + e.message + "（Jetson 侧服务没开或地址不对）", at: Date.now() };
        log.warn("输入映射推送失败：" + e.message + "；先确认 Jetson 上已运行 tools/input_map_sync/server.py");
        syncEmit();
      });
  }
  function schedulePush() {
    if (!syncUrl()) return;
    if (syncTimer) clearTimeout(syncTimer);
    syncTimer = setTimeout(pushMap, 400);
  }

  bus.on("conn-changed", function (e) {
    if (e && e.connected) { if (syncTimer) clearTimeout(syncTimer); syncTimer = setTimeout(pushMap, 300); }
  });

  var MAP_SCHEMA = "armgo2.input-map.v1";
  /* 绑定期间 Jetson 侧仍按自己的映射独立执行：用户为了绑「点动+」去推摇杆，机械臂会真的动。
     因此捕获手柄输入时，先给 Jetson 推一份只留安全动作的临时映射，绑完 / 取消立刻还原。
     保留急停类，是为了万一真出事，手柄上的锁定与停止失能仍然可用。 */
  var CAPTURE_KEEP = ["estopToggle", "stopDisable"];
  function captureSafeMap() {
    var m = ensureMap(), out = { keyboard: {}, mouse: {}, gamepad: {} };
    CAPTURE_KEEP.forEach(function (a) {
      ["keyboard", "mouse", "gamepad"].forEach(function (d) {
        if (m[d] && m[d][a] != null) out[d][a] = m[d][a];
      });
    });
    return out;
  }
  function snapshotMap() {
    var c = cfg();
    return {
      schema: MAP_SCHEMA,
      savedAt: new Date().toISOString(),
      jog: { stepDeg: c.jog.stepDeg, rateHz: c.jog.rateHz, baseDps: c.jog.baseDps, maxDps: c.jog.maxDps, fastMul: c.jog.fastMul },
      /* 界面上已去掉“键鼠/手柄”开关：映射一律生效，同步给 Jetson 的也恒为启用，
         避免旧配置里残留的 enabled=false 让手柄在板上被一直忽略。 */
      gamepad: { enabled: true, deadzone: c.gamepad.deadzone },
      keyboard: { enabled: true },
      mouse: { enabled: true },
      triggers: JSON.parse(JSON.stringify(ensureTriggers())),
      map: (capturing && capturing.device === "gamepad") ? captureSafeMap() : ensureMap()
    };
  }
  function exportMap() {
    var data = snapshotMap();
    var blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "armgo2-input-map.json";
    document.body.appendChild(a); a.click(); a.remove();
    log.ok("输入映射已导出：armgo2-input-map.json（给 Jetson 侧独立程序用，与本界面无关也能执行）");
    return data;
  }
  function importMap(file, cb) {
    var rd = new FileReader();
    rd.onload = function () {
      var data = null;
      try { data = JSON.parse(rd.result); } catch (e) { cb({ ok: false, error: "不是合法 JSON" }); return; }
      if (!data || data.schema !== MAP_SCHEMA || !data.map || !data.map.keyboard) { cb({ ok: false, error: "不是本界面的输入映射文件（schema=" + (data && data.schema) + "）" }); return; }
      var c = cfg();
      c.jog = Object.assign({}, c.jog, data.jog || {});
      if (data.gamepad) { c.gamepad.deadzone = data.gamepad.deadzone; }
      c.map = data.map;
      ensureMap();
      if (data.triggers) { var tg = ensureTriggers(); EDGE_ACTIONS.forEach(function (a) { if (data.triggers[a]) tg[a] = data.triggers[a]; }); }
      store.save();
      schedulePush();
      bus.emit("input-changed", { imported: true });
      log.ok("输入映射已导入（" + (data.map.keyboard ? Object.keys(data.map.keyboard).length : 0) + " 个键盘绑定）");
      cb({ ok: true });
    };
    rd.onerror = function () { cb({ ok: false, error: "读取文件失败" }); };
    rd.readAsText(file);
  }

  var IN = APP.input = {
    actions: actions,
    actionById: actionById,
    bindingText: bindingText,
    bind: bind,
    unbind: unbind,
    clearAll: clearAll,
    defaultMap: defaultMap,
    ensureMap: ensureMap,
    startCapture: startCapture,
    cancelCapture: cancelCapture,
    captureInfo: function () { return capturing; },
    triggerOf: triggerOf,
    setTrigger: setTrigger,
    triggerLabel: triggerLabel,
    edgeActions: function () { return EDGE_ACTIONS.slice(); },
    defaultTriggers: defaultTriggers,
    keyLabel: keyLabel,
    padLabel: padLabel,
    mouseLabel: mouseLabel,
    padState: function () { return padState; },
    remotePadEvent: remotePadEvent,
    active: function () { return activeSet; },
    state: function () { return { pad: padState, active: Object.keys(activeSet), capture: capturing, map: ensureMap(), jog: cfg().jog, edgeSeen: JSON.parse(JSON.stringify(edgeSeen)), lastPress: JSON.parse(JSON.stringify(lastPress)), t: performance.now() }; },
    snapshotMap: snapshotMap,
    syncLive: syncLive,
    syncPush: pushMap,
    syncSchedule: schedulePush,
    syncState: function () { return syncState; },
    syncCfg: syncCfg,
    exportMap: exportMap,
    importMap: importMap,
    testHold: function (ids, seconds) {
      var act = {};
      (ids || []).forEach(function (id) { act[id] = true; });
      applyJog(act, Math.max(0, Number(seconds) || 0));
      return true;
    },
    computeActive: function () { return computeActive(pollPad()); },
    fire: function (actionId) { var a = actionById(actionId); if (a) fireEdge(actionId); return !!a; },
    doubleMs: 900,
    testPress: function (actionId, on) {
      if (on) activeSet[actionId] = true; else delete activeSet[actionId];
      return Object.keys(activeSet);
    },
    init: function () {
      ensureMap();
      if (!rafId) { lastT = 0; rafId = requestAnimationFrame(tick); }
      if (!IN._liveTimer) IN._liveTimer = setInterval(syncLive, 250);
    }
  };

  /* 核心层点动：按增量改目标角，不逐帧刷日志 */
  if (mock && !mock.jogBy) {
    mock.jogBy = function (id, deg) {
      var m = this.find(id);
      if (!m) return "missing";
      if (this.estop) return "estop";
      if (!m.online) return "offline";
      var cur = (m.targetOut == null) ? m.angle() : m.targetOut;
      var tgt = cur + deg;
      if (m.limMinDeg != null && tgt < m.limMinDeg) tgt = m.limMinDeg;
      if (m.limMaxDeg != null && tgt > m.limMaxDeg) tgt = m.limMaxDeg;
      if (!m.inLimit(tgt)) return "limit";
      m.targetOut = tgt;
      return "ok";
    };
  }
})(window.APP);
