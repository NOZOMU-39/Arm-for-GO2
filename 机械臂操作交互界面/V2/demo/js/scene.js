/* scene.js — 场景树（Webots 式）
 *
 *   base（特殊 joint，世界根）
 *   ├ link  基座云台连接
 *   │   └ sensor 基座 IMU
 *   └ joint 云台Yaw
 *       ├ link 云台肩关节连接
 *       └ joint 肩关节Pitch
 *           ├ link 大臂
 *           └ joint 肘关节Pitch  …
 *
 * 结构规则：
 *   - base 是唯一根，type=joint、special=true
 *   - joint 的子节点：joint / link
 *   - link 的子节点：sensor
 *   - sensor 只能挂在 link 下
 *
 * 运动学与几何分开：
 *   - joint.mount = 相对父节点的安装位置 [x,y,z]（在父节点 frame 里）
 *   - joint.axis / origin / frame / zero / dir = 运动参数
 *   - link.geometry = 纯显示几何，可选 none（不画模型，只验证关节关系）
 *       none                 无参数
 *       cylinder             半径 r、高度 h
 *       capsule              半径 r、柱段高 h
 *       box                  长 sx、宽 sy、高 sz
 *       sphere               半径 r
 *       mesh                 模型文件（STL/OBJ）
 *     所有几何都带 偏移 offset [x,y,z]
 */
