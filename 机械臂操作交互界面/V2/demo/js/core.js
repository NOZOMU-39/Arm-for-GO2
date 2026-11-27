/* core.js — 配置 / 电机模型 / 虚拟总线（MockBus）
 * 纯经典脚本，file:// 直开可用，不依赖模块加载。
 */
window.APP = window.APP || {};
(function (APP) {
  "use strict";

  /* ---------- 工具 ---------- */
  var U = APP.util = {
    $: function (sel, root) { return (root || document).querySelector(sel); },
    $$: function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); },
    el: function (tag, cls, text) {
      var n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    fmt: function (v, d) {
      if (v == null || isNaN(v)) return "—";
      var s = Number(v).toFixed(d == null ? 2 : d);
      return s === "-0.00" ? "0.00" : s;
    },
    clamp: function (v, a, b) { return v < a ? a : (v > b ? b : v); },
    clone: function (o) { return JSON.parse(JSON.stringify(o)); },
    now: function () {
      var d = new Date();
      function p(n, w) { return String(n).length < (w || 2) ? ("000" + n).slice(-(w || 2)) : String(n); }
      return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()) + "." + p(d.getMilliseconds(), 3);
    },
    hex: function (arr) {
      return arr.map(function (b) { return ("0" + (b & 255).toString(16)).slice(-2).toUpperCase(); }).join(" ");
    },
    uid: function (p) { return (p || "id") + "_" + Math.random().toString(36).slice(2, 8); },
    /* 四元数 (w,x,y,z) → 显示欧拉角 [roll,pitch,yaw] 度（ZYX）。
       与 Jetson tcp_gateway.frames.quat_to_euler_deg 同一口径；pitch ±90° 是万向锁奇异点。 */
    quatEuler: function (q) {
      if (!q || q.length < 4) return null;
      var w = Number(q[0]), x = Number(q[1]), y = Number(q[2]), z = Number(q[3]);
      var n = Math.sqrt(w * w + x * x + y * y + z * z);
      if (!(n > 1e-9)) return null;
      w /= n; x /= n; y /= n; z /= n;
      var R2D = 180 / Math.PI;
      var roll = Math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y)) * R2D;
      var pitch = Math.asin(Math.max(-1, Math.min(1, 2 * (w * y - z * x)))) * R2D;
      var yaw = Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)) * R2D;
      return [roll, pitch, yaw];
    }
  };

  /* ---------- 事件总线 ---------- */
  var bus = APP.bus = {
    handlers: {},
    on: function (name, fn) { (this.handlers[name] = this.handlers[name] || []).push(fn); return fn; },
    off: function (name, fn) {
      var a = this.handlers[name] || [], i = a.indexOf(fn);
      if (i >= 0) a.splice(i, 1);
    },
    emit: function (name, payload) {
      (this.handlers[name] || []).forEach(function (fn) {
        try { fn(payload); } catch (e) { console.error("handler error", name, e); }
      });
    }
  };

  /* ---------- 日志 ---------- */
  var log = APP.log = {
    items: [],
    max: 600,
    push: function (level, text) {
      var it = { t: U.now(), level: level || "info", text: String(text) };
      this.items.push(it);
      if (this.items.length > this.max) this.items.splice(0, this.items.length - this.max);
      bus.emit("log", it);
    },
    info: function (t) { this.push("info", t); },
    ok: function (t) { this.push("ok", t); },
    warn: function (t) { this.push("warn", t); },
    error: function (t) { this.push("error", t); },
    tx: function (t) { this.push("tx", t); },
    clear: function () { this.items = []; bus.emit("log-clear"); }
  };

  /* ---------- 默认配置 ---------- */
  /* 电机档案取自现有 机械臂注册表.json（4 台：1 云台 / 2 大臂 / 3 小臂 / 4 腕） */
  var DEFAULTS = {
    version: 1,
    mode: "mock",
    transport: { type: "jetson", host: "", port: 8888, baud: 1000 },
    rates: {
      motorPollMs: 500,        /* 轮询周期：0 ms 不轮询，最小由总线预算给出 */
      imuDeviceHz: 1000,       /* 板上设备速率（只读展示：IMU 独立通道全速） */
      imuDisplayMs: 50,        /* 前端显示间隔（ms，最小 50 = 20 Hz） */
      uiPushMs: 50,            /* 界面刷新间隔（ms，最小 50 = 20 Hz；只影响画图） */
      realBridgeUrl: "http://127.0.0.1:8899",  /* 只读遥测桥(real_bridge.py)的 SSE 地址 */
      busBudgetFps: 200        /* 有线 CAN 实测总命令率上限（超出告警） */
    },
    motors: [
      { id: 1, name: "基座云台Yaw", proto: "V3", note: "X8-Pro 旧拨盘电机", gear: 6, dir: -1,
        E0: -92.97, E0Date: "2026-08-20", E4: 0, limMinDeg: -91, limMaxDeg: 91,
        defaultPosDeg: 0, restDeg: null, restDegDate: null, restStale: false, turnDeg: null, online: true },
      { id: 2, name: "大臂Pitch", proto: "V43", note: "X6-40 新 V2 电机", gear: 1, dir: 1,
        E0: null, E4: 170.01, limMinDeg: -40, limMaxDeg: 95, defaultPosDeg: 83,
        restDeg: 93.76, restDegDate: "2026-11-07", restStale: false, turnDeg: 10, online: true },
      { id: 3, name: "小臂Pitch", proto: "V43", note: "X6-40 新 V2 电机", gear: 1, dir: 1,
        E0: null, E4: 0, limMinDeg: -171.5, limMaxDeg: 77, defaultPosDeg: -166,
        restDeg: -171.46, restDegDate: "2026-11-07", restStale: false, turnDeg: 10, online: true },
      { id: 4, name: "手腕Pitch", proto: "V44", note: "X2-7 新 V4 电机", gear: 1, dir: 1,
        E0: null, E4: -0.01, limMinDeg: -124, limMaxDeg: 85, defaultPosDeg: -6.99,
        restDeg: 21.91, restDegDate: "2026-11-07", restStale: false, turnDeg: 12.78, online: true }
    ],
    imus: [
      { id: "base", name: "基座 IMU", model: "HI12S2-MI1-000", uuid: "24B4EB573C480701",
        role: "base", roleLocked: false, port: "auto", baud: 921600, rateHz: 1000,
        coord: "右-前-上（ENU）", mountNote: "X8 定子侧", enabled: true, mountedOn: "base",
        mountMap: ["+x", "+y", "+z"] },
      { id: "muzzle", name: "枪口 IMU", model: "HI12S2-MI1-000", uuid: "243173AE3CCD8701",
        role: "muzzle", roleLocked: false, port: "auto", baud: 921600, rateHz: 1000,
        coord: "右-前-上（ENU）", mountNote: "腕部/枪座", enabled: true, mountedOn: "j4",
        mountMap: ["+x", "+y", "+z"] }
    ],
    record: {
      items: [
        { kind: "motor", id: 1, param: "pos" },
        { kind: "motor", id: 2, param: "pos" },
        { kind: "motor", id: 3, param: "pos" },
        { kind: "motor", id: 4, param: "pos" },
        { kind: "imu", id: "base", param: "att" },
        { kind: "imu", id: "muzzle", param: "att" }
      ],
      note: ""
    },
    robot: {
      baseMode: "fixed",           /* 兼容旧字段，等价于 baseSource */
      baseSource: "fixed",         /* fixed | input | manual —— 基座姿态的输入选择（默认固定） */
      baseImuId: "base",           /* baseSource=input 时，姿态取自哪台 IMU */
      baseEuler: [0, 0, 0],
      pose0: [0, 0, 0, 0],   /* 上电显示姿态：画布默认竖直（各俯仰关节 0°） */
      appearance: {
        joint: { color: "#3fbf7f", rScale: 1.6, hScale: 2.0 },
        sensor: { color: "#ff8c00", size: 0.03 }
      },
      joints: [
        /* URDF 约定：关节系 z = 转轴；frame 是关节系到连杆系的固定旋转 */
        { id: "j1", name: "云台Yaw", parent: "base", type: "revolute", axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, -90, 0], fk2: true,
          zero: 0, dir: 1, motorId: 1 },
        { id: "j2", name: "大臂Pitch", parent: "j1", type: "revolute", axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, 0, 0], fk2: true,
          zero: 0, dir: 1, motorId: 2 },
        { id: "j3", name: "小臂Pitch", parent: "j2", type: "revolute", axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, 0, 0], fk2: true,
          zero: 0, dir: 1, motorId: 3 },
        { id: "j4", name: "手腕Pitch", parent: "j3", type: "revolute", axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, 0, 0], fk2: true,
          zero: 0, dir: 1, motorId: 4 }
      ],
      /* 杆（几何）与关节（运动）分开：这里只放几何，索引键 = 驱动它的关节 id */
      links: {
        j1: { len: 0.10, r: 0.06, shape: "cylinder", offset: [0, 0, 0] },
        j2: { len: 0.32, r: 0.06, shape: "cylinder", offset: [0, 0, 0] },
        j3: { len: 0.30, r: 0.05, shape: "cylinder", offset: [0, 0, 0] },
        j4: { len: 0.10, r: 0.04, shape: "cylinder", offset: [0, 0, 0], barrel: 0.13 }
      }
    },
    poses: { rest: null, def: null },
    inputs: {
      gamepad: {
        model: "WHEELTEC 多模智控手柄",
        link: "2.4G 接收器 / Type-C 有线（插 Jetson 即 /dev/input/js0）",
        deadzone: 0.28,
        enabled: true
      },
      keyboard: { enabled: true },
      mouse: { enabled: true },
      /* 按住连续点动：基础速度 10°/s，按住加速键乘 fastMul（默认 1，最大 5），总上限 maxDps=50 */
      jog: { rateHz: 10, stepDeg: 0.5, baseDps: 10, maxDps: 50, fastMul: 1 },
      /* 动作 → 绑定的映射表，首次运行由 js/input.js 生成默认值 */
      map: null,
      /* 映射同步到 Jetson：连上后自动推，端口是 Jetson 上同步服务的端口 */
      sync: { port: 8899 }
    }
  };

  var STORE_KEY = "armgo2.demo.cfg.v1";
  var store = APP.store = {
    cfg: null,
    defaults: function () { return U.clone(DEFAULTS); },
    load: function () {
      var raw = null;
      try { raw = localStorage.getItem(STORE_KEY); } catch (e) { raw = null; }
      if (!raw) { this.cfg = this.defaults(); return this.cfg; }
      try {
        var saved = JSON.parse(raw);
        var base = this.defaults();
        var merged = Object.assign(base, saved);
        /* 2026-11-11：旧版 index.html 的限位存在另一个 localStorage key（arm_motors_v1），
           demo 以前只用自己的默认 94，会把用户在旧界面设过的 95 覆盖掉。
           这里只在第一次导入旧界面的限位，原 demo 配置先备份；导入一次后打标记，
           之后用户在 demo 安全页改的值不会再被旧界面回灌（用户 2026-11-11 明确要求）。 */
        if (!merged.limitsImported) {
          try {
            var oldRaw = localStorage.getItem("arm_motors_v1");
            if (oldRaw) {
              var oldList = JSON.parse(oldRaw);
              var byId = {};
              (oldList || []).forEach(function (o) { if (o && o.id != null) byId[o.id] = o; });
              (merged.motors || []).forEach(function (m) {
                var o = byId[m.id];
                if (!o) return;
                ["limMinDeg", "limMaxDeg", "limMaxSpd", "limMaxIq"].forEach(function (k) {
                  if (o[k] !== undefined && o[k] !== null && o[k] !== "") m[k] = Number(o[k]);
                });
              });
              try {
                if (!localStorage.getItem(STORE_KEY + ".bak-before-limits-import"))
                  localStorage.setItem(STORE_KEY + ".bak-before-limits-import", raw);
              } catch (e2) {}
              merged.limitsImported = true;
              merged.limitsImportedAt = new Date().toISOString();
              log.info("已从旧版界面导入限位（arm_motors_v1），旧 demo 配置已备份");
            }
          } catch (e) { log.warn("旧版限位导入失败：" + e.message); }
        }
        /* 旧版配置也不存在时，demo 之前落盘的 94 是代码默认值，不是用户值；
           用户 2026-11-11 明确说他在安全页设的是 95。只迁移一次并备份。 */
        if (!merged.limitsImported && merged.motors) {
          var m2 = merged.motors.filter(function (x) { return Number(x.id) === 2; })[0];
          if (m2 && Number(m2.limMaxDeg) === 94) {
            m2.limMaxDeg = 95;
            merged.limitsImported = true;
            merged.limitsImportedAt = new Date().toISOString();
            try {
              if (!localStorage.getItem(STORE_KEY + ".bak-before-limits-import"))
                localStorage.setItem(STORE_KEY + ".bak-before-limits-import", raw);
            } catch (e3) {}
            log.warn("限位迁移：#2 上限从旧默认 94 恢复为用户设置 95（原配置已备份）");
          }
        }
        merged.rates = Object.assign(this.defaults().rates, saved.rates || {});
        /* 旧配置用 Hz，这里迁移到 ms；两个间隔最低 50 ms（20 Hz） */
        if (merged.rates.imuDisplayMs == null) {
          merged.rates.imuDisplayMs = Math.max(50, Math.round(1000 / Math.max(1, Number(merged.rates.imuDisplayHz) || 20)));
        }
        if (merged.rates.uiPushMs == null) {
          merged.rates.uiPushMs = Math.max(50, Math.round(1000 / Math.max(1, Number(merged.rates.uiPushHz) || 20)));
        }
        merged.rates.imuDisplayMs = U.clamp(Number(merged.rates.imuDisplayMs) || 50, 50, 60000);
        merged.rates.uiPushMs = U.clamp(Number(merged.rates.uiPushMs) || 50, 50, 60000);
        delete merged.rates.imuDisplayHz;
        delete merged.rates.uiPushHz;
        merged.robot = Object.assign(this.defaults().robot, saved.robot || {});
        merged.inputs = Object.assign(this.defaults().inputs, saved.inputs || {});
        this.cfg = merged;
        if (merged.limitsImported) {
          try { localStorage.setItem(STORE_KEY, JSON.stringify(merged)); } catch (e4) {}
        }
        if (merged.robot && !merged.robot.links) {
          var lks = {};
          (merged.robot.joints || []).forEach(function (j) {
            var sh = j.shape || {};
            var rr = Number(sh.r) || (Math.min(Number(sh.w) || 0.08, Number(sh.h) || 0.08) / 2) || 0.05;
            lks[j.id] = { len: Number(j.len) || 0.2, r: rr, shape: "cylinder", offset: [0, 0, 0] };
            if (j.barrel) lks[j.id].barrel = j.barrel;
          });
          merged.robot.links = lks;
        }

        /* 配置自愈：关节 id 去重、父关节合法、无环、每节都有杆 */
        if (merged.robot) {
          var jj = merged.robot.joints || [];
          var seenId = {};
          jj.forEach(function (j, i) {
            var id = j.id || ("j" + (i + 1));
            if (seenId[id]) { var n = 2; while (seenId[id + "_" + n]) n++; id = id + "_" + n; j._renamed = j.id; j.id = id; }
            seenId[id] = true;
            j.id = id;
          });
          var ids = {}; jj.forEach(function (j) { ids[j.id] = true; });
          jj.forEach(function (j) { if (j.parent !== "base" && !ids[j.parent]) j.parent = "base"; });
          jj.forEach(function (j) {
            var guard = {}, cur = j;
            while (cur && cur.parent && cur.parent !== "base") {
              if (guard[cur.id]) { j.parent = "base"; break; }
              guard[cur.id] = true;
              cur = jj.filter(function (x) { return x.id === cur.parent; })[0];
            }
          });
          merged.robot.links = merged.robot.links || {};
          jj.forEach(function (j) {
            if (!merged.robot.links[j.id]) {
              merged.robot.links[j.id] = { len: Number(j.len) || 0.15, r: 0.05, shape: "cylinder", offset: [0, 0, 0] };
              if (j.barrel) merged.robot.links[j.id].barrel = j.barrel;
            }
          });
        }
        if (merged.record && !merged.record.items) {
          var items = [];
          (merged.record.motorIds || []).forEach(function (id) {
            (merged.record.motorParams || []).forEach(function (p) { items.push({ kind: "motor", id: id, param: p }); });
          });
          (merged.record.imuIds || []).forEach(function (id) {
            (merged.record.imuParams || []).forEach(function (p) { items.push({ kind: "imu", id: id, param: p }); });
          });
          merged.record.items = items;
        }

      } catch (e) {
        log.warn("本地配置解析失败，已回落到默认值：" + e.message);
        this.cfg = this.defaults();
      }
      return this.cfg;
    },
    save: function (force) {
      /* 2026-11-27：场景树刚被重建（原数据不可用、当前显示的是默认模型）时，任何自动保存
         都会把默认模型永久写盘。启动路径上共有 8 处 save（app / ui / input / inputui / view3d
         的初始化副作用；2026-11-25、11-27 各出过一次事），逐个堵不可靠，这里统一拦截：
         只有用户显式动作（force=true：点「保存」或导入）才写。 */
      if (!force && APP.scene && APP.scene._lastAction === "rebuilt" && !APP.scene._rebuiltConfirmed) {
        if (!this._skipLogged) {
          this._skipLogged = true;
          log.warn("[store] 场景树是重建的（原数据不可用），已跳过自动保存；确认模型后请手动点「保存」或导入备份");
        }
        return false;
      }
      try {
        localStorage.setItem(STORE_KEY, JSON.stringify(this.cfg));
        bus.emit("saved", Date.now());
        return true;
      } catch (e) {
        log.error("配置保存失败：" + e.message);
        return false;
      }
    },
    reset: function () { this.cfg = this.defaults(); this.save(); return this.cfg; }
  };

  /* 电机配置持久化：Motor 实例是运行态，store.cfg.motors 是落盘态；
     两者不同步会导致“保存限位/设零/改默认后刷新又回旧值”。 */
  function round2(v) { return Math.round(Number(v) * 100) / 100; }

  function persistMotors() {
    var keys = ["id", "name", "proto", "note", "gear", "dir", "E0", "E0Date", "E4",
      "limMinDeg", "limMaxDeg", "limMaxSpd", "limMaxIq", "defaultPosDeg",
      "restDeg", "restDegDate", "restStale", "turnDeg"];
    store.cfg.motors = (APP.mock ? APP.mock.motors : []).map(function (m) {
      var o = {};
      keys.forEach(function (k) {
        if (m[k] === undefined) return;
        /* 角度/限位/参考位默认保存两位小数，避免把 15 位浮点写进本地配置与后续指令。 */
        o[k] = (typeof m[k] === "number" && isFinite(m[k])) ? round2(m[k]) : m[k];
      });
      return o;
    });
    return store.save();
  }

  /* ---------- 掉电确认门 fail-closed 持久化 ----------
     门是安全状态：页面刷新/浏览器重启不能因为内存归零就把门关掉。
     2026-11-20：刷新后 REAL.restGate 回到 false，用户可以在没确认上电位置时直接推杆；
     这里把“门开着”落盘，确认通过/清门时删掉，fail-closed。
     file:// 下 localStorage 可用，但隐私模式/受限环境会抛异常，读写一律 try/catch。 */
  var REST_GATE_KEY = "armgo2.restGate";
  function loadRestGate() {
    try { return localStorage.getItem(REST_GATE_KEY) === "1"; } catch (e) { return false; }
  }
  function persistRestGate(on) {
    try {
      if (on) localStorage.setItem(REST_GATE_KEY, "1");
      else localStorage.removeItem(REST_GATE_KEY);
    } catch (e) { /* 存不了就退化为仅本页内存：门本身仍拦运动，只是刷新后不恢复 */ }
  }

  /* ---------- 电机模型（含 V3/V4 角度换算，移植自现有界面口径）---------- */
  var REAL = { active: false, es: null, status: null, link: false, bridge: "", lastTelemetryMs: 0,
               cmdQueue: [], cmdBusy: false, jetsonHost: "", downloadDir: "", gamepadCtlBusy: false,
               disableWatch: {}, disableDone: {}, lastMotion: {}, rearmAt: {}, armedKnown: {},
               moveWatch: {},
               /* 掉电确认门：启动时从 localStorage 恢复（fail-closed），写入点见 persistRestGate。 */
               restGate: loadRestGate(),
               /* 安全闩锁（mode=6 + lock_reason=4）提示的节流与横幅去重。 */
               latchNoticeAt: 0, latchBannerShown: false,
               /* 网关拒收回执（SSE type=cmd_ack）：cmdRejected[seq] 10 s 过期；
                  gatewayRejectUntil 用于 seq=0 的网关级拒收，压住随后的看护误报。 */
               cmdRejected: {}, gatewayRejectUntil: 0,
               /* 同台停止帧占位导致的"本拍让路"重试计数（见 cmd_result 失败分支）。 */
               outrankRetry: {} };
  /* 启动恢复的门：UI 只在收到 rest-gate 事件时才弹确认框，第一次 status 到达后补发一次。 */
  var _restGateRestored = REAL.restGate === true;

  function Motor(cfg) {
    Object.assign(this, cfg);
    this.raw = this.initialRaw();
    this.online = cfg.online === true;   // 新加/新载入的电机先离线，等真机状态或遥测到达再置在线
    this.disabled = false;   // 0x80 后为 true；首次运动自动发 stop-hold 恢复，不再要求点「使能」
    this.current = 0;
    this.velDps = 0;
    this._lastAngle = null;
    this.temp = 32;
    this.targetOut = null;
    this.alarm = "";
    this.limMaxSpd = (cfg.limMaxSpd == null || cfg.limMaxSpd === "") ? null : Number(cfg.limMaxSpd);
    this.limMaxIq = (cfg.limMaxIq == null || cfg.limMaxIq === "") ? null : Number(cfg.limMaxIq);
    this.frames = 0;
    this.lastRx = 0;
  }
  Motor.prototype.initialRaw = function () {
    var mid = this.limMinDeg == null ? -30 : (this.limMinDeg + (this.limMaxDeg == null ? 30 : this.limMaxDeg)) / 2;
    return this.out2rot(mid);
  };
  /* out2rot：界面角度 → 固件角度 */
  Motor.prototype.out2rot = function (deg) {
    if (this.proto === "V3") return deg * this.gear * this.dir + (this.E0 == null ? 0 : this.E0);
    return (deg - (this.E4 || 0)) * this.gear * this.dir;
  };
  /* rot2out：固件角度 → 界面角度 */
  Motor.prototype.rot2out = function (raw) {
    if (this.proto === "V3") return (raw - (this.E0 == null ? 0 : this.E0)) / this.gear * this.dir;
    return raw / this.gear * this.dir + (this.E4 || 0);
  };
  Motor.prototype.angle = function () {
    /* 真机模式: 角度以 Jetson 推送的显示角为准(已含零点/方向换算), 不再由 raw 反算 */
    if (this.realDeg != null) return this.realDeg;
    return this.rot2out(this.raw);
  };
  Motor.prototype.velocity = function () {
    if (this.realVel != null) return Number(this.realVel);
    return Number(this.velDps) || 0;
  };
  Motor.prototype.currentA = function () {
    if (this.realCur != null) return Number(this.realCur);
    return Number(this.current) || 0;
  };
  Motor.prototype.limitState = function () {
    var a = this.angle();
    if (this.limMinDeg != null && a < this.limMinDeg - 1e-6) return "min";
    if (this.limMaxDeg != null && a > this.limMaxDeg + 1e-6) return "max";
    return "";
  };
  Motor.prototype.inLimit = function (deg) {
    if (this.limMinDeg != null && deg < this.limMinDeg) return false;
    if (this.limMaxDeg != null && deg > this.limMaxDeg) return false;
    return true;
  };
  APP.Motor = Motor;

  /* 只读栈判据：mode=6 + lock_reason=3。这是**当前配置**（节点 allow_write=false、
     网关 allow_joint_cmd=false），不是故障：网关在 0x07 处整帧丢弃运动类命令，
     而桥写入即返回 ok:true，界面拿不到任何“被拒”的回执（2026-11-18 P3-E 审计）。
     所以所有运动/停止/失能/使能入口都必须在界面侧断掉：不发帧、不打 TX、不挂看护。 */
  function isReadOnlyStack() {
    /* 必须同时是真机在跑：切到虚拟数据后 REAL.status 还是上一轮的真机状态，
       不判 REAL.active 会把虚拟总线的运动/失能也误拦掉。 */
    if (!REAL.active) return false;
    var st = REAL.status;
    return !!(st && Number(st.mode) === 6 && Number(st.lock_reason) === 3);
  }
  /* 只读栈拦截提示：同一动作 2 s 内只记一次，避免逐台序列/按住点动把日志刷爆。
     返回 true 表示已拦下，调用方必须直接 return（不得再动本地“已下发”状态）。 */
  var _readOnlyNoticeAt = {};
  function readOnlyBlocked(what) {
    if (!isReadOnlyStack()) return false;
    var key = String(what || "运动");
    var now = Date.now();
    if (!_readOnlyNoticeAt[key] || now - _readOnlyNoticeAt[key] > 2000) {
      _readOnlyNoticeAt[key] = now;
      log.error("只读栈：" + key + "未下发（写路径未开启，不是故障；整臂状态没有变化）");
    }
    return true;
  }

  /* 真机语义指令：real_bridge 未以 --allow-commands 启动时会被 403 拒绝，这里只负责发。 */
  function sendRealCmd(id, kind, deg, spd) {
    if (!(APP.real && APP.real.active)) return false;
    /* 只读栈最后一道闸：任何漏网的入口都不许打出一帧“像已发送”的指令。 */
    if (isReadOnlyStack()) return false;
    /* 上电位置确认门：确认前只放行停止保持（3）与失能（4），其余一律拦下 */
    if (REAL.restGate && [1, 2, 5, 6, 7].indexOf(Number(kind)) >= 0) {
      log.error("需先确认上电位置：已拦截运动指令（摆好电机后在提示框里确认）");
      return false;
    }
    var k = Number(kind);
    /* 记下每台最近一条运动类指令：控制器回「已失能」时据此自动补停止保持再重发。
       安全类（3 停止保持 / 4 失能 / 7 使能）不记，避免把停止或失能再发一遍。 */
    if (k === 1 || k === 2 || k === 5 || k === 6) {
      REAL.lastMotion[Number(id)] = { kind: k, deg: Number(deg) || 0, spd: Number(spd) || 0, at: Date.now() };
    }
    return APP.real.sendCommand({ motor_id: Number(id), kind: k,
      deg: Number(deg) || 0, spd_dps: Number(spd) || 0 });
  }

  /* 失能后不再要求点「使能」：首次运动先发一次 stop-hold(kind=3)，
     controller 把 0x81 当作恢复上力；随后正常发运动帧。 */
  function rearmStopHold(m) {
    if (!m || !m.disabled) return;
    if (APP.real && APP.real.active) sendRealCmd(m.id, 3, 0, 0);
    m.disabled = false;
    log.warn(m.name + " 已失能：先发停止保持恢复上力，再执行运动");
  }

  /* 真机每一条运动之前先补一帧停止保持(kind=3)：控制器把 0x81 当作"恢复上力"，
     失能过的台会被重新施力。界面刷新、别处失能、或控制器只认自己闩锁时，
     第一条运动常被拒（用户 2026-11-12 报"切电机后第一次推杆必被拒"），缺的就是这一步。
     控制器收到紧随其后的运动帧会取消 0x81 的重发，不会互相打架。 */
  function preArm(m) {
    /* 只读栈连运动前置的停止保持也发不出去：别让调用方以为已经“恢复上力”。 */
    if (!m || !(APP.real && APP.real.active) || isReadOnlyStack()) return;
    var id = Number(m.id);
    /* 2026-11-20 用户现场：原来**每条**运动前都补一帧停止保持，等于每次控制前先把电机
       钉住一次（V3 的 0xA4 是位置保持帧），点动第一下体感明显迟滞；而失能手掰时曲线
       却很跟手，正好说明遥测链路没问题、慢在"先停后动"这一步。
       只在确实可能失能时才补：界面已知失能(m.disabled)、被控制器拒过失能
       (armedKnown=false)、或刷新后还没确认过(=undefined，补一次随即置真)。
       正常点动/定位不再补帧，命令直接下发；万一真被控制器按失能拒了，
       autoRearm 会补停止保持并把刚才那条运动重发一次。 */
    var known = REAL.armedKnown[id];
    if (known === true && !m.disabled) return;
    sendRealCmd(id, 3, 0, 0);
    REAL.armedKnown[id] = true;
    if (m.disabled) {
      m.disabled = false;
      log.warn(m.name + " 已失能：先发停止保持恢复上力，再执行运动");
    }
  }

  /* 控制器把这台当「已失能」（界面刷新后本地 disabled 归零、或失能是在别处发的）：
     任何运动都会被拒。这里补一次停止保持恢复上力，并把刚被拒的那条运动指令重发一次。
     每台 1.5 s 内只救一次，避免控制器持续拒绝时反复补帧。 */
  function autoRearm(id) {
    var m = mock.find(id);
    if (!m) return;
    /* 只读栈没有帧出去，也就不会有“控制器拒绝失能”的回执可救。 */
    if (isReadOnlyStack()) return;
    var now = Date.now();
    if (REAL.rearmAt[id] && now - REAL.rearmAt[id] < 1500) return;
    REAL.rearmAt[id] = now;
    m.disabled = true;                    // rearmStopHold 只对「已失能」的台生效
    rearmStopHold(m);
    var last = REAL.lastMotion[id];
    if (!last) return;
    if (JOG.id === Number(id) && last.kind === 6) {
      /* 点动本来每拍重发，这里补一帧让本次按住立刻恢复，不用等下一拍 */
      sendRealCmd(id, 6, 0, last.spd);
      return;
    }
    setTimeout(function () { sendRealCmd(id, last.kind, last.deg, last.spd); }, 60);
  }

  /* 位置指令「到底动没动」的校验（2026-11-12 真机实测引入）。
     现象：控制器已接受并发出绝对定位帧，电机却一动不动；同一条命令稍后重发又能走。
     真机取样（#3 小臂）：-159.00 发 -160.00 无视；-165.01 发 -166.02 正常。所以不能假设
     “发出去就会动”。这里在下发后 MOVE_WATCH_MS 检查一次：没朝目标动、且离目标还远，就
     原样重发（最多 MOVE_WATCH_MAX 次），仍不动则明确报错，让人知道是电机没执行。
     停止/点动/失能/新的定位都会清掉监视，避免在用户叫停之后又自己补发。 */
  var MOVE_WATCH_MS = 900, MOVE_WATCH_MAX = 2;
  function clearMoveWatch(id) { delete REAL.moveWatch[Number(id)]; }
  function watchMove(m, target, kind) {
    if (!(APP.real && APP.real.active) || isReadOnlyStack()) return;
    REAL.moveWatch[Number(m.id)] = {
      target: Number(target), kind: Number(kind) || 1,
      at: Date.now(), tries: 0,
      startDeg: (m.realDeg == null ? m.angle() : m.realDeg)
    };
  }
  function checkMoveWatch(m) {
    var w = REAL.moveWatch[Number(m.id)];
    if (!w || m.realDeg == null) return;
    /* 网关刚拒收过命令（没有到控制器）：清掉监视，既不重发也不报“电机侧没执行”。 */
    if (Date.now() < REAL.gatewayRejectUntil) { clearMoveWatch(m.id); return; }
    /* 只读栈没有“已下发”这回事：清掉监视，绝不重发、也不把原因归到电机。 */
    if (isReadOnlyStack()) { clearMoveWatch(m.id); return; }
    var now = Date.now();
    if (now - w.at < MOVE_WATCH_MS) return;
    var left = Math.abs(w.target - m.realDeg);
    var moved = Math.abs(m.realDeg - w.startDeg);
    if (left <= 0.5 || moved >= 0.3) { clearMoveWatch(m.id); return; }   // 已到位或已在动
    if (w.tries >= MOVE_WATCH_MAX) {
      clearMoveWatch(m.id);
      log.error("#" + m.id + " " + m.name + "：定位命令已发出，但重发后电机侧仍没执行，请检查驱动器状态与限位");
      return;
    }
    w.tries++;
    w.at = now;
    w.startDeg = m.realDeg;
    sendRealCmd(m.id, w.kind, w.target, 0);
    log.warn("#" + m.id + " " + m.name + "：定位命令没有执行，已重发第 " + w.tries + " 次（目标 " + U.fmt(w.target, 2) + "°）");
  }

  /* ---------- 虚拟总线 ---------- */
  var mock = APP.mock = {
    motors: [],
    timer: null,
    uiTimer: null,
    framesPerSec: 0,
    started: false,
    estop: false,
    imus: [],
    rec: { active: false, startedAt: 0, tag: "", sessions: [], real: false, dir: "", usageBytes: 0, quotaGb: 0,
    /* 回收站：Jetson ~/arm_sessions/_trash（2026-11-25 起删除=移入回收站，保留 7 天可恢复） */
    trash: [], trashKeepDays: 7, lastTrash: "" },
    sync: { lagMs: 0.21, updatedAt: 0 },
    t0: Date.now(),

    attach: function (cfg) {
      var self = this;
      var p0 = (cfg.robot && cfg.robot.pose0) || [];
      this.motors = (cfg.motors || []).map(function (m, i) {
        var mo = new Motor(U.clone(m));
        mo.home = null;
    mo.basePhase = Math.random() * Math.PI * 2;
        mo.gain = 8 + Math.random() * 12;
        mo.rateDegPerSec = 45 + Math.random() * 40;
        if (typeof p0[i] === "number") { mo.home = p0[i]; mo.raw = mo.out2rot(p0[i]); }
        return mo;
      });
      this.imus = (cfg.imus || []).map(function (im) {
        return { id: im.id, name: im.name, role: im.role, model: im.model, uuid: im.uuid,
                 roleLocked: !!im.roleLocked, port: im.port || "auto", baud: im.baud || 921600,
                 rateHz: im.rateHz || 1000, coord: mock.normCoord(im.coord),
                 mountNote: im.mountNote || "",
                 mountMap: (im.mountMap || ["+x", "+y", "+z"]).slice(),
                 roll: 0, pitch: 0, yaw: 0, gx: 0, gy: 0, gz: 0,
                 ax: 0, ay: 0, az: 1, temp: 30, phase: Math.random() * 6.283,
                 accSat: false, gyrSat: false, isStatic: true, lost: 0,
                 rateHz: im.rateHz || 1000 };
      });
      this.started = true;
      log.ok("虚拟总线就绪：" + this.motors.length + " 台电机，设备侧全速模拟（不占真实总线）");
      bus.emit("motors-changed");
      return this.motors;
    },
    start: function (cfg) {
      this.stop();
      this.cfg = cfg;
      var self = this;
      var ms = Math.max(5, Number(cfg.rates.motorPollMs) || 0);
      var hasPoll = ms > 0 && ms <= 60000;
      this.framesPerSec = hasPoll ? Math.round(this.motors.length * 3 * 1000 / ms) : 0;
      if (hasPoll) {
        this.timer = setInterval(function () { self.tick(ms); }, ms);
      }
      var uiMs = Math.max(50, Number(cfg.rates.uiPushMs) || 50);
      this.uiTimer = setInterval(function () { bus.emit("ui-tick"); }, uiMs);
      log.info("总线节拍：轮询 " + (hasPoll ? ms + " ms/轮" : "关闭") + "（" + this.framesPerSec + " 帧/秒），界面刷新间隔 " + uiMs + " ms");
      this.checkBudget(cfg);
    },
    stop: function () {
      if (this.timer) { clearInterval(this.timer); this.timer = null; }
      if (this.uiTimer) { clearInterval(this.uiTimer); this.uiTimer = null; }
    },
    checkBudget: function (cfg) {
      var fps = this.framesPerSec;
      var budget = Number(cfg.rates.busBudgetFps) || 200;
      if (!fps) return;
      if (fps > budget) {
        log.warn("总线预算告警：" + fps + " 帧/秒 > 有线实测上限 " + budget + " 帧/秒 → 会丢帧，请拉长轮询周期");
      } else if (fps > budget * 0.8) {
        log.info("总线占用偏高：" + fps + "/" + budget + " 帧/秒（" + Math.round(fps / budget * 100) + "%）");
      }
    },
    tick: function (ms) {
      var self = this;
      if (REAL.active) return;      /* 真机模式: 数值来自 Jetson 推送, 虚拟模型不再驱动 */
      var now = Date.now();
      this.motors.forEach(function (m) {
        if (!m.online) return;
        var a = m.angle();
        var target = m.targetOut;
        if (target == null) {
          var t = (now - self.t0) / 1000;
          var ctr = (m.home == null) ? ((m.limMinDeg == null ? -30 : m.limMinDeg) + (m.limMaxDeg == null ? 30 : m.limMaxDeg)) / 2 : m.home;
          target = ctr +
                   Math.sin(t * 0.5 + m.basePhase) * m.gain;
        }
        var step = m.rateDegPerSec * (ms / 1000);
        var d = target - a;
        var na = a + U.clamp(d, -step, step);
        var prevA = (m._lastAngle == null) ? a : m._lastAngle;
        m._lastAngle = na;
        m.velDps = ms > 0 ? (na - prevA) / (ms / 1000) : 0;
        m.raw = m.out2rot(na);
        m.current = 0.3 + Math.abs(d) > 0 ? Math.min(3.5, 0.4 + Math.abs(d) * 0.05) : 0.3;
        m.temp = 32 + Math.sin((now - self.t0) / 5000 + m.basePhase) * 1.5;
        m.frames += 3;
        m.lastRx = now;
        if (APP.limit) APP.limit.monitor(m);
      });
      var tsec = (now - this.t0) / 1000;
      this.imus.forEach(function (im) {
        im.roll  = 6.0 * Math.sin(tsec * 0.31 + im.phase) + 0.05 * (Math.random() - 0.5);
        im.pitch = 4.0 * Math.sin(tsec * 0.43 + im.phase * 1.7) + 0.05 * (Math.random() - 0.5);
        im.yaw   = 12.0 * Math.sin(tsec * 0.11 + im.phase * 0.6) + 0.05 * (Math.random() - 0.5);
        im.gx = 1.86 * Math.cos(tsec * 0.31 + im.phase) + 0.02 * (Math.random() - 0.5);
        im.gy = 1.72 * Math.cos(tsec * 0.43 + im.phase * 1.7) + 0.02 * (Math.random() - 0.5);
        im.gz = 1.32 * Math.cos(tsec * 0.11 + im.phase * 0.6) + 0.02 * (Math.random() - 0.5);
        var rad = Math.PI / 180;
        var pr = im.pitch * rad, rl = im.roll * rad;
        im.ax = -Math.sin(pr) + 0.004 * (Math.random() - 0.5);
        im.ay = Math.sin(rl) * Math.cos(pr) + 0.004 * (Math.random() - 0.5);
        im.az = Math.cos(rl) * Math.cos(pr) + 0.004 * (Math.random() - 0.5);
        var mag = Math.sqrt(im.gx * im.gx + im.gy * im.gy + im.gz * im.gz);
        im.isStatic = mag < 0.5;
        im.accSat = Math.abs(im.az) > 16;
        im.gyrSat = mag > 3800;
        im.temp = 30 + Math.sin(tsec * 0.02 + im.phase) * 0.6;
      });
      bus.emit("polled", ms);
    },
    normCoord: function (c) {
      var map = { "右-前-上（ENU）": "ENU 世界系（东-北-天）", "右-前-上（NWU）": "NWU 世界系（北-西-天）", "自定义（填 URFR 码）": "自定义 URFR 码（如 024）" };
      return map[c] || c || "ENU 世界系（东-北-天）";
    },
    scanImu: function () {
      log.info("扫描 USB 串口：枚举 CH340 / CP210x / FTDI …");
      var found = [];
      (this.imus || []).forEach(function (im) {
        found.push({ id: im.id, name: im.name, port: im.port === "auto" ? ("ttyUSB" + found.length) : im.port });
      });
      if (!found.length) { log.warn("扫描完成：没有发现串口设备"); return []; }
      found.forEach(function (f) { log.ok("发现设备 " + f.port + " → " + f.name + "（" + f.id + "）"); });
      var bad = (this.imus || []).filter(function (x) { return !/^[a-z0-9_]+$/.test(String(x.id || "")); });
      if (bad.length) log.warn("有 " + bad.length + " 台的 ID 不是英文小写：能出数，但将来 ROS 话题名会做清洗");
      log.ok("扫描完成：共 " + found.length + " 台；换型号请到该设备『设置』里改型号与波特率档位");
      return found;
    },
    realRecord: function (op, args) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，录制控制跳过"); return; }
      var body = Object.assign({ op: op }, args || {});
      var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
      var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, 3000) : null;
      var opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
      if (ctrl) opts.signal = ctrl.signal;
      fetch(realUrl() + "/record", opts).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) log.error("录制控制失败：" + ((j && j.error) || "未知原因"));
        else log.info("录制控制已下发：" + op + (body.tag ? " · " + body.tag : ""));
      }).catch(function (e) {
        log.warn("录制控制发送失败：" + e.message);
      }).finally(function () { if (timer) clearTimeout(timer); });
    },
    applyRealRecord: function (obj) {
      var r = this.rec;
      r.real = true;
      r.active = !!obj.recording;
      r.tag = obj.tag || "";
      r.dir = obj.dir || "";
      r.usageBytes = Number(obj.usage_bytes) || 0;
      r.quotaGb = Number(obj.quota_gb) || 0;
      /* 2026-11-25：遥测帧里的 sessions 只有最近 8 条（record 帧 4096 字节硬上限，多了整帧被网关丢弃）。
         完整列表由 refreshSessions() 每 5 秒走 HTTP 拉取；一旦拿到过，这里就**不再覆盖**，
         否则遥测帧每 1 秒到一次，会把刚拉回的完整列表冲回 8 条（实测现象：
         列表永远只有 8 个、"会话 8 个"）。 */
      if (!r.sessionsFull) {
        r.sessions = (obj.sessions || []).slice().sort(function (a, b) {
          return (Number(b.created) || 0) - (Number(a.created) || 0);
        }).map(function (s) {
        var chans = (s.streams || []).map(function (st) {
          return st.kind === "motor" ? ("#" + st.id) : ("IMU " + st.id);
        });
        return {
          name: s.name || "", dir: s.path || s.name || "",
          start: s.created || "", sizeMB: (Number(s.size) || 0) / (1024 * 1024),
          keep: !!s.keep, state: s.state || "",
          dur: (typeof s.duration_s === "number" ? s.duration_s : null),
            channels: chans, real: true
          };
        });
      }
      var sig = JSON.stringify({ a: r.active, t: r.tag, d: r.dir, s: r.sessions.map(function (x) {
        return [x.name, x.keep, x.state, Math.round(x.sizeMB * 10)];
      }) });
      if (sig === r._sig) return;
      r._sig = sig;
      bus.emit("rec-changed");
      /* 2026-11-25 用户定：界面要能看全部会话、滚动条翻。
         网关的遥测帧最多带 8 个（4096 字节硬上限，多了整帧被丢弃），
         所以这里再向桥要一次完整列表（走 HTTP，不限条数）。 */
      this.refreshSessions();
    },
    refreshSessions: function () {
      var now = Date.now();
      if (this._sessBusy || (now - (this._sessAt || 0)) < 3000) return;
      this._sessBusy = true;
      this._sessAt = now;
      var self = this;
      fetch(realUrl() + "/record/sessions").then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok || !Array.isArray(j.sessions)) return;
          var list = j.sessions.map(function (s) {
            var chans = (s.streams || []).map(function (st) {
              return st.kind === "motor" ? ("#" + st.id) : ("IMU " + st.id);
            });
            return {
              name: s.name || "", dir: s.path || s.name || "",
              start: s.created || "", sizeMB: (Number(s.size) || 0) / (1024 * 1024),
              keep: !!s.keep, state: s.state || "",
              dur: (typeof s.duration_s === "number" ? s.duration_s : null),
              channels: chans, real: true
            };
          }).sort(function (a, b) { return (Number(b.start) || 0) - (Number(a.start) || 0); });
          self.rec.sessionsFull = true;
          /* 2026-11-25 修：以前这里每 5 秒无条件 emit，整栏重画一次，
             用户滚到一半就被弹回顶部（翻不到下面）。只有内容真的变了才重画。 */
          var sig = JSON.stringify(list.map(function (x) {
            return [x.name, Math.round(x.sizeMB * 10), x.keep, x.state, x.channels.length];
          }));
          if (sig === self._sessSig) return;
          self._sessSig = sig;
          self.rec.sessions = list;
          bus.emit("rec-changed");
        })
        .catch(function () {})
        .then(function () { self._sessBusy = false; });
    },
    /* 下载：每次都弹一次保存位置（像 SW 另存为），默认停在上次那个目录——
       想沿用就回车，想换就另选。这样既不丢「跟上次走」的方便，也永远保留选择权。 */
    loadDownloadDir: function () {
      var self = this;
      fetch(realUrl() + "/record/download-dir").then(function (r) { return r.json(); })
        .then(function (j) {
          if (j && j.ok) { self.downloadDir = j.dir || ""; bus.emit("rec-changed"); }
        }).catch(function () {});
    },
    downloadSession: function (name) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，不能下载"); return; }
      if (!APP.real.jetsonHost) { log.error("还没有拿到 Jetson 地址，先等真机连接"); return; }
      var self = this;
      // 先刷新「上次保存到」的显示，再弹选择框（框里默认就停在上次那个目录）。
      fetch(realUrl() + "/record/download-dir").then(function (r) { return r.json(); })
        .then(function (j) {
          self.downloadDir = (j && j.dir) || "";
          bus.emit("rec-changed");
          self.pickDownloadDir(name);
        }).catch(function () { self.pickDownloadDir(name); });
    },
    pickDownloadDir: function (name) {
      var self = this;
      log.info("选保存位置（默认停在上次那个目录，直接确定即可）");
      fetch(realUrl() + "/record/pick-folder")
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) {
            if (!(j && j.cancelled)) log.error("选择文件夹失败：" + ((j && j.error) || "未知原因"));
            return;
          }
          self.downloadDir = j.path;
          log.info("保存目录：" + j.path);
          bus.emit("rec-changed");
          if (name) self.realDownload(name, "");
        }).catch(function (e) { log.error("文件夹选择请求失败：" + e.message); });
    },
    changeDownloadDir: function () {
      var self = this;
      fetch(realUrl() + "/record/pick-folder")
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) {
            if (!(j && j.cancelled)) log.error("选择文件夹失败：" + ((j && j.error) || "未知原因"));
            return;
          }
          self.downloadDir = j.path;
          log.info("保存目录改为：" + j.path);
          bus.emit("rec-changed");
        }).catch(function (e) { log.error("文件夹选择请求失败：" + e.message); });
    },
    realDownload: function (name, dest) {
      fetch(realUrl() + "/record/download", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name, dest: dest })
      }).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) { log.error("下载启动失败：" + ((j && j.error) || "未知原因")); return; }
        log.info("开始下载 " + name + " → " + (j.path || dest));
        var lastPct = -1;
        var timer = setInterval(function () {
          fetch(realUrl() + "/record/download?job=" + encodeURIComponent(j.job))
            .then(function (r) { return r.json(); })
            .then(function (st) {
              if (!st) return;
              if (st.state === "completed") {
                clearInterval(timer);
                if (st.all_match) log.ok("下载完成：" + st.path + "（逐文件 sha256 全部一致）");
                else log.error("下载完成但校验不一致：" + ((st.mismatch || []).join(", ") || "文件数不符") + " → " + st.path);
              } else if (st.state === "error") {
                clearInterval(timer);
                log.error("下载失败：" + (st.error || "未知原因"));
              } else {
                var pct = st.total_bytes ? Math.floor(st.done_bytes * 100 / st.total_bytes) : 0;
                if (pct >= lastPct + 10) { lastPct = pct; log.info("下载 " + name + "：" + pct + "% · " + (st.current || "")); }
              }
            }).catch(function () {});
        }, 500);
      }).catch(function (e) { log.error("下载请求失败：" + e.message); });
    },
    exportSession: function (name, fmt, dest) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，不能导出"); return; }
      fetch(realUrl() + "/record/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: name, format: fmt, dest: dest }) })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) { log.error("导出启动失败：" + ((j && j.error) || "未知原因")); return; }
          log.info("开始导出 " + name + "（" + fmt + "） → " + dest);
          var lastPct = -1;
          var timer = setInterval(function () {
            fetch(realUrl() + "/record/export?job=" + encodeURIComponent(j.job))
              .then(function (r) { return r.json(); })
              .then(function (st) {
                if (!st) return;
                if (st.state === "completed") {
                  clearInterval(timer);
                  log.ok("导出完成：" + st.path + "（" + U.fmt((st.done_bytes || 0) / 1048576, 1) + " MB 源数据）");
                } else if (st.state === "error") {
                  clearInterval(timer);
                  log.error("导出失败：" + (st.error || "未知原因"));
                } else {
                  var pct = st.total_bytes ? Math.floor(st.done_bytes * 100 / st.total_bytes) : 0;
                  if (pct >= lastPct + 10) { lastPct = pct; log.info("导出 " + name + "：" + pct + "% · " + (st.current || "")); }
                }
              }).catch(function () {});
          }, 1000);
        }).catch(function (e) { log.error("导出请求失败：" + e.message); });
    },
    /* 2026-11-25 用户定：删除不再硬删。先移入 Jetson 回收站（_trash），保留 7 天，
       期间可在「回收站」里原样恢复；彻底删除必须显式点第二道按钮。
       误删事故（2026-11-25，丢了一条会话的 IMU 数据）之后加的两道闸：
       ① 弹窗里写明会话名/大小/状态与可恢复期限；② 删除后列表立刻出现可恢复条目。 */
    deleteSession: function (name) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，不能删除"); return; }
      var self = this;
      var s = (this.rec.sessions || []).filter(function (x) { return x.name === name; })[0] || {};
      var detail = (s.sizeMB ? (U.fmt(s.sizeMB, 1) + " MB · ") : "") + (s.state === "recording" ? "录制中" : (s.state || "已关闭"));
      APP.ui.confirm("移入回收站（不是直接删除）",
        "会话：" + name + "\n" + detail + "\n\n它会被移到 Jetson 的 ~/arm_sessions/_trash/，保留 " +
        (this.rec.trashKeepDays || 7) + " 天；期间在「回收站」里可原样恢复。\n只有你在回收站里点『彻底删除』才会真删。",
        "移入回收站", true).then(function (ok) {
        if (!ok) return;
        fetch(realUrl() + "/record/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: name }) })
          .then(function (r) { return r.json(); })
          .then(function (j) {
            if (!j || !j.ok) { log.error("删除失败：" + ((j && j.error) || "未知原因")); return; }
            self.rec.lastTrash = j.trash || "";
            log.ok("已移入回收站：" + name + "（" + (j.keep_days || 7) + " 天内可恢复；回收站里点『恢复』即可）");
            self._sessAt = 0; self._trashAt = 0;   // 越过 3 秒节流：删完立刻看到列表与回收站变化
            self.refreshSessions();
            self.listTrash();
          }).catch(function (e) { log.error("删除请求失败：" + e.message); });
      });
    },
    listTrash: function () {
      if (!APP.real || !APP.real.active) return;
      var now = Date.now();
      if (this._trashBusy || (now - (this._trashAt || 0)) < 3000) return;
      this._trashBusy = true;
      this._trashAt = now;
      var self = this;
      fetch(realUrl() + "/record/trash").then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok || !Array.isArray(j.items)) return;
          self.rec.trashKeepDays = Number(j.keep_days) || 7;
          self.rec.trash = j.items;
          var sig = JSON.stringify(j.items.map(function (x) { return [x.trash, x.size, x.expired]; }));
          if (sig === self._trashSig) return;
          self._trashSig = sig;
          bus.emit("rec-changed");
        }).catch(function () {})
        .then(function () { self._trashBusy = false; });
    },
    restoreSession: function (trashName) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，不能恢复"); return; }
      var self = this;
      fetch(realUrl() + "/record/restore", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ trash: trashName }) })
        .then(function (r) { return r.json(); })
        .then(function (j) {
          if (!j || !j.ok) { log.error("恢复失败：" + ((j && j.error) || "未知原因")); return; }
          log.ok("已从回收站恢复：" + (j.session || trashName));
          self.rec.lastTrash = "";
          self._sessAt = 0; self._trashAt = 0;
          self.refreshSessions();
          self.listTrash();
        }).catch(function (e) { log.error("恢复请求失败：" + e.message); });
    },
    purgeTrash: function (trashName) {
      if (!APP.real || !APP.real.active) { log.warn("真机未连接，不能彻底删除"); return; }
      var self = this;
      APP.ui.confirm("彻底删除（不可恢复）",
        "回收站条目：" + trashName + "\n\n这一步会真正从 Jetson 磁盘删除，任何地方都找不回来。\n确定已经完全不需要它了吗？",
        "彻底删除", true).then(function (ok) {
        if (!ok) return;
        fetch(realUrl() + "/record/purge", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ trash: trashName, confirm: trashName }) })
          .then(function (r) { return r.json(); })
          .then(function (j) {
            if (!j || !j.ok) { log.error("彻底删除失败：" + ((j && j.error) || "未知原因")); return; }
            log.warn("已彻底删除回收站条目：" + trashName);
            self._trashAt = 0;
            self.listTrash();
          }).catch(function (e) { log.error("彻底删除请求失败：" + e.message); });
      });
    },
    recordChannels: function () {
      var cfg = store.cfg.record || {};
      var items = cfg.items || [];
      var mp = { pos: "位置", cur: "电流", tmp: "温度" };
      var ip = { att: "姿态", gyr: "角速度", acc: "加计" };
      var out = [];
      items.forEach(function (it) {
        if (!it) return;
        if (it.kind === "motor") {
          var m = mock.find(it.id);
          if (!m) return;
          out.push("#" + it.id + " " + m.name + "·" + (mp[it.param] || it.param));
        } else {
          var im = mock.imus.filter(function (x) { return String(x.id) === String(it.id); })[0];
          if (!im) return;
          out.push("#" + im.id + " " + im.name + "·" + (ip[it.param] || it.param));
        }
      });
      return out;
    },
    startRecord: function (tag) {
      if (this.rec.real && APP.real.active) {
        if (this.rec.active) { log.warn("imu_daemon 已经在录制：" + this.rec.tag); return; }
        var d0 = new Date();
        function p0(n) { return String(n).length < 2 ? "0" + n : String(n); }
        var realTag = tag || ("rec_" + p0(d0.getHours()) + p0(d0.getMinutes()) + p0(d0.getSeconds()));
        var items = (store.cfg.record && store.cfg.record.items) || [];
        if (!items.length) { log.error("录制没有选中任何通道：先在左侧『录制』里勾设备与参数"); return; }
        this.realRecord("start", { tag: realTag, items: items });
        return;
      }
      if (this.rec.active) { log.warn("已经在录制中：" + this.rec.tag); return; }
      var chans = this.recordChannels();
      if (!chans.length) { log.error("录制没有选中任何通道：先在左侧『录制』里勾设备与参数"); return; }
      this.rec.active = true;
      this.rec.startedAt = Date.now();
      var d = new Date();
      function p(n) { return String(n).length < 2 ? "0" + n : String(n); }
      this.rec.tag = tag || ("rec_" + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()));
      this.rec.channels = chans;
      log.ok("开始录制：" + this.rec.tag + " · " + chans.length + " 个通道（" + chans.slice(0, 3).join("，") + (chans.length > 3 ? " 等" : "") + "）");
      bus.emit("rec-changed");
    },
    stopRecord: function () {
      if (this.rec.real && APP.real.active) {
        if (!this.rec.active) { log.warn("当前没有在录制"); return; }
        this.realRecord("stop", {});
        return;
      }
      if (!this.rec.active) { log.warn("当前没有在录制"); return; }
      var dur = (Date.now() - this.rec.startedAt) / 1000;
      var frames = Math.round(dur * 1000);
      var d = new Date(this.rec.startedAt);
      function p(n) { return String(n).length < 2 ? "0" + n : String(n); }
      var session = {
        name: this.rec.tag,
        start: d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()),
        dur: dur,
        framesPerCh: frames,
        sizeMB: (frames * (this.rec.channels ? this.rec.channels.length : 1) * 4) / (1024 * 1024),
        channels: (this.rec.channels || []).slice(),
        keep: false
      };
      this.rec.sessions.unshift(session);
      this.rec.active = false;
      log.ok("录制结束：" + session.name + " · " + U.fmt(dur, 1) + " s · " + U.fmt(session.sizeMB, 1) + " MB");
      bus.emit("rec-changed");
    },
    applyImuCfg: function (id, patch) {
      var im = this.imus.filter(function (x) { return x.id === id; })[0];
      if (!im) return;
      var oldId = im.id;
      Object.assign(im, patch);
      var arr = store.cfg.imus || [];
      var ci = arr.filter(function (x) { return x.id === oldId; })[0];
      if (ci) Object.assign(ci, patch);
      if (patch.id && patch.id !== oldId) {
        store.cfg.record.imuIds = (store.cfg.record.imuIds || []).map(function (x) { return x === oldId ? patch.id : x; });
      }
      store.save();
      log.ok("IMU 设置已更新：" + im.name + "（" + im.model + "，" + im.rateHz + " Hz）");
      bus.emit("motors-changed");
    },
    /* IMU 轴 → 基坐标轴的对应关系，改了立刻落盘：map[k] 是 IMU 第 k 根轴
       在基坐标里指向哪根轴（如 ["-y","+x","+z"]）。 */
    setImuMap: function (id, map) {
      var im = this.imus.filter(function (x) { return x.id === id; })[0];
      if (!im) return;
      var v = (map || ["+x", "+y", "+z"]).slice(0, 3);
      im.mountMap = v.slice();
      var arr = store.cfg.imus || (store.cfg.imus = []);
      var ci = arr.filter(function (x) { return x.id === id; })[0];
      if (!ci) { ci = { id: id }; arr.push(ci); }
      ci.mountMap = v.slice();
      store.save();
      if (APP.view3d) APP.view3d.refresh();
      log.info("IMU 轴 → 基座轴 " + id + "：" + v.map(function (x, i) { return "XYZ"[i] + x.toUpperCase(); }).join(" "));
    },
    addImu: function () {
      var n = (this.imus || []).length + 1;
      var id = "imu" + n;
      while (this.imus.filter(function (x) { return x.id === id; }).length) { n++; id = "imu" + n; }
      var dev = { id: id, name: "新 IMU " + n, roleLocked: false,
        model: "自定义型号", uuid: "", port: "auto", baud: 921600, rateHz: 1000,
        coord: "右-前-上（ENU）", mountNote: "", enabled: true, phase: Math.random() * 6.283,
        mountMap: ["+x", "+y", "+z"],
        roll: 0, pitch: 0, yaw: 0, gx: 0, gy: 0, gz: 0, ax: 0, ay: 0, az: 1, temp: 30,
        accSat: false, gyrSat: false, isStatic: true, lost: 0 };
      this.imus.push(dev);
      store.cfg.imus = store.cfg.imus || [];
      store.cfg.imus.push({ id: id, name: dev.name, model: dev.model, uuid: "",
        port: "auto", baud: 921600, rateHz: 1000, coord: dev.coord, mountNote: "", enabled: true });
      store.save();
      bus.emit("motors-changed");
      log.ok("已新增 IMU：" + dev.name + "（角色未指定，可在设置里改）");
      return dev;
    },
    removeImu: function (id) {
      var i = this.imus.findIndex(function (x) { return x.id === id; });
      if (i < 0) return;
      var nm = this.imus[i].name;
      this.imus.splice(i, 1);
      store.cfg.imus = (store.cfg.imus || []).filter(function (x) { return x.id !== id; });
      store.cfg.record.items = (store.cfg.record.items || []).filter(function (it) { return !(it.kind === "imu" && String(it.id) === String(id)); });
      store.save();
      bus.emit("motors-changed");
      log.warn("已删除 IMU：" + nm);
    },
    setKeep: function (name, on) {
      if (this.rec.real && APP.real.active) { this.realRecord("keep", { dir: name, keep: !!on }); return; }
      this.rec.sessions.forEach(function (x) { if (x.name === name) x.keep = !!on; });
      log.ok((on ? "已锁定：" : "已解锁：") + name + (on ? "（配额清理不会删）" : ""));
      bus.emit("rec-changed");
    },
    saveSession: function (name) {
      if (this.rec.real) { log.warn("真机会话在 Jetson ~/imu_data/" + name + "；导出用 imu_core.exporter（界面不下载大文件）"); return null; }
      var s = this.rec.sessions.filter(function (x) { return x.name === name; })[0];
      if (!s) return null;
      var data = { schema: "arm-demo-session-v1", name: s.name, tag: s.tag, startedAt: s.startedAt,
        dur_s: s.dur, channels: s.channels || [], sample_rate_hz: 20,
        note: "演示数据；真机由 imu_daemon 按 imu-record-v1 二进制落盘" };
      var txt = JSON.stringify(data, null, 2);
      if (typeof document !== "undefined") {
        var a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([txt], { type: "application/json" }));
        a.download = (s.name || "session") + ".json";
        document.body.appendChild(a); a.click(); a.remove();
      }
      log.ok("已导出会话：" + (s.name || ""));
      return data;
    },
    removeSession: function (name) {
      if (this.rec.real) { this.deleteSession(name); return; }
      this.rec.sessions = this.rec.sessions.filter(function (x) { return x.name !== name; });
      log.warn("已从列表删除录制会话：" + name);
      bus.emit("rec-changed");
    },
    setEstop: function (on, opts) {
      var fromGamepad = !!(opts && opts.fromGamepad);
      var was = this.estop;
      this.estop = !!on;
      if (on) {
        /* 急停必须同时停掉本页的点动定时器，否则 kind=6 速度帧会在 0x81 之后继续发。 */
        if (JOG.id) jogStop(JOG.id);
        /* 急停本身发 kind=3(stop-hold)，等于恢复上力；界面不再要求另行点「使能」。 */
        this.motors.forEach(function (m) { m.disabled = false; });
        if (!fromGamepad) {
          var _roEstop = isReadOnlyStack();
          this.motors.forEach(function (m) {
            m.targetOut = m.angle();
            if (!_roEstop) sendRealCmd(m.id, 3, 0, 0);
          });
        }
      }
      if (!fromGamepad) {
        if (on) {
          if (isReadOnlyStack()) {
            log.error("已锁定（仅本界面）：只读栈不会向整臂发停止保持，整臂状态没有变化；解除前本界面不再下发运动");
          } else {
            log.error("已锁定：全部运动指令已锁定，保持当前位置；解除后才能再动");
          }
        } else log.ok("已解除锁定：可以继续下发运动指令");
        if (APP.real && APP.real.gamepadCtl) APP.real.gamepadCtl({ estop: this.estop });
      } else if (was !== this.estop) {
        log.warn(this.estop ? "手柄已锁定并同步到界面：保持停止" : "手柄已解除锁定：界面同步放行");
      }
      bus.emit("estop-changed", this.estop);
    },
    applyMotorCfg: function (id, patch) {
      var m = this.find(id);
      if (!m) return;
      var oldId = m.id, oldProto = m.proto;
      Object.assign(m, patch);
      if (patch.id != null && patch.id !== oldId) { m.id = patch.id; }
      if (patch.proto && patch.proto !== oldProto) { m.raw = m.out2rot(patch.E4 != null ? patch.E4 : 0); }
      log.ok("电机设置已更新：#" + m.id + " " + m.name + "（" + m.proto + "，减速比 " + m.gear + "，方向 " + m.dir + "）");
      persistMotors();
      this.pushMotorConfig(m, oldId, true);   /* 设置页只同步名称/协议/减速比/方向，不覆盖已标定字段 */
      bus.emit("motors-changed");
    },
    pushMotorConfig: function (m, oldId, metaOnly) {
      /* 档案是配置，不发运动；真机链路断开时只留本地，不冒充已同步。 */
      if (!m || !APP.real || !APP.real.active || !APP.real.link) return;
      var self = this;
      var chain = Promise.resolve();
      if (oldId != null && Number(oldId) !== Number(m.id)) {
        chain = APP.real.removeRegistry(oldId).catch(function (e) {
          log.error("旧电机档案删除失败：#" + oldId + "：" + e.message);
        });
      }
      chain.then(function () { return APP.real.pushRegistry(registryEntry(m, metaOnly)); })
        .then(function () { log.info("控制器档案已更新：#" + m.id); })
        .catch(function (e) { log.error("控制器档案同步失败：#" + m.id + "：" + e.message); });
    },
    removeMotorConfig: function (id) {
      if (!APP.real || !APP.real.active || !APP.real.link) return;
      APP.real.removeRegistry(id).then(function () {
        log.info("控制器档案已删除：#" + id);
      }).catch(function (e) { log.error("控制器档案删除失败：#" + id + "：" + e.message); });
    },
    find: function (id) {
      for (var i = 0; i < this.motors.length; i++) if (this.motors[i].id === id) return this.motors[i];
      return null;
    },
    /* --- 命令 --- */
    moveTo: function (id, deg, force) {
      var m = this.find(id);
      if (!m) return;
      if (this.estop) { log.error("已锁定：已拦截运动指令（先解除锁定）"); return; }
      if (readOnlyBlocked("定位")) return;
      preArm(m);
      if (!force && APP.limit && !APP.limit.block(m, { deg: Number(deg) })) return;
      if (!force && !m.inLimit(deg)) { log.error("移动到 " + U.fmt(deg) + "° 被拦截：" + m.name + " 超出软限位 [" + m.limMinDeg + ", " + m.limMaxDeg + "]"); return; }
      if (!m.online) { log.error(m.name + " 离线，命令未发送"); return; }
      /* 只有真发出去才挂移动看护、才打 TX：上电确认门开着或链路未就绪时
         这一帧根本没下发，900 ms 后不能把原因归到“电机没执行”（P3-E M3）。 */
      if (!sendRealCmd(id, 1, deg, 0)) return;
      m.targetOut = deg;
      m.lastMotionMs = Date.now();
      watchMove(m, deg, 1);
      log.tx("TX 定位 " + m.name + " 目标 " + U.fmt(deg, 2) + "°（多圈绝对角）");
    },
    moveBy: function (id, delta) {
      var m = this.find(id); if (!m) return;
      var tgt = m.angle() + (Number(delta) || 0);
      if (m.limMinDeg != null && tgt < m.limMinDeg) tgt = m.limMinDeg;
      if (m.limMaxDeg != null && tgt > m.limMaxDeg) tgt = m.limMaxDeg;
      log.info("电机 #" + id + " 相对移动 " + delta + "° → 目标 " + tgt.toFixed(2) + "°");
      this.moveTo(id, tgt);
    },
    stop: function (id) {
      var m = this.find(id);
      if (!m) return;
      if (readOnlyBlocked("停止保持")) return;
      m.targetOut = m.angle();
      sendRealCmd(id, 3, 0, 0);
      clearMoveWatch(id);                   // 用户已叫停：不再校验/补发此前的定位
      delete REAL.lastMotion[Number(id)];   // 用户已叫停：不再自动重发此前的运动
      m.disabled = false;          // stop-hold 即恢复上力；界面不再提供「使能」按钮
      log.tx("TX 停止 " + m.name);
    },
    disable: function (id) {
      var m = this.find(id);
      if (!m) return;
      /* 只读栈：0x80 到不了控制器。既不打 TX，也不改本地“已失能”状态。 */
      if (readOnlyBlocked("失能")) return;
      /* 取消正在跑的点动定时器，再发 0x80；否则定时器下一帧又发 kind=6 把电机推起来。
         jogStop 会在 1 s 内排 5 次 0x81 stop-hold；失能必须在它之后发 0x80，
         且要用 stopToken 取消这些 0x81，否则 0x80 后又被 0x81 重新施力。 */
      if (JOG.id === Number(id)) { jogStop(id); JOG.stopToken++; }
      m.targetOut = m.angle();
      m.current = 0;
      clearMoveWatch(id);                       // 已失能：不再校验/补发定位
      delete REAL.lastMotion[Number(id)];       // 已失能：不给自动救回留可重发的运动
      m.disabled = true;                       // 0x80 后禁止 UI 再发运动；限幅监控也跳过
      if (APP.limit) APP.limit.clear(id);      // 清掉旧限幅锁存，避免它事后补发 0x81
      sendRealCmd(id, 4, 0, 0);
      log.tx("TX 失能 " + m.name + "（掉力）");
    },
    setZero: function (id, x) {
      var m = this.find(id);
      if (!m) return false;
      var v = Number(x);
      if (!isFinite(v)) { log.error("标定角度不是数字"); return false; }
      var cur = m.angle();
      var delta = v - cur;
      if (m.proto === "V3") {
        m.E0 = round2(m.raw - v * m.gear * m.dir);
        m.E0Date = new Date().toISOString().slice(0, 10);
      } else {
        m.E4 = round2(v - m.raw / m.gear * m.dir);
      }
      /* 标定改变的是显示坐标；限位/上电参考/默认位置都在同一物理行程上，必须一起平移。 */
      ["limMinDeg", "limMaxDeg", "restDeg", "defaultPosDeg"].forEach(function (k) {
        if (m[k] != null && isFinite(Number(m[k]))) m[k] = round2(Number(m[k]) + delta);
      });
      log.ok("标定完成：" + m.name + " 的当前位置定义为 " + U.fmt(v, 2) + "°" + (v === 0 ? "（零点）" : "（偏移）") + "；限位与参考位已同步平移");
      persistMotors();
      bus.emit("motor-cfg-changed", m);
      return true;
    },
    applyCalibResult: function (id, r) {
      /* 控制器已改 registry；把同一组值同步到界面本地配置，避免刷新后两边不一致。 */
      var m = this.find(id);
      if (!m || !r) return;
      function num(k) {
        var v = r[k];
        if (v == null || v === "") return null;
        var n = Number(v);
        /* 控制器返回的是浮点计算结果，统一按两位小数保存与显示。 */
        return isFinite(n) ? round2(n) : null;
      }
      var e0 = num("new_e0"), e4 = num("new_e4");
      var lmin = num("lim_min_deg"), lmax = num("lim_max_deg");
      var rest = num("rest_deg"), def = num("default_pos_deg");
      if (e0 != null) m.E0 = e0;
      if (e4 != null) m.E4 = e4;
      if (lmin != null) m.limMinDeg = lmin;
      if (lmax != null) m.limMaxDeg = lmax;
      if (rest != null) m.restDeg = rest;
      if (def != null) m.defaultPosDeg = def;
      persistMotors();
      bus.emit("motor-cfg-changed", m);
    },
    setLimits: function (id, min, max, maxSpd, maxIq) {
      var m = this.find(id);
      if (!m) return false;
      var lo = Number(min), hi = Number(max);
      if (!isFinite(lo) || !isFinite(hi) || lo >= hi) {
        log.error("限位未保存：下限必须小于上限");
        return false;
      }
      var sp = (maxSpd == null || maxSpd === "") ? null : Number(maxSpd);
      var iq = (maxIq == null || maxIq === "") ? null : Number(maxIq);
      if (sp != null && (!isFinite(sp) || sp <= 0)) { log.error("最大速度必须大于 0，或留空不检查"); return false; }
      if (iq != null && (!isFinite(iq) || iq <= 0)) { log.error("最大电流必须大于 0，或留空不检查"); return false; }
      m.limMinDeg = round2(lo); m.limMaxDeg = round2(hi);
      m.limMaxSpd = sp == null ? null : round2(sp); m.limMaxIq = iq == null ? null : round2(iq);
      m.alarm = "";
      if (APP.limit) APP.limit.clear(m.id);
      log.ok("限位已保存：" + m.name + " [" + lo + ", " + hi + "]°，速度 " + (sp == null ? "不限" : sp + "°/s") + "，电流 " + (iq == null ? "不限" : iq + "A"));
      persistMotors();
      if (APP.real && APP.real.active) APP.real.pushLimits(m.id, lo, hi, sp, iq);
      bus.emit("motor-cfg-changed", m);
      return true;
    },
    markRest: function (id) {
      var m = this.find(id);
      if (!m) return;
      m.restDeg = round2(m.angle());
      m.restDegDate = new Date().toISOString().slice(0, 10);
      m.restStale = false;
      if (!m.turnDeg) m.turnDeg = (m.proto === "V44") ? 12.78 : (m.proto === "V43" ? 10 : null);
      persistMotors();
      log.ok("已记为上电位置：" + m.name + " " + U.fmt(m.restDeg, 2) + "°");
      bus.emit("motor-cfg-changed", m);
      return this.pushRestPose([id]);
    },
    setDefault: function (id) {
      var m = this.find(id);
      if (!m) return;
      m.defaultPosDeg = round2(m.angle());
      persistMotors();
      log.ok("默认位置已更新：" + m.name + " " + U.fmt(m.defaultPosDeg, 2) + "°");
      bus.emit("motor-cfg-changed", m);
    },
    goDefault: function (id) {
      if (readOnlyBlocked("回默认位置")) return;
      var list = id == null ? this.motors : [this.find(id)];
      var self = this;
      list.forEach(function (m) {
        if (!m || m.defaultPosDeg == null) return;
        self.moveTo(m.id, m.defaultPosDeg);
      });
    },
    snapshot: function () {
      var ang = {};
      this.motors.forEach(function (m) { ang[m.id] = m.angle(); });
      var d = new Date();
      function p(n) { return String(n).length < 2 ? "0" + n : String(n); }
      return {
        date: d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
              p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()),
        angles: ang
      };
    },
    poseText: function (snap) {
      if (!snap) return "未记录";
      var self = this;
      return snap.date + " · " + this.motors.map(function (m) {
        var v = snap.angles[m.id];
        return "#" + m.id + " " + (v == null ? "—" : U.fmt(v, 1) + "°");
      }).join(" ");
    },
    poses: function () { return store.cfg.poses || {}; },
    markRestAll: function (ids) {
      var snap = this.snapshot();
      store.cfg.poses = store.cfg.poses || {};
      store.cfg.poses.rest = snap;
      store.save();
      var written = 0;
      this.motors.forEach(function (m) {
        /* ids 可选：顶栏/单台入口只记「参与核对的那几台」（V3 没有多圈计圈，记了也不参与判定），
           这样确认框里列出的台数与真正写下去的台数一致。 */
        if (ids && ids.indexOf(m.id) < 0) return;
        written++;
        m.restDeg = snap.angles[m.id];
        m.restDegDate = snap.date.slice(0, 10);
        m.restStale = false;
        if (!m.turnDeg) m.turnDeg = (m.proto === "V44") ? 12.78 : (m.proto === "V43" ? 10 : null);
      });
      persistMotors();
      log.ok("已记录整机上电位置（一组关节角，" + written + " 个）：" + snap.date);
      bus.emit("motors-changed");
      bus.emit("pose-changed");
      return this.pushRestPose(null);
    },

    /* 上电位置档案（上电参考位角 + 一圈角度 + 日期）同步到控制器。
       为什么必须下发：丢圈校正的判定在 Jetson 侧用**控制器档案**做（网关 0x0F 读 /get_registry），
       只记在界面本地的话，控制器侧像 #3 这类台永远没档案，核对永远是「缺档案」（2026-11-12 实况）。
       只写档案、不发运动；V3 没有多圈计圈，跳过。 */
    pushRestPose: function (ids) {
      var list = this.motors.filter(function (m) {
        if (m.proto === "V3") return false;
        if (ids && ids.indexOf(m.id) < 0) return false;
        return m.restDeg != null && isFinite(Number(m.restDeg));
      });
      if (!APP.real || !APP.real.active || !APP.real.link) {
        if (list.length) log.info("上电位置只记在本机（真机未连接）：控制器侧档案没有更新");
        return Promise.resolve();
      }
      var chain = Promise.resolve(), okN = 0, failN = 0;
      list.forEach(function (m) {
        chain = chain.then(function () {
          return APP.real.pushRegistry(registryEntry(m, true, true)).then(function () { okN++; })
            .catch(function (err) {
              failN++;
              log.warn("上电位置档案同步失败 #" + m.id + "：" + err.message);
            });
        });
      });
      return chain.then(function () {
        if (okN) log.ok("上电位置档案已同步到控制器：" + okN + " 台" + (failN ? ("，失败 " + failN + " 台") : ""));
      });
    },

    /* 上电位置核对（2026-11-11；2026-11-12 起真机走控制器档案）
       真机：逐台 POST /rest/fix(apply=false) → 网关 0x0F 用控制器档案判定，界面只显示；
       离线：用本机档案自检。真正的显示偏移修正走同一个 0x0F 的 apply=true（只改档案 E4）。 */
    checkRest: function () {
      var results = [], self = this;
      this.motors.forEach(function (m) {
        if (m.proto === "V3" || m.restDeg == null) return;
        var turn = Number(m.turnDeg);
        if (!isFinite(turn) || turn <= 0) turn = (m.proto === "V44") ? 12.78 : 10.0;
        var ang = m.angle();
        var short = Number(m.restDeg) - ang;
        var N = Math.round(short / turn);
        var resid = short - N * turn;
        var ok = Math.abs(resid) <= 2.0;
        results.push({ id: m.id, name: m.name, rest: Number(m.restDeg), angle: ang,
          short: short, turn: turn, N: N, resid: resid, ok: ok, stale: !!m.restStale });
      });
      if (!results.length) {
        log.warn("上电位置核对：没有可核对的 V4 档案，先点「记录上电位置」");
      } else {
        results.forEach(function (r) {
          var txt;
          if (r.stale) txt = "档案已失效（设零后需重标）";
          else if (r.ok && r.N === 0) txt = "正常（差 " + U.fmt(r.short, 2) + "°）";
          else if (r.ok) txt = "疑似" + (r.N > 0 ? "少" : "多") + Math.abs(r.N) + "圈（差 " + U.fmt(r.short, 2) + "°，残差 " + U.fmt(r.resid, 2) + "°）";
          else txt = "差 " + U.fmt(r.short, 2) + "°（非整圈；可能不在上电位置）";
          r.text = "#" + r.id + " " + r.name + "：" + txt;
        });
        var bad = results.filter(function (r) { return !r.ok || r.N !== 0 || r.stale; });
        if (!bad.length) log.ok("上电位置核对：各台与档案一致");
        else log.warn("上电位置核对：" + bad.map(function (r) { return r.text; }).join("；") +
          "。若臂确实在上电参考位，请用 Jetson rest_calib.py 校正 E4；demo 不自动改。");
      }
      bus.emit("rest-check", { results: results });
      return results;
    },

    setDefaultAll: function () {
      var snap = this.snapshot();
      store.cfg.poses = store.cfg.poses || {};
      store.cfg.poses.def = snap;
      store.save();
      this.motors.forEach(function (m) { m.defaultPosDeg = round2(snap.angles[m.id]); });
      persistMotors();
      log.ok("已设为整机默认位置（一组关节角，" + this.motors.length + " 个）：" + snap.date);
      bus.emit("motors-changed");
      bus.emit("pose-changed");
      return this.pushDefaultPose();
    },
    /* 把整机默认位置同步到控制器档案（每台 defaultPosDeg）。
       为什么必须同步：手柄接在 Jetson 上、脱离界面运行，它双击 Y 只能发「回默认位置」的语义命令，
       目标角由控制器档案决定；界面本地快照不下发，两条路径就会各回各的姿态（2026-11-12 用户报）。
       只写档案、不发运动；失败逐台记日志，界面本地快照仍然有效。 */
    pushDefaultPose: function () {
      var self = this;
      if (!APP.real || !APP.real.active || !APP.real.link) {
        log.info("默认位置只记在本机（真机未连接）：手柄回默认仍用控制器档案里的旧姿态");
        return Promise.resolve();
      }
      var snap = (store.cfg.poses || {}).def;
      var chain = Promise.resolve(), okN = 0, failN = 0;
      this.motors.forEach(function (m) {
        var v = snap && snap.angles ? snap.angles[m.id] : null;
        if (v == null) v = m.defaultPosDeg;
        if (v == null || !isFinite(Number(v))) return;
        chain = chain.then(function () {
          var e = registryEntry(m, true);
          e.default_pos_deg = round2(Number(v));
          return APP.real.pushRegistry(e).then(function () { okN++; })
            .catch(function (err) {
              failN++;
              log.error("默认位置同步到控制器失败：#" + m.id + " " + m.name + "：" + err.message);
            });
        });
      });
      return chain.then(function () {
        if (okN) log.ok("默认位置已同步到控制器：" + okN + " 台（手柄脱离界面也回同一姿态）");
        if (failN) log.warn("默认位置同步：成功 " + okN + " 台、失败 " + failN + " 台");
      });
    },
    /* 按电机编号从后往前依次回默认位置（每台间隔 stepMs，前一台到不了位不影响后一台） */
    goDefaultAllSeq: function (stepMs, force) {
      if (this.estop) { log.error("已锁定：已拦截『回默认位置』"); return; }
      if (readOnlyBlocked("回默认位置")) return;
      var self = this, gap = Math.max(0, Number(stepMs) || 200);
      var snap = (store.cfg.poses || {}).def;
      var list = this.motors.slice().sort(function (a, b) { return b.id - a.id; });
      var n = 0;
      list.forEach(function (m, i) {
        var v = snap && snap.angles && snap.angles[m.id] != null ? snap.angles[m.id] : m.defaultPosDeg;
        if (v == null) return;
        setTimeout(function () { self.moveTo(m.id, v, !!force); }, i * gap);
        n++;
      });
      if (!n) { log.warn("没有可用的默认位置，什么都没发"); return; }
      log.info("回默认位置：按编号从后往前依次下发，" + n + " 台，间隔 " + gap + " ms" + (snap ? "（快照 " + snap.date + "）" : "（无快照，用各电机默认角）"));
    },
    goDefaultAll: function () {
      if (this.estop) { log.error("已锁定：已拦截『回默认位置』"); return; }
      if (readOnlyBlocked("回默认位置")) return;
      var snap = (store.cfg.poses || {}).def;
      var self = this, n = 0;
      if (snap) {
        this.motors.forEach(function (m) {
          var v = snap.angles[m.id];
          if (v == null) return;
          self.moveTo(m.id, v);
          n++;
        });
        log.info("回默认位置：按 " + snap.date + " 记录的整机组关节角下发，共 " + n + " 台");
      } else {
        this.motors.forEach(function (m) {
          if (m.defaultPosDeg == null) return;
          self.moveTo(m.id, m.defaultPosDeg);
          n++;
        });
        log.warn("还没有整机默认位置快照，按各电机 defaultPosDeg 下发，共 " + n + " 台");
      }
    },
    scan: function () {
      var self = this;
      if (APP.real && APP.real.active) {
        if (!APP.real.link) {
          log.warn("真机遥测未连接：本次不盘点，也不会用模拟结果冒充。等右上角恢复“真机已连接”后再点。");
          return;
        }
        /* 只读盘点：新栈的 /scan 是显式降级（不发探测帧，只报已注册/已有视图），
           首行不能写“探测”，否则用户以为已经扫过一遍总线（P3-E M6）。 */
        log.info("只读盘点 1~32 号：本栈不探测总线，只报已注册/已有视图，不会发现新电机…");
        return APP.real.scan(1, 32).then(function (j) {
          if (!j || !j.ok) {
            log.error("扫描失败：" + ((j && (j.error || j.msg)) || "控制器未确认"));
            return;
          }
          var ids = (j.online_ids || []).map(Number);
          self.motors.forEach(function (m) { m.online = ids.indexOf(Number(m.id)) >= 0; });
          log.ok("盘点完成：在线 " + ids.length + " 台 [" + ids.join(", ") + "]，注册表 " +
            self.motors.length + " 台");
          log.info("本栈不探测总线：以上是已有视图与注册表，未发现新电机（接线/新装电机要么走写路径，要么用旧栈探测）");
          if (j.diag) log.info(j.diag);
          bus.emit("motors-changed");
          return j;
        }).catch(function (e) { log.error("扫描请求失败：" + e.message); });
      }
      log.info("模拟模式：开始扫描 1~32 号（模拟）…");
      setTimeout(function () {
        var found = self.motors.length;
        log.ok("模拟扫描完成：在线 " + found + " 台，注册表 " + self.motors.length + " 台（模拟结果，不代表真实总线）");
        bus.emit("motors-changed");
      }, 250);
    }
  };

  /* ---------- 真机遥测（P6.1，只读）----------
     浏览器不能开原始 TCP：由本机 real_bridge.py 把 Jetson 的 0x06 遥测帧转成 SSE，
     这里只订阅、只显示；本对象没有任何发命令的路径。
     事件: {type:"motor",id,t,online,deg,vel,cur,src,err} / {type:"status",mode,...} / {type:"link",up} */
  /* 控制器档案条目：字段名与 arm_interfaces/msg/RegistryEntry.msg 一一对应。
     null 在网关上转成 NaN，表示“未设/未标定”。 */
  function registryEntry(m, metaOnly, withRest) {
    function n(v) { return (v == null || v === "") ? null : round2(v); }
    return {
      id: Number(m.id),
      name: String(m.name || ""),
      proto: String(m.proto || "V44"),
      gear: Math.max(1, Number(m.gear) || 1),
      dir: Number(m.dir) === -1 ? -1 : 1,
      /* metaOnly：不传空值以外的标定字段，控制器保留已有值（设置页不覆盖标定）。 */
      e0_deg: metaOnly ? null : n(m.E0),
      e0_date: metaOnly ? "" : String(m.E0Date || ""),
      e4_deg: metaOnly ? null : n(m.E4),
      lim_min_deg: metaOnly ? null : n(m.limMinDeg),
      lim_max_deg: metaOnly ? null : n(m.limMaxDeg),
      lim_max_spd: metaOnly ? null : n(m.limMaxSpd),
      lim_max_iq: metaOnly ? null : n(m.limMaxIq),
      default_pos_deg: metaOnly ? null : n(m.defaultPosDeg),
      note: String(m.note || ""),
      rest_deg: (withRest || !metaOnly) ? n(m.restDeg) : null,
      rest_deg_date: (withRest || !metaOnly) ? String(m.restDegDate || "") : "",
      turn_deg: (withRest || !metaOnly) ? n(m.turnDeg) : null
    };
  }

  function realUrl() {
    var u = (APP.store.cfg.rates && APP.store.cfg.rates.realBridgeUrl) || "http://127.0.0.1:8899";
    return u.replace(/\/$/, "");
  }

  APP.real = {
    /* 只读栈（mode=6 + lock_reason=3）：界面侧所有运动入口的统一判据。 */
    readOnlyStack: function () { return isReadOnlyStack(); },
    get active() { return REAL.active; },
    get status() { return REAL.status; },
    get link() { return REAL.link; },
    get jetson() { return REAL.jetson || ""; },
    get jetsonHost() { return REAL.jetsonHost || ""; },
    get lastTelemetryMs() { return REAL.lastTelemetryMs; },
    get cmdBusy() { return REAL.cmdBusy; },
    get cmdQueueLength() { return REAL.cmdQueue.length; },
    start: function () {
      if (REAL.active) return true;
      if (typeof EventSource === "undefined") {
        log.warn("当前环境不支持 EventSource，无法订阅真机遥测");
        return false;
      }
      REAL.active = true;
      REAL.link = false;
      REAL.lastTelemetryMs = 0;
      REAL.bridge = realUrl();
      /* 默认按失能态进入真机：0x80 后界面的 Motor.disabled 不跨刷新保存，
         重开页面时不能假装电机还带力；首次运动先发 stop-hold 恢复上力，不再要求点「使能」。 */
      mock.motors.forEach(function (m) {
        m.disabled = true;
        m.alarm = "";
        if (APP.limit) APP.limit.clear(m.id);
      });
      log.warn("真机连接：四台按「已失能」处理；首次运动会先发停止保持恢复上力");
      if (mock.rec) { mock.rec.real = true; mock.rec.sessions = []; mock.rec.sessionsFull = false; mock.rec.active = false; mock.rec._sig = ""; }
      /* 真机模式: 第一条 IMU 真数据到达前，界面显示“—”，不把上一轮模拟值当实时值 */
      (mock.imus || []).forEach(function (im) {
        im.realSeen = false; im.lastRealMs = 0; im.realUuid = "";
        im.uuidWarned = false; im._lastBucket = null;
      });
      bus.emit("real-link", false);
      log.info("真机模式：订阅 " + REAL.bridge + "/events；运动指令走 /cmd，需 real_bridge 以 --allow-commands 启动");
      this._connect();
      return true;
    },
    stop: function () {
      REAL.active = false;
      REAL.link = false;
      if (mock.rec) mock.rec.real = false;
      if (REAL.es) { try { REAL.es.close(); } catch (e) {} REAL.es = null; }
      bus.emit("real-link", false);
      log.warn("已停止订阅真机遥测");
    },
    sendCommand: function (cmd) {
      var isSafety = (cmd.kind === 3 || cmd.kind === 4);
      if (!REAL.active) {
        if (cmd.kind === 4) bus.emit("disable-failed", { motor_id: cmd.motor_id, reason: "真机未连接" });
        return false;
      }
      if (!REAL.link) {
        if (cmd.kind === 4) bus.emit("disable-failed", { motor_id: cmd.motor_id, reason: "遥测未连接" });
        log.warn("真机遥测未连接，指令未发送");
        return false;
      }
      /* 命令串行队列：浏览器并发 fetch 到桥的到达顺序不保证；这里保证“按下→松开”
         的顺序。停止/失能是安全指令：清掉所有排队点动（以及本台待执行的位置命令），
         并插到已有安全指令之后、普通运动指令之前，避免它们排在一串运动命令后面，
         同时不破坏“先停止、后失能”的先后。 */
      if (isSafety) {
        REAL.cmdQueue = REAL.cmdQueue.filter(function (x) {
          if (x.kind === 6) return false;
          if (x.motor_id === cmd.motor_id && (x.kind === 1 || x.kind === 2 || x.kind === 5)) return false;
          return true;
        });
        /* 安全指令要插到队首，但必须排在已排队的停止/失能之后：
           失能(kind=4)绝不能被后插入的停止保持(kind=3)反超，否则会变成
           “先失能、后重新上力”。保留同一台已有安全指令的先后顺序。 */
        var safeIdx = 0;
        while (safeIdx < REAL.cmdQueue.length &&
               (REAL.cmdQueue[safeIdx].kind === 3 || REAL.cmdQueue[safeIdx].kind === 4 ||
                REAL.cmdQueue[safeIdx].kind === 7)) safeIdx++;
        REAL.cmdQueue.splice(safeIdx, 0, cmd);
      } else if (cmd.kind === 6) {
        REAL.cmdQueue = REAL.cmdQueue.filter(function (x) {
          return !(x.kind === 6 && x.motor_id === cmd.motor_id);
        });
        REAL.cmdQueue.push(cmd);
      } else {
        REAL.cmdQueue.push(cmd);
      }
      if (REAL.cmdQueue.length > 40) {
        var drop = -1;
        for (var qi = 0; qi < REAL.cmdQueue.length; qi++) {
          if (REAL.cmdQueue[qi].kind === 6) { drop = qi; break; }
        }
        if (drop >= 0) REAL.cmdQueue.splice(drop, 1);
      }
      this._pumpCommands();
      return true;
    },
    pushLimits: function (id, lo, hi, sp, iq) {
      /* 界面限幅 → bridge /limits → 网关 0x0A → controller /set_limits。
         只写 registry，不发运动；controller 自己校验 min<max。 */
      if (!REAL.active) return;
      var body = { motor_id: Number(id), lim_min_deg: lo, lim_max_deg: hi,
                   lim_max_spd: sp, lim_max_iq: iq };
      fetch(realUrl() + "/limits", { method: "POST", headers: { "Content-Type": "application/json" },
                                     body: JSON.stringify(body) })
        .then(function (r) { return r.json(); }).then(function (j) {
          /* /limits 现在与 /calib 一样同步等网关 0x08 ACK：ok=true 表示 controller 已受理
             并写入 registry；失败带回原因，不再拿“已写出”当“已生效”。 */
          if (!j || !j.ok) log.warn("限位写入失败（网关/控制器没有确认）：" + ((j && j.error) || "未知原因"));
          else log.info("限位已写入 Jetson controller：" + id + "（网关已回执）");
        }).catch(function (e) { log.warn("限幅同步请求失败：" + e.message); });
    },
    resetSafety: function () {
      /* 整臂锁定复位 → bridge /reset → 网关整臂复位帧 → controller /arm/safety_reset。
         只清控制器的软件锁：不发运动、不让电机重新上力、不改任何档案。
         复位是否允许由 controller 判断，拒绝原因原样回在返回体里。 */
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      return fetch(realUrl() + "/reset", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
      }).then(function (r) { return r.json(); });
    },
    setCalib: function (id, calibDeg) {
      /* 界面标定 → bridge /calib → gateway 0x0B → controller /set_calib。
         只写 controller 档案（E0/E4 + 限位/参考位/默认位置一起平移），不写 ROM。 */
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      return fetch(realUrl() + "/calib", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ motor_id: Number(id), calib_deg: Number(calibDeg) })
      }).then(function (r) { return r.json(); });
    },
    clearRestGate: function () { REAL.restGate = false; persistRestGate(false); },
    restFix: function (id, apply) {
      /* 上电参考位核对/修正 → bridge /rest/fix → 网关 0x0F → controller 档案。
         apply=false 只核对；apply=true 只写显示偏移 E4，不发运动。 */
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      if (!REAL.link) return Promise.reject(new Error("遥测未连接"));
      return fetch(realUrl() + "/rest/fix", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ motor_id: Number(id), apply: !!apply })
      }).then(function (r) { return r.json(); });
    },
    pushRegistry: function (entry) {
      /* 界面档案 → bridge /registry → 网关 0x0C → controller /set_registry。
         只写 registry，不动电机；调用方负责把失败显示给用户。 */
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      if (!REAL.link) return Promise.reject(new Error("遥测未连接"));
      return fetch(realUrl() + "/registry", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ op: "set", entry: entry })
      }).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) throw new Error((j && (j.error || j.msg)) || "控制器未确认");
        return j;
      });
    },
    removeRegistry: function (id) {
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      if (!REAL.link) return Promise.reject(new Error("遥测未连接"));
      return fetch(realUrl() + "/registry", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ op: "remove", motor_id: Number(id) })
      }).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) throw new Error((j && (j.error || j.msg)) || "控制器未确认");
        return j;
      });
    },
    scan: function (start, end) {
      if (!REAL.active) return Promise.reject(new Error("真机未连接"));
      if (!REAL.link) return Promise.reject(new Error("遥测未连接"));
      return fetch(realUrl() + "/scan", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ start_id: Number(start || 1), end_id: Number(end || 32) })
      }).then(function (r) { return r.json(); });
    },
    readGamepadCtl: function () {
      /* 连接/刷新时把 Jetson 手柄本地急停状态拉回界面，避免两边状态不一致。 */
      if (!REAL.active || !REAL.jetsonHost) return;
      var url = "http://" + REAL.jetsonHost + ":8899/api/gamepad-ctl";
      fetch(url, { method: "GET" }).then(function (r) { return r.json(); }).then(function (j) {
        var st = j && j.state;
        if (st && typeof st.estop === "boolean" && st.estop !== mock.estop) {
          mock.setEstop(st.estop, { fromGamepad: true });
        }
        /* 2026-11-18：生产路径回到旧栈，restGate 是手柄节点的真状态；刷新/重连必须
           把它拉回界面，否则门开着而新页面会静默放行运动（11-18 事故后的安全缺口）。
           只跳过“只读栈”（mode=6 + lock_reason=3）：它不维护这个门。
           安全闩锁（mode=6 + lock_reason=4）走写路径，必须继续同步 restGate。 */
        var _readOnlyStack = REAL.status && Number(REAL.status.mode) === 6
          && Number(REAL.status.lock_reason) === 3;
        if (st && typeof st.restGate === "boolean" && !_readOnlyStack) {
          if (st.restGate && !REAL.restGate) {
            /* 2026-11-20 修（用户实测"每次 F5 都弹掉电"）：控制文件里的 restGate=true 是
               上一次掉电/闩锁事件的残留（reason 示例"整臂全失联锁定"），控制器现在
               mode=1 根本没锁定时不能拿它弹确认框，否则每次刷新都要人再点一遍。
               只有控制器确实处于锁定档时才采纳；否则把文件回写成 false，避免下次再读到。 */
            var _ctrlLocked = !!(REAL.status && (Number(REAL.status.mode) === 6
              || Number(REAL.status.lock_reason) === 1));
            if (_ctrlLocked) {
              REAL.restGate = true;
              persistRestGate(true);
              bus.emit("rest-gate", { lost: [], all: true, status: REAL.status, source: "ctl" });
            } else if (REAL.status) {
              persistRestGate(false);
              try {
                APP.real.gamepadCtl({ restGate: false, restGateReason: "" });
              } catch (e) { /* 8899 不在时忽略 */ }
            }
          } else if (!st.restGate && REAL.restGate) {
            REAL.restGate = false;
            persistRestGate(false);
            bus.emit("rest-gate-cleared", { text: "", passive: true });
          }
        }
      }).catch(function () { /* 服务未开时静默；不要干扰真机遥测 */ });
    },
    gamepadCtl: function (obj) {
      /* 界面按钮 → Jetson input_map_sync(8899) 的控制状态文件；
         手柄节点轮询后同步本地急停/失能。Windows 直连同一局域网，不经过 bridge，
         这样 UI 的急停/失能也能让 Jetson 手柄本地锁存。 */
      if (!REAL.active || !REAL.jetsonHost) {
        log.warn("手柄控制同步跳过：真机未连接或尚未收到 Jetson 地址");
        return;
      }
      var url = "http://" + REAL.jetsonHost + ":8899/api/gamepad-ctl";
      var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
      var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, 1500) : null;
      var opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(obj) };
      if (ctrl) opts.signal = ctrl.signal;
      return fetch(url, opts).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) {
          var err = (j && j.error) || "未知原因";
          log.warn("手柄控制同步失败：" + err);
          return { ok: false, error: err };
        }
        return { ok: true, state: j.state };
      }).catch(function (e) {
        log.warn("手柄控制同步失败：" + e.message + "（Jetson 8899 是否在运行？）");
        return { ok: false, error: e.message };
      }).finally(function () { if (timer) clearTimeout(timer); });
    },
    _clearDisableWatch: function (mid, seq) {
      var id = Number(mid);
      if (seq != null) {
        REAL.disableDone[Number(seq)] = true;
        setTimeout(function () { delete REAL.disableDone[Number(seq)]; }, 10000);
      }
      var w = REAL.disableWatch[id];
      if (!w) return;
      if (seq != null && w.seq != null && Number(seq) !== Number(w.seq)) return;
      clearTimeout(w.timer);
      delete REAL.disableWatch[id];
    },
    _armDisableWatch: function (mid, seq) {
      var id = Number(mid);
      var s = (seq == null ? null : Number(seq));
      this._clearDisableWatch(id);
      /* 只读栈：gateway 在 0x07 处整帧丢弃，控制器不会产生任何回执。
         这里挂 5 s 看护只会把“根本没发”报成“失能没有成功”，把原因错归到电机（P3-E M2）。
         2026-11-20：新栈失能要等“停住确认（≤1 s）→ 0x80 → 回显重试（≤3 次）”，
         2.5 s 会把正常时序报成失败，阈值放宽到 5 s（文案同步说 5 s）。 */
      if (isReadOnlyStack()) {
        log.warn("只读栈：失能未下发到控制器，不启动 5 s 确认看护（不是电机/总线故障）");
        return;
      }
      /* 网关刚拒收过命令（ACK seq=0 的网关级拒收，或这条 seq 已记录为拒收）：
         命令根本没到控制器，挂看护只会把“没到控制器”报成“电机没执行”。 */
      if (Date.now() < REAL.gatewayRejectUntil) {
        log.warn("网关拒收过命令（没有到控制器），不启动 5 s 失能确认看护");
        return;
      }
      if (s != null && REAL.cmdRejected[s]) {
        log.warn("网关已拒收这条失能命令（没有到控制器）：#" + id + "，不启动 5 s 看护");
        return;
      }
      /* 控制器结果可能比 /cmd 的 HTTP 响应先到（SSE 与 HTTP 两条路）；
         已经见过的序号不要再挂超时，否则会误报“没收到执行确认”。 */
      if (s != null && REAL.disableDone[s]) return;
      var rec = { timer: null, seq: s };
      rec.timer = setTimeout(function () {
        if (REAL.disableWatch[id] !== rec) return;
        delete REAL.disableWatch[id];
        if (Date.now() < REAL.gatewayRejectUntil) {
          log.warn("网关拒收过命令（没有到控制器）：#" + id + " 的失能确认看护不报警");
          return;
        }
        /* 2026-11-20：超时只说明“回执没等到”，不说明电机已经卸力；文案必须让人先支撑/急停。 */
        log.error("失能回执未确认（电机可能仍在保持，先支撑/急停，不要当已卸力）：#" + id
          + " 在 5 s 内没有收到执行确认；请立即锁定并检查电机与总线");
        bus.emit("disable-failed", { motor_id: id,
                                     reason: "失能回执未确认（电机可能仍在保持，先支撑/急停，不要当已卸力）" });
      }, 5000);
      REAL.disableWatch[id] = rec;
    },
    _pumpCommands: function () {
      if (REAL.cmdBusy || !REAL.cmdQueue.length) return;
      var cmd = REAL.cmdQueue.shift();
      REAL.cmdBusy = true;
      var self = this;
      var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
      var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, 2000) : null;
      var opts = { method: "POST", headers: { "Content-Type": "application/json" },
                   body: JSON.stringify(cmd) };
      if (ctrl) opts.signal = ctrl.signal;
      fetch(realUrl() + "/cmd", opts).then(function (r) { return r.json(); }).then(function (j) {
        if (!j || !j.ok) {
          log.error("真机指令被拒：" + ((j && j.error) || "未知原因"));
          if (cmd.kind === 4) bus.emit("disable-failed", { motor_id: cmd.motor_id, reason: (j && j.error) || "发送被拒" });
        } else if (cmd.kind === 4) {
          /* 只读栈只可能“桥收到了”，永远到不了控制器：不挂看护，也不弹红条。 */
          if (isReadOnlyStack()) {
            log.warn("只读栈：失能未下发到控制器（写路径未开启，不是故障）");
          } else {
            self._armDisableWatch(cmd.motor_id, j.seq);
          }
        }
      }).catch(function (e) {
        log.warn("真机指令发送失败：" + e.message);
        if (cmd.kind === 4) bus.emit("disable-failed", { motor_id: cmd.motor_id, reason: "命令未送达" });
      }).finally(function () {
        if (timer) clearTimeout(timer);
        REAL.cmdBusy = false;
        self._pumpCommands();
      });
    },
    _connect: function () {
      var self = this;
      var es = new EventSource(realUrl() + "/events");
      REAL.es = es;
      es.onopen = function () {
        REAL.link = true;
        bus.emit("real-link", true);
        log.ok("真机遥测已连接：" + realUrl());
      };
      es.onerror = function () {
        if (REAL.link) log.warn("真机遥测断开，浏览器会自动重连");
        REAL.link = false;
        bus.emit("real-link", false);
      };
      es.onmessage = function (ev) {
        var obj;
        try { obj = JSON.parse(ev.data); } catch (e) { return; }
        self._apply(obj);
      };
    },
    _apply: function (obj) {
      /* 数据年龄：任意一条遥测都算“有数据”；界面只用它做新鲜度指示 */
      REAL.lastTelemetryMs = Date.now();
      if (obj.type === "motor") {
        var m = null;
        for (var i = 0; i < mock.motors.length; i++) if (mock.motors[i].id === obj.id) { m = mock.motors[i]; break; }
        if (!m) return;
        m.online = !!obj.online;
        m.realDeg = (obj.deg == null) ? null : Number(obj.deg);
        m.realVel = (obj.vel == null) ? null : Number(obj.vel);
        m.realCur = (obj.cur == null) ? null : Number(obj.cur);
        m.realErr = obj.err || 0;
        if (m.realDeg != null) m.raw = m.out2rot(m.realDeg);
        if (APP.ui && APP.ui.pushRealSample) APP.ui.pushRealSample(obj);
        checkMoveWatch(m);
        if (APP.limit) APP.limit.monitor(m);
      } else if (obj.type === "cmd_ack") {
        /* 网关 0x08 ACK 的拒收回执（real_bridge 只推 ok=false；点动逐条 ACK 不推）。
           它表示命令在网关处就被丢弃、**没有到控制器**——绝不能写成“电机没执行”。
           网关对 0x07 的拒绝分支回 seq=0/motor_id=0（gateway_node.py:828 传 0,0）：
           - seq>0 且 kind 已知：按 seq 精确清看护；
           - seq=0 / kind 缺失：网关级全局拒收，只做全局提示，并压住随后 1.5 s 的
             移动/失能看护，避免 900 ms/5 s 后误报“电机侧没执行”。 */
        if (obj.ok === false) {
          var ackKind = (obj.kind == null || obj.kind === "") ? null : Number(obj.kind);
          var ackMid = (obj.motor_id == null) ? null : Number(obj.motor_id);
          var ackSeq = (obj.seq == null) ? null : Number(obj.seq);
          var ackReason = String(obj.error || "未知原因");
          var ackNames = { 1: "定位", 2: "相对移动", 3: "停止保持", 4: "失能", 5: "回默认位置", 6: "点动", 7: "使能" };
          var ackWhat = (ackMid != null && ackMid > 0)
            ? ("#" + ackMid + " " + (ackNames[ackKind] || "指令"))
            : (ackNames[ackKind] || "指令");
          log.error("网关拒收（命令没有到控制器）：" + ackWhat + "（" + ackReason + "）");
          if (ackSeq != null && ackSeq > 0 && ackKind != null) {
            REAL.cmdRejected[ackSeq] = { at: Date.now(), kind: ackKind, motor_id: ackMid, error: ackReason };
            setTimeout(function () { delete REAL.cmdRejected[ackSeq]; }, 10000);
            if (ackKind === 4 && ackMid != null) {
              var dw = REAL.disableWatch[ackMid];
              if (dw && dw.seq != null && Number(dw.seq) === ackSeq) {
                clearTimeout(dw.timer);
                delete REAL.disableWatch[ackMid];
              }
            }
            if ((ackKind === 1 || ackKind === 2 || ackKind === 5 || ackKind === 6) && ackMid != null) {
              clearMoveWatch(ackMid);
            }
          } else {
            REAL.gatewayRejectUntil = Date.now() + 1500;
          }
          if (ackKind === 4) {
            bus.emit("disable-failed", { motor_id: (ackMid != null && ackMid > 0) ? ackMid : null,
                                         reason: "网关拒收：" + ackReason });
          }
          /* 2026-11-20：停止保持被网关拒收时，命令没有到控制器，停没停住完全未知。
             普通“网关拒收”容易被当成一次无关紧要的发送失败，这里必须显眼并原样带出原因。 */
          if (ackKind === 3) {
            log.error("停止未确认：" + ackWhat + "（" + ackReason + "；命令没有到控制器）");
            bus.emit("stop-unconfirmed", {
              kind: 3, motor_id: (ackMid != null && ackMid > 0) ? ackMid : null,
              reason: ackReason, source: "ack"
            });
          }
        }
      } else if (obj.type === "cmd_result") {
        REAL.lastCmd = obj;
        if (Number(obj.kind) === 4 && APP.real && APP.real._clearDisableWatch) APP.real._clearDisableWatch(obj.motor_id, obj.seq);
        var kindNames = { 1: "定位", 2: "相对移动", 3: "停止保持", 4: "失能", 5: "回默认位置", 6: "点动", 7: "使能" };
        var head = "#" + obj.motor_id + " " + (kindNames[Number(obj.kind)] || "指令");
        var plainReason = function (r) {
          return String(r || "未知原因")
            .replace(/失能回显确认/g, "失能已确认")
            .replace(/失能未回显/g, "没收到电机确认");
        };
        var _kindNo = Number(obj.kind);
        if (obj.ok) {
          delete REAL.outrankRetry[Number(obj.motor_id)];
          log.ok("控制器允许：" + head + "（" + plainReason(obj.reason || "已下发") + "）");
          /* 2026-11-20：停止保持的 ok=true 只代表“已入队”，真正停住靠控制器 1 s 角度确认。
             回执若还带 error，说明确认有问题，不能按普通成功翻过去。 */
          if (_kindNo === 3 && obj.error) {
            log.error("停止未确认：" + head + "（" + plainReason(obj.error) + "）");
            bus.emit("stop-unconfirmed", { kind: 3, motor_id: obj.motor_id, reason: String(obj.error),
                                           text: plainReason(obj.error), source: "result" });
          }
        } else if (_kindNo === 4) {
          /* “被新的失能命令取代”不是失败：同一台同时收到两条失能（界面逐台 + 手柄节点整组），
             controller 只保留最新那条，旧的那条按“被取代”回报，而这台确实已经被新命令失能。
             用户 2026-11-12 报的红色横幅就是这句误报，这里降级为普通提示，仍以新命令的回显为准。 */
          if (/被新的失能命令取代/.test(String(obj.reason || ""))) {
            log.info("失能命令已被更新的失能命令覆盖：" + head + "（" + plainReason(obj.reason) + "），以新命令的结果为准");
          } else {
            /* 失能是安全指令：controller 只有收到 0x80 回显才报成功；失败必须显眼，
               不能让界面继续显示“已失能”而电机实际还带力。 */
            log.error("失能没有成功：" + head + "（" + plainReason(obj.reason) + "）——请立即锁定并检查总线");
            bus.emit("disable-failed", { motor_id: obj.motor_id, reason: plainReason(obj.reason) });
          }
        } else if (_kindNo === 3) {
          /* 新栈停止保持的 ACK 只代表“已入队”，1 s 角度确认失败才会回 ok=false，
             随后可能升级成整臂闩锁（mode=6 + lock_reason=4）。这里把原因原样带出来，
             让用户看到“没停住”，而不是一条泛泛的“控制器拒绝”。 */
          log.error("停止未确认：" + head + "（" + plainReason(obj.reason) + "）");
          bus.emit("stop-unconfirmed", { kind: 3, motor_id: obj.motor_id, reason: String(obj.reason || ""),
                                         text: plainReason(obj.reason), source: "result" });
          /* 保留原 else 分支里的「控制器把这台当已失能」补救：原因里带失能时仍自动补一次停止保持，
             避免这次分叉悄悄丢掉既有恢复路径。 */
          if (/失能/.test(String(obj.reason || ""))) {
            REAL.armedKnown[Number(obj.motor_id)] = false;
            autoRearm(Number(obj.motor_id));
          }
        } else {
          log.warn("控制器拒绝：" + head + "（" + plainReason(obj.reason) + "）");
          if (/失能/.test(String(obj.reason || ""))) {
            REAL.armedKnown[Number(obj.motor_id)] = false;
            autoRearm(Number(obj.motor_id));
          }
          /* 2026-11-20 真机（#1 响应慢、偶发"点了没反应"）：同台还有一条待发的停止帧时，
             控制器会整帧拒掉这次运动（outranked_by_priority_0，界面文案"队列里有一条
             更急的指令"）。该窗口只有一拍（约 20 ms），但界面原来要等 MOVE_WATCH_MS
             （900 ms）才补发，体感就是"这一下没生效、得再点一次"。
             这里 120 ms 后自动重试同一条命令，最多 2 次：停止帧已发走，重试必中。 */
          var _rr = String(obj.reason || "");
          var _rmid = Number(obj.motor_id);
          if (/更急的指令/.test(_rr) && [1, 2, 5, 6].indexOf(_kindNo) >= 0) {
            var _lm = REAL.lastMotion[_rmid];
            if (_lm && Number(_lm.kind) === _kindNo) {
              var _n = (REAL.outrankRetry[_rmid] = (REAL.outrankRetry[_rmid] || 0) + 1);
              if (_n <= 2) {
                log.warn("#" + _rmid + " 本次撞上同台停止帧（本拍让路），120 ms 后自动重试第 " + _n + " 次");
                setTimeout(function () { sendRealCmd(_rmid, _lm.kind, _lm.deg, _lm.spd); }, 120);
              }
            }
          }
        }
      } else if (obj.type === "record") {
        mock.applyRealRecord(obj);
      } else if (obj.type === "gamepad") {
        if (obj.action === "home_fail" || obj.action === "cmd_fail") log.warn("手柄：" + (obj.text || ""));
        else log.info("手柄：" + (obj.text || ""));
        if (obj.action === "estop" && typeof obj.estop === "boolean") {
          mock.setEstop(obj.estop, { fromGamepad: true });
        } else if (obj.action === "disable_all") {
          /* 手柄已经直接发过 0x80；界面只同步「已失能」状态，禁止限幅监控事后补 0x81。 */
          mock.motors.forEach(function (m) { m.disabled = true; if (APP.limit) APP.limit.clear(m.id); });
          bus.emit("gamepad-disable", { source: "手柄" });
        }
        /* 确认门状态以 Jetson 为准：节点开/关都会广播事件，界面跟着同步。
           这样用户在任意一路确认（屏幕按钮 / 手柄 Back+Start / 界面），两边锁定态都不分叉。 */
        if (obj.action === "rest_gate" && !REAL.restGate) {
          REAL.restGate = true;
          persistRestGate(true);   // fail-closed：Jetson 认为门开着，刷新后界面也必须拦运动
          bus.emit("rest-gate", { lost: [], all: true, status: REAL.status, source: "jetson" });
        } else if (obj.action === "rest_gate_closed") {
          /* 门被关掉但没有走核对（例如控制文件被外部关掉、节点恢复后同步）：
             界面只需收门，不要冒充「核对通过」。 */
          if (REAL.restGate) {
            REAL.restGate = false;
            persistRestGate(false);
            bus.emit("rest-gate-cleared", { text: obj.text || "", passive: true });
          }
        } else if (obj.action === "rest_ok") {
          REAL.restGate = false;
          persistRestGate(false);  // 核对通过才删持久化标记；失败路径保持门开着
          bus.emit("rest-gate-cleared", { text: obj.text || "" });
        } else if (obj.action === "rest_check") {
          /* 节点回的过程信息：例如「已记下确认：电机 #x 不在线，等全部上电后自动核对」。
             门保持开着，界面继续拦运动，等 rest_ok 才解除。 */
          bus.emit("rest-gate-status", { text: obj.text || "" });
        } else if (obj.action === "rest_fail") {
          /* 核对没通过：整臂仍锁定，界面必须继续拦运动，不能当成已完成。 */
          REAL.restGate = true;
          persistRestGate(true);
          bus.emit("rest-gate-failed", { text: obj.text || "" });
        }
        if (obj.motor_id != null && (obj.action === "select" || obj.action === "jog" || obj.action === "jog_stop") && APP.ui) {
          var gid = Number(obj.motor_id);
          if (APP.ui.sel !== gid) {
            APP.ui.sel = gid; APP.ui.selKind = null; APP.ui.selNode = null; APP.ui.tab = "状态";
            if (APP.ui.renderSidebar) APP.ui.renderSidebar();
            if (APP.ui.renderContext) APP.ui.renderContext();
          }
        }
      } else if (obj.type === "gamepad_raw") {
        if (APP.input && APP.input.remotePadEvent) APP.input.remotePadEvent(obj);
      } else if (obj.type === "imu") {
        var im = null;
        for (var ii = 0; ii < mock.imus.length; ii++) {
          if (mock.imus[ii].id === obj.role || mock.imus[ii].role === obj.role) { im = mock.imus[ii]; break; }
        }
        if (im) {
          var eu = obj.euler || U.quatEuler(obj.quat);
          if (eu) { im.roll = Number(eu[0]); im.pitch = Number(eu[1]); im.yaw = Number(eu[2]); }
          if (obj.gyro) { im.gx = Number(obj.gyro[0]); im.gy = Number(obj.gyro[1]); im.gz = Number(obj.gyro[2]); }
          if (obj.acc) { im.ax = Number(obj.acc[0]); im.ay = Number(obj.acc[1]); im.az = Number(obj.acc[2]); }
          if (obj.temp != null) im.temp = Number(obj.temp);
          if (obj.status != null) im.mainStatus = Number(obj.status);
          if (typeof obj.acc_sat === "boolean") im.accSat = obj.acc_sat;
          if (typeof obj.gyr_sat === "boolean") im.gyrSat = obj.gyr_sat;
          if (typeof obj.static === "boolean") im.isStatic = obj.static;
          if (obj.uuid) {
            if (im.uuid && obj.uuid !== im.uuid && !im.uuidWarned) {
              im.uuidWarned = true;
              log.warn("IMU " + (im.role || im.id) + " 的实时 UUID(" + obj.uuid + ") 与配置(" + im.uuid + ") 不一致，仍按角色使用实时数据");
            }
            im.realUuid = String(obj.uuid);
          }
          if (obj.rate_hz) im.realRateHz = Number(obj.rate_hz);
          im.realSeen = true;
          im.lastRealMs = Date.now();
          /* 显示降频：按样本时间戳分桶（不看网络到达时刻，SSE 突发不会打乱节奏）；
             设备/记录仍全速，界面默认 20 Hz，不追与实机同步。 */
          var dispMs = Math.max(50, Number((store.cfg.rates && store.cfg.rates.imuDisplayMs) || 50));
          var bucket = obj.t
            ? Math.floor(Number(obj.t) / (dispMs * 1e6))
            : Math.floor(Date.now() / dispMs);
          if (im._lastBucket !== bucket) {
            im._lastBucket = bucket;
            if (APP.ui && APP.ui.pushRealImu) APP.ui.pushRealImu(obj);
          }
        }
      } else if (obj.type === "status") {
        REAL.status = obj;
        /* 掉电强制确认门：只要「本来在线、现在掉线」就必须先摆到上电位置再确认。
           单台/部分掉线（控制器还没锁）和整臂一次性掉电（power cut，online 一次归零）走同一条门；
           整臂掉电后约 2 s 控制器才进 mode=6，所以必须在 mode 变 6 之前抓住 online→0 那一刻。
           判据不能再读 status.alarm：控制器只保存「最近一次告警」文案，锁定解除后那段字还挂着
           （实测 mode=1 时 alarm 仍是「全失联 ≥2s → 整臂 LOCKED」），拿它判断会变成
           「每次连上都弹一次、真掉电反而没有状态变化而不弹」。

           2026-11-17：节点/网关重启（验收、部署、服务重启）会让状态流中断几秒，
           恢复后的第一帧 online_ids 还是空的，被误判成整臂掉电。状态间隔超过
           2.5 s 视为“链路重启”，第一帧只重建基线，不弹掉电门；刷新页面同理。

           2026-11-20：原判据把「任何 mode 变 6」都当成掉电开门，于是 #1 点动自锁/停止保持
           未确认（mode=6 + lock_reason=4）也弹“整臂掉电”，把用户引到摆上电参考位的错误路径。
           现在只认真实掉线：在线表里丢台（且当前不是只读栈），或控制器明确判全失联
           （lock_reason=1，换电池/断电/总线断开）。lock_reason=3/4 的锁定不是掉电，开门解决不了。 */
        var _nowMs = Date.now();
        var _gap = !REAL.statusSeenMs || (_nowMs - REAL.statusSeenMs > 2500);
        REAL.statusSeenMs = _nowMs;
        var _on = (obj.online_ids || []).map(Number);
        var _prevOn = REAL.onlineIds || [];
        var _lost = _prevOn.filter(function (id) { return _on.indexOf(id) < 0; });
        var _mode = Number(obj.mode) || 0;
        var _lockReason = Number(obj.lock_reason) || 0;
        var _readOnlyNow = _mode === 6 && _lockReason === 3;
        REAL.onlineIds = _on;
        REAL.statusMode = _mode;
        var _gateJustOpened = false;
        /* 2026-11-20 修：丢掉 `_mode !== 6` 守卫会把"锁定后 online 表被清空"当成又一次掉线。
           控制器一旦 LOCKED（全失联/安全闩锁），帧里的在线表就不再是"新掉线"的证据；
           此时该做的是解除锁定，不是再弹一次上电确认。真掉电由 lock_reason=1 触发。 */
        var _realLoss = _lost.length > 0 && _mode !== 6;
        /* 2026-11-20 修（第二轮，实测"摆好确认→两秒后又弹掉电"）：整臂锁定时每一帧 status
           都带 lock_reason=1，按"当前值"开门会让门刚被确认清掉、下一帧（1 s 内）又开。
           改成边沿触发：只在 lock_reason 变成 1 的那一帧开；刷新后的首帧（_gap）也不开，
           那时该做的是看姿态、点「解除锁定」，不是再弹一次确认。 */
        var _lockEdge = (_lockReason === 1 && _lockReason !== REAL.lockReasonSeen);
        REAL.lockReasonSeen = _lockReason;
        if (!_gap && !REAL.restGate && (_realLoss || _lockEdge)) {
          REAL.restGate = true;
          persistRestGate(true);   // fail-closed：刷新后仍要拦运动，直到确认通过
          _gateJustOpened = true;
          bus.emit("rest-gate", {
            lost: _lost.length ? _lost : _prevOn,
            all: _on.length === 0,
            status: obj
          });
        }
        /* 启动时从 localStorage 恢复的门：UI 只在收到 rest-gate 事件时才弹确认框，
           这里在第一次真机 status 到达后补发一次，否则门开着却没有确认入口（只能干看着运动被拦）。
           刚因真实掉线开门时不再补发，避免同一个确认框中途被第二个事件重置。 */
        if (_restGateRestored) {
          _restGateRestored = false;
          /* 2026-11-20 修（用户实测"每次 F5 都弹掉电"）：落盘的"门开着"只说明上次发生过
             需要确认的事，不说明现在还需要。刷新后第一帧 status 若显示控制器没锁定
             （mode≠6 且 lock_reason≠1），就是历史残留：清掉落盘标记、不弹窗；
             确实锁定/掉电时才补发确认入口。 */
          var _stillNeedsGate = (_mode === 6) || (_lockReason === 1);
          if (!_stillNeedsGate) {
            REAL.restGate = false;
            persistRestGate(false);
          } else if (REAL.restGate && !_gateJustOpened) {
            bus.emit("rest-gate", {
              lost: [], all: true, status: obj, source: "persisted", persisted: true
            });
          }
        }
        /* 停止保持未确认（mode=6 + lock_reason=4）：这是写路径下的安全闩锁，不是掉电。
           锁定横幅的 reason 文案归 ui.js（本任务不改它），这里用既有安全横幅补一句
           “先复位、反复出现说明停止没确认”，并广播 stop-unconfirmed 供后续模块复用。 */
        if (_mode === 6 && _lockReason === 4) {
          var _latchNow = Date.now();
          if (!REAL.latchNoticeAt || _latchNow - REAL.latchNoticeAt > 5000) {
            REAL.latchNoticeAt = _latchNow;
            log.error("整臂安全闩锁：停止保持未被确认（先复位整臂锁定；若反复出现说明控制器 1 s 角度确认没通过）");
            bus.emit("stop-unconfirmed", {
              kind: 3, mode: 6, lock_reason: 4, source: "status",
              text: "先复位整臂锁定；若反复出现说明停止保持未被确认"
            });
            if (!REAL.latchBannerShown && APP.ui && APP.ui.showSafetyBanner) {
              REAL.latchBannerShown = true;
              APP.ui.showSafetyBanner("⛔ 整臂锁定：停止保持未被确认。先点「复位整臂锁定」；"
                + "若反复出现，说明停止保持没被控制器确认（先支撑/急停，再查电机是否被顶住或静默）");
            }
          }
        } else {
          REAL.latchNoticeAt = 0;
          REAL.latchBannerShown = false;
        }
        /* 控制器档位（整臂锁定等）必须让 UI 立刻知道：这里只转发，显示归 ui.js。 */
        bus.emit("lock-state", obj);
      } else if (obj.type === "link") {
        REAL.link = !!obj.up;
        noteNetHint(obj.net);
        /* 2026-11-26 断网演练实测：桥在断开瞬间推 type=link/up=false，这里已把 REAL.link 置 false，
           但没有转发事件；而顶部徽标只挂在 SSE 自己的 onopen/onerror 上。
           浏览器↔桥（127.0.0.1:8899）不受断网影响，SSE 不会断开，
           于是桥↔Jetson 已经断了、徽标却一直显示「真机已连接」（靶场困惑的直接来源）。
           这里补一行转发，让链路状态变化立刻反映到界面。 */
        bus.emit("real-link", REAL.link);
      } else if (obj.type === "hello") {
        noteNetHint(obj.net);
        if (obj.jetson) {
          REAL.jetson = String(obj.jetson);
          REAL.jetsonHost = REAL.jetson.split(":")[0];
          setTimeout(function () { if (APP.real && APP.real.readGamepadCtl) APP.real.readGamepadCtl(); }, 120);
          setTimeout(function () { if (APP.real && APP.real.loadDownloadDir) APP.real.loadDownloadDir(); }, 160);
        }
        log.info("遥测源：" + (obj.source || "jetson") + " " + (obj.jetson || ""));
      }
      bus.emit("real-telemetry", obj);
    }
  };

  /* ---------- 按住点动：真机用相对增量，松开立即 stop-hold ---------- */
  var JOG = { timer: null, id: 0, dir: 0, speedDps: 10, rateHz: 10, stopToken: 0 };

  /* 桥断线时会把本机网况一起带下来（连着哪个 WiFi、候选地址通不通、一句人话提示）。
     只把提示刷一次，避免重连循环里同一句话刷屏；恢复连接后清掉，下次再断能重新提示。 */
  function noteNetHint(net) {
    if (!net) return;
    REAL.net = net;
    if (net.hint) {
      if (REAL.netHintShown !== net.hint) {
        REAL.netHintShown = net.hint;
        log.warn("网络：" + net.hint);
      }
    } else if (REAL.link) {
      REAL.netHintShown = "";
    }
  }

  function jogTick() {
    if (mock.estop) { jogStop(JOG.id); return; }
    if (!JOG.id || !JOG.dir) return;
    /* 只读栈兜底：点动帧一帧都发不出去，直接收掉定时器（jogStart 已先拦）。 */
    if (isReadOnlyStack()) { jogStop(JOG.id); return; }
    var m = mock.find(JOG.id);
    if (!m) { jogStop(JOG.id); return; }
    if (m.disabled) { jogStop(JOG.id); return; }
    if (APP.limit) {
      var why = APP.limit.jogStopReason(m, JOG.dir);
      if (why) {
        log.error("点动停止：" + m.name + " " + why + "（已发停止保持）");
        jogStop(JOG.id);
        return;
      }
    }
    // 旧界面用 0xA2 速度模式，电机在两次刷新之间持续转；这里同样发 kind=6，
    // 不是位置增量，否则会走一步停一步（2026-11-11 真机反馈）。
    m.lastMotionMs = Date.now();
    if (APP.real && APP.real.active) sendRealCmd(JOG.id, 6, 0, JOG.dir * JOG.speedDps);
    else mock.moveBy(JOG.id, JOG.dir * 0.5);
  }

  function jogStart(id, dir, speedDps) {
    var m = mock.find(id); if (!m) return false;
    if (mock.estop) { log.error("已锁定：已拒绝点动（先解除锁定）"); return false; }
    if (readOnlyBlocked("点动")) return false;
    preArm(m);
    clearMoveWatch(id);                       // 点动接管：位置校验让位，避免和点动抢
    if (!m.online) { log.error(m.name + " 离线，点动未发送"); return false; }
    var sp = Number(speedDps);
    if (!isFinite(sp) || sp <= 0) sp = 10;
    if (m.limMaxSpd != null && sp > m.limMaxSpd) { log.warn("点动速度 " + sp + "°/s 被限到 " + m.limMaxSpd + "°/s"); sp = m.limMaxSpd; }
    if (APP.limit && !APP.limit.blockJog(m, dir > 0 ? 1 : -1, sp)) return false;
    /* 速度上限来自输入映射的 maxDps（默认 50）：基础 10°/s × 倍率 5 = 50。
       控制器那边同样放到 50，界面显示多少就发多少，不再被静默截断。 */
    var maxCfg = Number(mock.cfg && mock.cfg.inputs && mock.cfg.inputs.jog && mock.cfg.inputs.jog.maxDps);
    if (!isFinite(maxCfg) || maxCfg <= 0) maxCfg = 50;
    JOG.speedDps = Math.max(0.5, Math.min(maxCfg, sp));
    var rateCfg = Number((mock.cfg && mock.cfg.inputs && mock.cfg.inputs.jog && mock.cfg.inputs.jog.rateHz) || 10);
    JOG.rateHz = Math.max(5, Math.min(20, isFinite(rateCfg) ? rateCfg : 10));
    if (JOG.timer) jogStop(JOG.id);
    JOG.stopToken++;                  // 取消上一轮尚未发完的停止重发
    JOG.id = Number(id); JOG.dir = dir > 0 ? 1 : -1;
    jogTick();
    JOG.timer = setInterval(jogTick, Math.round(1000 / JOG.rateHz));
    log.info("按住点动：" + m.name + " " + (JOG.dir > 0 ? "正向" : "反向") + "，速度 " + JOG.speedDps.toFixed(1) + "°/s，松开即停");
    return true;
  }

  function jogStop(id) {
    if (JOG.timer) { clearInterval(JOG.timer); JOG.timer = null; }
    if (!JOG.id) return;
    var m = mock.find(JOG.id);
    if (id != null && Number(id) !== JOG.id) return;
    var sid = JOG.id;
    delete REAL.lastMotion[Number(sid)];   // 松手即停：不给自动救回留可重发的点动帧
    var token = ++JOG.stopToken;
    if (APP.real && APP.real.active) {
      if (isReadOnlyStack()) {
        /* 只读栈：点动帧本来就没出去，这里也不能声称“已发 stop-hold（含重发）”。 */
        log.warn("点动停止：" + (m ? m.name : ("#" + sid)) + " 只读栈不发停止保持（点动帧本来就没有下发）");
      } else {
        sendRealCmd(sid, 3, 0, 0);
        // 速度模式松手停不能只发一次：旧界面同样在 1s 内重发 5 次 0x81，
        // 防偶发丢一帧后电机一直转（2026-11-11 真机反馈“偶尔一直运动”）。
        for (var i = 1; i <= 5; i++) setTimeout(function () {
          if (JOG.stopToken === token) sendRealCmd(sid, 3, 0, 0);
        }, i * 200);
        log.warn("点动停止：" + (m ? m.name : ("#" + sid)) + " 已发 stop-hold（含重发）");
      }
    } else {
      mock.stop(sid);
      log.warn("点动停止：" + (m ? m.name : ("#" + sid)) + " 已发 stop-hold（含重发）");
    }
    JOG.id = 0; JOG.dir = 0;
  }

  APP.jogStart = jogStart;
  APP.jogStop = jogStop;
  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("blur", function () { jogStop(); });
  }


  /* ---------- 限位/报警安全链（移植旧版 index.html 的 limitBlock/monitorLimit） ----------
     规则：发送前拦截（方向性放行）+ 运行中监控（角度/速度/电流越限先发 0x81 再报警）
     + 2° 回差解锁 + 报警期间拦截运动指令 + 横幅/弹窗（UI 在 ui.js 里接线）。
     旧版还有 speed/current 限幅字段，注册表里没有时留空 = 不检查。 */
  var LIMIT = APP.limit = {
    alarms: {},
    bypass: false,

    _d: function (m, k) {
      return (m && typeof m[k] === "number" && isFinite(m[k])) ? m[k] : null;
    },
    activeCount: function () {
      var n = 0, self = this;
      Object.keys(this.alarms).forEach(function (id) {
        var st = self.alarms[id];
        if (st && (st.ang || st.spd || st.iq)) n++;
      });
      return n;
    },
    _active: function (m) {
      var st = m && this.alarms[m.id];
      return !!(st && (st.ang || st.spd || st.iq));
    },
    _stop: function (m) {
      m.targetOut = m.angle();
      if (REAL.active && !isReadOnlyStack()) sendRealCmd(m.id, 3, 0, 0);
      else if (!REAL.active) { m.velDps = 0; m.raw = m.out2rot(m.angle()); }
      if (REAL.active && isReadOnlyStack()) log.warn("限幅自动停止：" + m.name + " 只读栈没有可停的运动，未发停止保持");
      else log.tx("TX 限幅自动停止 " + m.name);
    },
    _blockMsg: function (m, msg) {
      log.error(msg);
      bus.emit("limit-block", { motor_id: m.id, name: m.name, msg: msg });
      return false;
    },

    /* 发送前拦截；返回 false 表示不要下发 */
    block: function (m, vals) {
      if (!m || this.bypass) return true;
      vals = vals || {};
      var st = this.alarms[m.id];
      var lo = this._d(m, "limMinDeg"), hi = this._d(m, "limMaxDeg");
      var limSpd = this._d(m, "limMaxSpd"), limIq = this._d(m, "limMaxIq");
      if (st && (st.ang || st.spd || st.iq)) {
        var why = "";
        var cur = m.angle();
        if (st.ang) {
          if (vals.deg != null) {
            var tgt = Number(vals.deg);
            if (hi != null && tgt > cur && tgt > hi) why = "目标越过上限 " + hi + "°";
            else if (lo != null && tgt < cur && tgt < lo) why = "目标越过下限 " + lo + "°";
          } else if (vals.spd != null) {
            var dir = Number(vals.spd) > 0 ? 1 : -1;
            if (dir > 0 && hi != null && cur >= hi) why = "已到上限 " + hi + "°";
            else if (dir < 0 && lo != null && cur <= lo) why = "已到下限 " + lo + "°";
          } else {
            why = "角度锁定";
          }
        }
        if (!why && st.spd && vals.spd != null) {
          var cv = m.velocity();
          if (limSpd != null && Math.abs(cv) > limSpd && Number(vals.spd) * cv > 0) why = "速度同向越限";
        } else if (!why && st.spd) {
          why = "速度锁定";
        }
        if (!why && st.iq) why = "电流锁定（无方向，保持拦截）";
        if (why) {
          return this._blockMsg(m, "⛔ 限幅越限锁定中（" + m.name + "）：" + why +
            "，已拦截该运动指令。请反向操作回到限幅内（角度回落后自动解锁），或调整限幅设置。");
        }
        return true;
      }
      var msgs = [];
      if (vals.deg != null) {
        var td = Number(vals.deg);
        if (lo != null && td < lo) msgs.push("目标角度 " + td + "° 低于下限 " + lo + "°");
        if (hi != null && td > hi) msgs.push("目标角度 " + td + "° 超过上限 " + hi + "°");
      }
      if (vals.spd != null && limSpd != null && Math.abs(Number(vals.spd)) > limSpd) {
        msgs.push("速度 " + Math.abs(Number(vals.spd)) + "°/s 超过最大速度 " + limSpd + "°/s");
      }
      if (vals.iq != null && limIq != null && Math.abs(Number(vals.iq)) > limIq) {
        msgs.push("电流 " + Math.abs(Number(vals.iq)) + "A 超过最大电流 " + limIq + "A");
      }
      if (msgs.length) {
        return this._blockMsg(m, "⛔ 限幅拦截（未发送）：" + msgs.join("；") +
          "。若需调整，请修改该电机的最大/最小角和速度/电流设置。");
      }
      return true;
    },

    /* 点动开始/持续时的方向性拦截；允许反向回限幅内 */
    blockJog: function (m, dir, speed) {
      if (!m || this.bypass) return true;
      dir = dir > 0 ? 1 : -1;
      var st = this.alarms[m.id];
      var lo = this._d(m, "limMinDeg"), hi = this._d(m, "limMaxDeg");
      var limSpd = this._d(m, "limMaxSpd");
      var cur = m.angle();
      if (st && (st.ang || st.spd || st.iq)) {
        if (st.iq) return this._blockMsg(m, "⛔ 限幅越限锁定中（" + m.name + "）：电流锁定，已拦截点动。");
        if (st.ang) {
          if ((dir > 0 && hi != null && cur >= hi) || (dir < 0 && lo != null && cur <= lo)) {
            return this._blockMsg(m, "⛔ 限幅越限锁定中（" + m.name + "）：已到" +
              (dir > 0 ? "上限 " + hi + "°" : "下限 " + lo + "°") + "，只能反向点动回限幅内。");
          }
        }
        if (st.spd) {
          var cv = m.velocity();
          if (limSpd != null && Math.abs(cv) > limSpd && dir * cv > 0) {
            return this._blockMsg(m, "⛔ 限幅越限锁定中（" + m.name + "）：速度同向越限，已拦截点动。");
          }
        }
        return true;
      }
      if (dir > 0 && hi != null && cur >= hi) return this._blockMsg(m, "⛔ 已到上限 " + hi + "°（" + m.name + "），不能继续正向点动；请反向。");
      if (dir < 0 && lo != null && cur <= lo) return this._blockMsg(m, "⛔ 已到下限 " + lo + "°（" + m.name + "），不能继续反向点动；请反向。");
      if (limSpd != null && speed != null && Math.abs(Number(speed)) > limSpd) {
        return this._blockMsg(m, "⛔ 点动速度 " + Math.abs(Number(speed)) + "°/s 超过最大速度 " + limSpd + "°/s");
      }
      return true;
    },

    jogStopReason: function (m, dir) {
      if (!m || this.bypass) return "";
      dir = dir > 0 ? 1 : -1;
      var st = this.alarms[m.id];
      var lo = this._d(m, "limMinDeg"), hi = this._d(m, "limMaxDeg");
      var limSpd = this._d(m, "limMaxSpd");
      var cur = m.angle();
      if (st && (st.ang || st.spd || st.iq)) {
        if (st.iq) return "电流锁定";
        if (st.ang && ((dir > 0 && hi != null && cur >= hi) || (dir < 0 && lo != null && cur <= lo))) {
          return "已到" + (dir > 0 ? "上限 " + hi + "°" : "下限 " + lo + "°");
        }
        if (st.spd) {
          var cv = m.velocity();
          if (limSpd != null && Math.abs(cv) > limSpd && dir * cv > 0) return "速度同向越限";
        }
        return "";
      }
      if (dir > 0 && hi != null && cur >= hi) return "已到上限 " + hi + "°";
      if (dir < 0 && lo != null && cur <= lo) return "已到下限 " + lo + "°";
      return "";
    },

    /* 反馈速度报警线（命令上限 + 余量），命令侧仍用 limMaxSpd 硬拦。
       余量 60%/最低 10：真机实测命令 50°/s 时反馈峰值 62~66°/s（驱动器加减速超调
       约 1.3 倍），贴上限比较会让每次按上限运动都自己触发停止。 */
    spdTrip: function (lim) {
      return Math.abs(lim) + Math.max(10, Math.abs(lim) * 0.6);
    },

    /* 运行中监控：越限先停再报警；回差 2° 解锁 */
    monitor: function (m) {
      if (!m || !m.online || this.bypass || m.disabled) return;
      if (REAL.active && m.realDeg == null) return;
      var lo = this._d(m, "limMinDeg"), hi = this._d(m, "limMaxDeg");
      var limSpd = this._d(m, "limMaxSpd"), limIq = this._d(m, "limMaxIq");
      if (lo === null && hi === null && limSpd === null && limIq === null) return;
      var st = this.alarms[m.id] || (this.alarms[m.id] = { ang: false, spd: false, iq: false });
      var first = null, cleared = false;
      var ang = m.angle(), spd = m.velocity(), iq = m.currentA();
      if (lo !== null || hi !== null) {
        var over = (hi !== null && ang > hi) || (lo !== null && ang < lo);
        var back = (lo === null || ang > lo + 2) && (hi === null || ang < hi - 2);
        if (over && !st.ang) { st.ang = true; first = "角度"; }
        else if (!over && back && st.ang) { st.ang = false; cleared = true; }
      }
      if (limSpd !== null && typeof spd === "number" && isFinite(spd)) {
        /* 反馈报警线 = 上限 + max(5, 20%)：limMaxSpd 同时是命令上限和报警线，
           按上限运动时采样噪声/加减速尖峰必然偶尔越线，旧实现一比就自动停，
           表现为「回默认位置偶发失效」「推到上限附近自己停」（2026-11-12 真机）。
           命令侧仍是硬上限，见 block/blockJog。 */
        var overS = Math.abs(spd) > this.spdTrip(limSpd);
        if (overS && !st.spd) { st.spd = true; if (!first) first = "速度"; }
        else if (!overS && st.spd) { st.spd = false; cleared = true; }
      }
      if (limIq !== null && typeof iq === "number" && isFinite(iq)) {
        var overI = Math.abs(iq) > limIq;
        if (overI && !st.iq) { st.iq = true; if (!first) first = "电流"; }
        else if (!overI && st.iq) { st.iq = false; cleared = true; }
      }
      if (first) {
        /* 上电位置确认门开着时，整臂仍处于上电姿态，运行软限位本来就不适用；
           此时只做遥测记录，不弹限幅、不锁电机。 */
        if (REAL.restGate) {
          m.alarm = "";
          log.info("上电位置未确认：限幅判定暂缓（" + m.name + "）");
        } else {
        var detail = "反馈" + first + "超过限幅（角度 " + U.fmt(ang, 1) + "° / 速度 " + U.fmt(spd, 1) +
          "°/s / 电流 " + U.fmt(iq, 2) + "A）";
        m.alarm = "限幅越限：" + detail;
        /* 只有界面刚发过运动命令才补 0x81；静态遥测越限（例如上电旧姿态）
           只告警，不能把已失能的电机重新施力。 */
        var recentMotion = m.lastMotionMs && (Date.now() - m.lastMotionMs) < 1500;
        if (recentMotion) {
          this._stop(m);
          log.error("⛔ 限幅越限报警（" + m.name + "）：" + detail + "，已自动停止");
          bus.emit("limit-alarm", { motor_id: m.id, name: m.name, detail: detail,
            text: "⛔ 限幅越限报警（" + m.name + "）：" + detail + "，已自动停止" });
        } else {
          log.error("⛔ 限幅越限报警（" + m.name + "）：" + detail + "（静态遥测越限，未发停止保持；请反向回限幅内）");
          bus.emit("limit-alarm", { motor_id: m.id, name: m.name, detail: detail,
            text: "⛔ 限幅越限报警（" + m.name + "）：" + detail + "，静态越限，未发停止保持" });
        }
        }
      } else if (cleared) {
        if (!st.ang && !st.spd && !st.iq) m.alarm = "";
        else m.alarm = "限幅越限：部分轴仍锁定";
        bus.emit("limit-clear", { motor_id: m.id, active: this.activeCount() });
      }
    },

    clear: function (id) {
      var had = this.alarms[id];
      delete this.alarms[id];
      var m = mock.find(id);
      if (m) m.alarm = "";
      if (had) bus.emit("limit-clear", { motor_id: id, active: this.activeCount() });
    },

    /* 报警恢复：按 ID 从高到低回默认位置；未设默认的台停止保持。
       恢复动作绕过 limitBlock（报警电机处于锁定态，拦截会阻止恢复）。 */
    recoverDefault: function () {
      if (mock.estop) { log.error("已锁定：已拦截限幅恢复回默认位置"); return; }
      if (readOnlyBlocked("回默认位置")) return;
      var self = this;
      var withDef = [], noDef = [];
      mock.motors.forEach(function (m) {
        var v = m.defaultPosDeg;
        var snap = (store.cfg.poses || {}).def;
        if (snap && snap.angles && snap.angles[m.id] != null) v = snap.angles[m.id];
        if (v == null) noDef.push(m); else withDef.push(m);
      });
      withDef.sort(function (a, b) { return b.id - a.id; });
      this.bypass = true;
      mock.goDefaultAllSeq(1000, true);
      noDef.forEach(function (m) { mock.stop(m.id); });
      var wait = 500 * Math.max(1, withDef.length) + 1500;
      setTimeout(function () { self.bypass = false; }, wait);
      log.warn("限幅恢复：按末端→基座顺序回默认位置 " + withDef.length + " 台；未设默认位置 " +
        noDef.length + " 台停止保持（恢复动作不受限幅拦截）");
    }
  };

  APP.ready = function () {
    var cfg = store.load();
    mock.attach(cfg);
    mock.start(cfg);
    return cfg;
  };
})(window.APP);