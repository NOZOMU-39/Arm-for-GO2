/* scene.js — 场景树（严格按构型画布的结构）
 *
 *   base（特殊 joint，世界根）
 *   ├ link  基座云台连接        ← sensor 基座 IMU 挂在它下面
 *   └ joint 云台Yaw
 *       ├ link 云台肩关节连接
 *       └ joint 肩关节Pitch
 *           ├ link 大臂
 *           └ joint 肘关节Pitch
 *               ├ link 小臂
 *               └ joint 腕关节Pitch
 *                   └ link 手枪与固定座   ← sensor 枪口 IMU 挂在它下面
 *
 * 规则（与画布逐条对应）：
 *   - base 是特殊 joint，只有它是根
 *   - joint 的子节点只能是 joint / link
 *   - link 的子节点只能是 sensor
 *   - sensor 必须是 link 的子节点，不允许直接挂在 joint / base 下
 *   - link.len 同时是下一级 joint 的安装距离（连杆沿自身 +X 伸出）
 */
(function (APP) {
  "use strict";
  var S = APP.scene = {};
  var TYPES = { joint: "J", link: "L", sensor: "S" };
  S.TYPES = TYPES;
  S.VERSION = 3;

  function robot() { return APP.store.cfg.robot; }
  S.robot = robot;
  S.nodes = function () { return robot().scene.nodes; };
  S.byId = function (id) {
    var n = S.nodes();
    for (var i = 0; i < n.length; i++) if (n[i].id === id) return n[i];
    return null;
  };
  S.byIdIn = function (list, id) {
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  };
  S.children = function (id) {
    return S.nodes().filter(function (n) { return (n.parent || null) === (id || null); });
  };
  S.root = function () { return S.byId("base"); };
  S.parentOf = function (node) { return node && node.parent ? S.byId(node.parent) : null; };
  S.linkOfJoint = function (id) {
    return S.children(id).filter(function (n) { return n.type === "link"; })[0] || null;
  };
  S.sensorHost = function (sensorId) {
    var n = S.byId(sensorId);
    return n && n.parent ? S.byId(n.parent) : null;
  };

  var LINK_NAMES = { base: "基座云台连接", j1: "云台肩关节连接", j2: "大臂", j3: "小臂", j4: "手枪与固定座" };

  function baseGeom() { return { shape: "cylinder", len: 0.08, r: 0.10, offset: [0, 0, 0], barrel: 0 }; }

  /* 旧配置（joints[] + links{}）→ 画布结构 */
  S.migrate = function (force) {
    var r = robot();
    if (!force && r.scene && r.scene.nodes && r.scene.version >= S.VERSION) return r.scene;
    var joints = r.joints || [];
    var links = r.links || {};
    var nodes = [];
    nodes.push({ id: "base", type: "joint", special: true, name: "基座", parent: null,
      axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, 0, 0], zero: 0, dir: 1, motorId: null });
    nodes.push({ id: "l_base", type: "link", name: LINK_NAMES.base, parent: "base", geometry: baseGeom() });

    var order = [], left = joints.slice(), guard = 0;
    while (left.length && guard++ < 200) {
      var pick = left.filter(function (j) {
        return !j.parent || j.parent === "base" || order.some(function (p) { return p.id === j.parent; });
      });
      if (!pick.length) pick = left.slice(0, 1);
      pick.forEach(function (j) { left = left.filter(function (x) { return x !== j; }); order.push(j); });
    }
    order.forEach(function (j) {
      nodes.push(Object.assign({}, j, {
        id: j.id, type: "joint",
        parent: (!j.parent || j.parent === "base") ? "base" : j.parent
      }));
      var L = links[j.id] || {};
      nodes.push({ id: "l_" + j.id, type: "link", name: LINK_NAMES[j.id] || ((j.name || j.id) + " 连杆"), parent: j.id,
        geometry: { shape: L.shape || "cylinder", len: Number(L.len) || 0.2, r: Number(L.r) || 0.05,
          offset: L.offset || [0, 0, 0], barrel: Number(L.barrel) || 0 } });
    });

    (APP.store.cfg.imus || []).forEach(function (im) {
      var host = im.role === "base" ? "l_base" : ("l_" + (im.mountedOn || "j4"));
      if (!S.byIdIn(nodes, host)) host = "l_base";
      nodes.push({ id: "s_" + im.id, type: "sensor", name: im.name || im.id, parent: host,
        sensor: { kind: "imu", role: im.role || "", uuid: im.uuid || "", model: im.model || "" },
        offset: [0, 0, 0] });
    });

    r.scene = { version: S.VERSION, nodes: nodes };
    return r.scene;
  };

  S.init = function () {
    try { S.migrate(false); } catch (e) { APP.log.error("场景树迁移失败：" + e.message); }
  };

  function uniqueId(prefix) {
    var i = 1;
    while (S.byId(prefix + i)) i++;
    return prefix + i;
  }

  /* 合法父节点：joint → base/joint；link → base/joint；sensor → 只能 link */
  S.canAdd = function (type, parentId) {
    var p = S.byId(parentId);
    if (!p) return false;
    if (type === "sensor") return p.type === "link";
    if (type === "joint") return p.type === "joint" || p.type === "link";
    if (type === "link") return p.type === "joint" || p.type === "link";
    return false;
  };

  S.add = function (type, parentId, init) {
    if (!S.canAdd(type, parentId)) return null;
    var node = Object.assign({
      id: uniqueId(type === "joint" ? "j" : (type === "link" ? "l_" : "s_")),
      type: type, parent: parentId,
      name: type === "joint" ? "关节" : (type === "link" ? "连杆" : "传感器")
    }, init || {});
    if (type === "joint") {
      node.axis = node.axis || [0, 0, 1];
      node.origin = node.origin || [0, 0, 0];
      node.frame = node.frame || [0, 0, 0];
      node.zero = node.zero || 0; node.dir = node.dir || 1;
      node.motorId = node.motorId != null ? node.motorId : null;
      S.nodes().push(node);
      S.nodes().push({ id: uniqueId("l_"), type: "link", name: (node.name || node.id) + " 连杆", parent: node.id,
        geometry: { shape: "cylinder", len: 0.15, r: 0.04, offset: [0, 0, 0], barrel: 0 } });
    } else if (type === "link") {
      node.geometry = node.geometry || { shape: "cylinder", len: 0.15, r: 0.04, offset: [0, 0, 0], barrel: 0 };
      S.nodes().push(node);
    } else {
      node.sensor = node.sensor || { kind: "imu", role: "", uuid: "" };
      node.offset = node.offset || [0, 0, 0];
      S.nodes().push(node);
    }
    return node;
  };

  S.remove = function (id) {
    if (id === "base") return false;
    var kill = {};
    (function walk(x) { kill[x] = true; S.children(x).forEach(function (c) { walk(c.id); }); })(id);
    var before = S.nodes().length;
    robot().scene.nodes = S.nodes().filter(function (n) { return !kill[n.id]; });
    return S.nodes().length !== before;
  };

  /* 改父节点：joint 只能挂 joint/link；link 只能挂 joint/link；sensor 只能挂 link */
  S.reparent = function (id, parentId) {
    if (id === "base") return false;
    var n = S.byId(id), target = S.byId(parentId);
    if (!n || !target) return false;
    if (!S.canAdd(n.type, parentId)) return false;
    var cur = target, guard = 0;
    while (cur && guard++ < 300) {
      if (cur.id === id) return false;
      cur = S.parentOf(cur);
    }
    n.parent = parentId;
    return true;
  };

  S.walk = function (fn) {
    var seen = {}, deep = 0;
    (function rec(id) {
      S.children(id).forEach(function (n) {
        if (seen[n.id] || deep > 400) return;
        seen[n.id] = true; deep++;
        fn(n);
        rec(n.id);
      });
    })(null);
  };

  S.geomOf = function (jointId) {
    var L = S.linkOfJoint(jointId);
    return (L && L.geometry) || { shape: "cylinder", len: 0.2, r: 0.04, offset: [0, 0, 0], barrel: 0 };
  };
})(window.APP);
