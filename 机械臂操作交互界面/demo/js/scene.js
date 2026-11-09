/* scene.js — 场景树（Webots 式）
 * 节点三类：joint（含特殊的 base）、link（几何/可导入模型）、sensor（link 的子类）
 * 规则：
 *   - 整棵树只有一个根：base（type=joint, special=true, parent=null）
 *   - joint 的子节点可以是 joint / link / sensor
 *   - link 的子节点可以是 sensor（也可挂下一级 joint）
 *   - sensor 没有子节点
 *   - joint 自身不画几何；它的几何来自它下面那根 link，link.len 同时决定下一个 joint 的安装位置
 * 所有坐标沿用 view3d 的约定：连杆沿 link 局部 +X，link.frame 是关节系到连杆系的固定旋转。
 */
(function (APP) {
  "use strict";
  var S = APP.scene = {};

  var TYPES = { joint: "J", link: "L", sensor: "S" };
  S.TYPES = TYPES;

  function robot() { return APP.store.cfg.robot; }
  S.robot = robot;

  S.nodes = function () { return robot().scene.nodes; };
  S.byId = function (id) {
    var n = S.nodes();
    for (var i = 0; i < n.length; i++) if (n[i].id === id) return n[i];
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
  S.jointChildren = function (id) {
    return S.children(id).filter(function (n) { return n.type === "joint"; });
  };

  /* ---------------- 迁移：旧的 joints[] + links{} → scene ---------------- */
  S.migrate = function () {
    var r = robot();
    if (r.scene && r.scene.nodes && r.scene.nodes.length) return r.scene;
    var joints = r.joints || [];
    var links = r.links || {};
    var nodes = [];
    nodes.push({ id: "base", type: "joint", special: true, name: "基座", parent: null,
      axis: [0, 0, 1], origin: [0, 0, 0], frame: [0, -90, 0], zero: 0, dir: 1, motorId: null });

    var order = [];
    var left = joints.slice();
    var guard = 0;
    while (left.length && guard++ < 100) {
      var pick = left.filter(function (j) {
        return !j.parent || j.parent === "base" || order.some(function (p) { return p.id === j.parent; });
      });
      if (!pick.length) pick = left.slice(0, 1);
      pick.forEach(function (j) {
        left = left.filter(function (x) { return x !== j; });
        order.push(j);
      });
    }
    order.forEach(function (j) {
      var L = links[j.id] || {};
      nodes.push(Object.assign({}, j, { id: j.id, type: "joint", parent: (!j.parent || j.parent === "base") ? "base" : j.parent }));
      nodes.push({ id: "l_" + j.id, type: "link", name: (j.name || j.id) + " 连杆", parent: j.id,
        geometry: { shape: L.shape || "cylinder", len: Number(L.len) || 0.2, r: Number(L.r) || 0.05,
          offset: L.offset || [0, 0, 0], barrel: Number(L.barrel) || 0 } });
    });

    var imus = (APP.store.cfg.imus || []);
    imus.forEach(function (im, i) {
      var host = im.role === "base" ? "base" : ((im.mountedOn && S.byIdIn(nodes, im.mountedOn)) ? im.mountedOn : "base");
      nodes.push({ id: "s_" + im.id, type: "sensor", name: im.name || im.id, parent: host,
        sensor: { kind: "imu", role: im.role || "", uuid: im.uuid || "", model: im.model || "" },
        offset: im.role === "base" ? [0, 0, 0.03] : [0, 0, 0] });
    });

    r.scene = { version: 2, nodes: nodes };
    return r.scene;
  };

  S.byIdIn = function (list, id) {
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  };

  /* ---------------- 增删改 ---------------- */
  function uniqueId(prefix, list) {
    var i = 1;
    while (S.byId(prefix + i)) i++;
    return prefix + i;
  }

  S.add = function (type, parentId, init) {
    var p = S.byId(parentId);
    if (!p) return null;
    if (p.type === "sensor") return null;
    var node = Object.assign({ id: uniqueId(type === "joint" ? "j" : (type === "link" ? "l_" : "s_"), S.nodes()),
      type: type, name: type === "joint" ? "关节" : (type === "link" ? "连杆" : "传感器"), parent: parentId }, init || {});
    if (type === "joint") {
      node.axis = node.axis || [0, 0, 1];
      node.origin = node.origin || [0, 0, 0];
      node.frame = node.frame || [0, 0, 0];
      node.zero = node.zero || 0; node.dir = node.dir || 1; node.motorId = node.motorId != null ? node.motorId : null;
      S.nodes().push(node);
      S.nodes().push({ id: uniqueId("l_", S.nodes()), type: "link", name: node.name + " 连杆", parent: node.id,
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
    (function walk(x) {
      kill[x] = true;
      S.children(x).forEach(function (c) { walk(c.id); });
    })(id);
    var r = robot();
    var before = r.scene.nodes.length;
    r.scene.nodes = r.scene.nodes.filter(function (n) { return !kill[n.id]; });
    return r.scene.nodes.length !== before;
  };

  S.rename = function (id, name) {
    var n = S.byId(id); if (!n) return;
    n.name = name;
    S.nodes().forEach(function (x) { if (x.parent === id && x.type === "link" && / 连杆$/.test(x.name || "")) x.name = name + " 连杆"; });
  };

  /* 重新挂父节点：不允许把节点挂到自己的子孙下 */
  S.reparent = function (id, parentId) {
    if (id === "base") return false;
    var target = S.byId(parentId);
    if (!target || target.type === "sensor") return false;
    var cur = target;
    var guard = 0;
    while (cur && guard++ < 200) {
      if (cur.id === id) return false;
      cur = S.parentOf(cur);
    }
    var n = S.byId(id); if (!n) return false;
    n.parent = parentId;
    return true;
  };

  /* 树序（深度优先），供界面与三维共用 */
  S.walk = function (fn) {
    var seen = {};
    (function rec(id, depth) {
      S.children(id).forEach(function (n) {
        if (seen[n.id]) return;
        seen[n.id] = true;
        fn(n, depth);
        rec(n.id, depth + 1);
      });
    })(null, 0);
  };

  /* 供 view3d：某关节下那根 link 的长度 / 几何 */
  S.geomOf = function (jointId) {
    var L = S.linkOfJoint(jointId);
    return (L && L.geometry) || { shape: "cylinder", len: 0.2, r: 0.04, offset: [0, 0, 0], barrel: 0 };
  };

  /* 初始化（store.load 之后调用一次） */
  S.init = function () {
    try { S.migrate(); } catch (e) { APP.log.error("场景树迁移失败：" + e.message); }
  };
})(window.APP);