(function (APP) {
  "use strict";
  var S = APP.scene = {};
  var TYPES = { joint: "J", link: "L", sensor: "S" };
  S.TYPES = TYPES;
  S.VERSION = 6;
  S.SHAPES = ["none", "cylinder", "capsule", "box", "sphere", "mesh"];

  function robot() { return APP.store.cfg.robot; }
  S.robot = robot;
  S.nodes = function () { return robot().scene.nodes; };
  S.byId = function (id) {
    var n = S.nodes();
    for (var i = 0; i < n.length; i++) if (n[i].id === id) return n[i];
    return null;
  };
  S.byIdIn = function (list, id) { for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i]; return null; };
  S.children = function (id) { return S.nodes().filter(function (n) { return (n.parent || null) === (id || null); }); };
  S.root = function () { return S.byId("base"); };
  S.parentOf = function (n) { return n && n.parent ? S.byId(n.parent) : null; };
  S.linkOfJoint = function (id) { return S.children(id).filter(function (n) { return n.type === "link"; })[0] || null; };

  var LINK_NAMES = { base: "基座云台连接", j1: "云台肩关节连接", j2: "大臂", j3: "小臂", j4: "手枪与固定座" };

  function geomLen(g) {
    if (!g) return 0;
    if (g.shape === "cylinder" || g.shape === "capsule") return Number(g.h) || 0;
    if (g.shape === "box") return Number(g.sx) || 0;
    if (g.shape === "sphere") return 2 * (Number(g.r) || 0);
    return 0;
  }
  S.geomLen = geomLen;

  /* 旧配置 → 画布结构 */
  function quatFromEuler(e) {
    var T = window.THREE;
    var DEG = Math.PI / 180;
    return new T.Quaternion().setFromEuler(new T.Euler(
      (Number(e[0]) || 0) * DEG, (Number(e[1]) || 0) * DEG, (Number(e[2]) || 0) * DEG, "XYZ"));
  }

  /* 关节与连杆是兄弟：关节的位姿只由父关节决定，连杆的旋转/偏移只影响它自己画在哪 */
  function decoupleSiblings(nodes) {
    var T = window.THREE;
    if (!T) return false;
    nodes.forEach(function (j) {
      if (j.type !== "joint" || !j.parent || j.parent === "base") return;
      var p = null;
      for (var i = 0; i < nodes.length; i++) if (nodes[i].id === j.parent) p = nodes[i];
      if (!p || p.type !== "joint") return;
      var L = null;
      for (var k = 0; k < nodes.length; k++) if (nodes[k].type === "link" && nodes[k].parent === p.id) { L = nodes[k]; break; }
      var R = (L && L.geometry && L.geometry.rot) || [0, 0, 0];
      var len = L ? geomLen(L.geometry) : 0;
      var qR = quatFromEuler(R);
      var mount = new T.Vector3(len, 0, 0).applyQuaternion(qR);
      j.mount = [mount.x, mount.y, mount.z];
      var qOld = quatFromEuler(j.origin || [0, 0, 0]);
      var qNew = qR.clone().multiply(qOld);
      var e = new T.Euler().setFromQuaternion(qNew, "XYZ");
      var DEG = Math.PI / 180;
      j.origin = [e.x / DEG, e.y / DEG, e.z / DEG];
    });
    return true;
  }

  S.upgrade = function (nodes, from) {
    if (from < 6) decoupleSiblings(nodes);
    if (from < 5) {
      nodes.forEach(function (n) {
        if (n.type === "link") {
          n.geometry = n.geometry || {};
          if (!n.geometry.rot) {
            var p = null;
            for (var i = 0; i < nodes.length; i++) if (nodes[i].id === n.parent) p = nodes[i];
            n.geometry.rot = (p && p.frame) ? p.frame.slice() : [0, 0, 0];
          }
        }
        if (n.type === "joint" && n.frame !== undefined) delete n.frame;
        if (n.type === "sensor" && !n.rot) n.rot = [0, 0, 0];
      });
    }
    return true;
  };

  /* 本次 migrate 做了什么：keep=原样 / upgraded=版本升级（数据仍在）/ rebuilt=原场景不可用、按旧配置重建。
     app.js 只对 upgraded 落盘；rebuilt 绝不自动保存，否则一次读不到就会把默认模型永久覆盖用户模型
     （2026-11-25、2026-11-27 各发生过一次）。 */
  S._lastAction = "keep";
  S._lastHadBackup = false;

  S.migrate = function (force) {
    var r = robot();
    S._lastAction = "keep";
    S._lastHadBackup = false;
    if (!force && r.scene && r.scene.nodes && r.scene.nodes.length) {
      if (r.scene.version >= S.VERSION) return r.scene;
      S.upgrade(r.scene.nodes, r.scene.version || 1);
      r.scene.version = S.VERSION;
      S._lastAction = "upgraded";
      return r.scene;
    }
    /* 走到这里 = 原场景树不可用（或强制重建）：先把还读得到的那份留底再重建，不留无痕覆盖。 */
    if (r.scene && r.scene.nodes && r.scene.nodes.length) {
      try { r.sceneBackup = r.scene; r.sceneBackupAt = new Date().toISOString(); S._lastHadBackup = true; } catch (e0) {}
    }
    var joints = r.joints || [];
    var links = r.links || {};
    var nodes = [];
    nodes.push({ id: "base", type: "joint", special: true, name: "基座", parent: null,
      mount: [0, 0, 0], axis: [0, 0, 1], origin: [0, 0, 0], zero: 0, dir: 1, motorId: null });
    nodes.push({ id: "l_base", type: "link", name: LINK_NAMES.base, parent: "base",
      geometry: { shape: "cylinder", r: 0.10, h: 0.08, offset: [0, 0, 0], rot: [0, 0, 0] } });

    var order = [], left = joints.slice(), guard = 0;
    while (left.length && guard++ < 200) {
      var pick = left.filter(function (j) {
        return !j.parent || j.parent === "base" || order.some(function (p) { return p.id === j.parent; });
      });
      if (!pick.length) pick = left.slice(0, 1);
      pick.forEach(function (j) { left = left.filter(function (x) { return x !== j; }); order.push(j); });
    }

    order.forEach(function (j) {
      var L = links[j.id] || {};
      var len = Number(L.len) || 0.2;
      var rr = Number(L.r) || 0.05;
      var parentId = (!j.parent || j.parent === "base") ? "base" : j.parent;
      var mount = [0, 0, 0];
      if (parentId !== "base") {
        var PL = nodes.filter(function (n) { return n.id === "l_" + parentId; })[0];
        mount = [geomLen(PL && PL.geometry) || 0, 0, 0];
      }
      nodes.push(Object.assign({}, j, {
        id: j.id, type: "joint", parent: parentId, mount: mount, frame: undefined,
        geometry: undefined, len: undefined, barrel: undefined
      }));
      nodes.push({ id: "l_" + j.id, type: "link", name: LINK_NAMES[j.id] || ((j.name || j.id) + " 连杆"), parent: j.id,
        geometry: { shape: "cylinder", r: rr, h: len, offset: L.offset || [0, 0, 0], rot: (j.frame || [0, 0, 0]).slice() } });
    });

    (APP.store.cfg.imus || []).forEach(function (im) {
      var host = im.role === "base" ? "l_base" : ("l_" + (im.mountedOn || "j4"));
      if (!S.byIdIn(nodes, host)) host = "l_base";
      nodes.push({ id: "s_" + im.id, type: "sensor", name: im.name || im.id, parent: host,
        sensor: { kind: "imu", role: im.role || "", uuid: im.uuid || "", model: im.model || "" },
        offset: [0, 0, 0], rot: [0, 0, 0] });
    });
    decoupleSiblings(nodes);
    r.scene = { version: S.VERSION, nodes: nodes };
    r.sceneRebuiltAt = new Date().toISOString();
    S._lastAction = "rebuilt";
    return r.scene;
  };

  S.init = function () {
    try {
      S.migrate(false);
      if (S._lastAction === "rebuilt") {
        APP.log.warn("场景树不可用，已按旧配置重建（" +
          (S._lastHadBackup ? "原数据已备份到 robot.sceneBackup" : "原数据已不存在") +
          "）；本次不自动写入本机存储，请确认模型后手动保存或导入备份");
      }
    } catch (e) {
      APP.log.error("场景树迁移失败：" + e.message);
      S._lastAction = "error";
    }
    return S._lastAction;
  };

  function uniqueId(prefix) { var i = 1; while (S.byId(prefix + i)) i++; return prefix + i; }

  S.canAdd = function (type, parentId) {
    var p = S.byId(parentId);
    if (!p) return false;
    if (type === "sensor") return p.type === "link";
    if (type === "joint" || type === "link") return p.type === "joint" || p.type === "link";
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
      node.mount = node.mount || [0, 0, 0];
      node.axis = node.axis || [0, 0, 1];
      node.origin = node.origin || [0, 0, 0];
      node.frame = node.frame || [0, 0, 0];
      node.zero = node.zero || 0; node.dir = node.dir || 1;
      node.motorId = node.motorId != null ? node.motorId : null;
      S.nodes().push(node);
      S.nodes().push({ id: uniqueId("l_"), type: "link", name: (node.name || node.id) + " 连杆", parent: node.id,
        geometry: { shape: "cylinder", r: 0.04, h: 0.15, offset: [0, 0, 0], rot: [0, 0, 0] } });
    } else if (type === "link") {
      node.geometry = node.geometry || { shape: "none", offset: [0, 0, 0], rot: [0, 0, 0] };
      S.nodes().push(node);
    } else {
      node.sensor = node.sensor || { kind: "imu", role: "", uuid: "" };
      node.offset = node.offset || [0, 0, 0];
      node.rot = node.rot || [0, 0, 0];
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

  S.reparent = function (id, parentId) {
    if (id === "base") return false;
    var n = S.byId(id), target = S.byId(parentId);
    if (!n || !target || !S.canAdd(n.type, parentId)) return false;
    var cur = target, guard = 0;
    while (cur && guard++ < 300) { if (cur.id === id) return false; cur = S.parentOf(cur); }
    n.parent = parentId;
    return true;
  };

  S.walk = function (fn) {
    var seen = {}, deep = 0;
    (function rec(id) {
      S.children(id).forEach(function (n) {
        if (seen[n.id] || deep > 400) return;
        seen[n.id] = true; deep++;
        fn(n); rec(n.id);
      });
    })(null);
  };
})(window.APP);
