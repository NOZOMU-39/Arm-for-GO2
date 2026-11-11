/* view3d.js — 三维主视图（P3 A 档）
 * 世界系 Z 朝上；连杆沿局部 +Z；关节绕配置 axis 旋转；每个关节有独立方块 + 名称标签。
 * 视角沿用 SolidWorks：左键空白拖=平移、点关节=选中；中键拖=旋转；右键拖=平移；滚轮=缩放；双击=适应。
 * 坐标配色按 MuJoCo：X 纯红 / Y 纯绿 / Z 纯蓝（不受色调映射影响）。
 */
(function (APP) {
  "use strict";
  var V = APP.view3d = {};
  var T = window.THREE;
  if (!T) { APP.log.error("three.js 未加载：三维视图不可用"); return; }

  var DEG = Math.PI / 180;
  var LINK_COLOR = 0x5a6b7c;       /* 连杆默认色，可在编辑器里改 */
  var AP_DEFAULT = { joint: { color: "#3fbf7f", rScale: 1.6, hScale: 2.0 }, sensor: { color: "#ff8c00", size: 0.03 } };
  function ap() {
    var a = (cfg().appearance) || {};
    return {
      joint: Object.assign({}, AP_DEFAULT.joint, a.joint || {}),
      sensor: Object.assign({}, AP_DEFAULT.sensor, a.sensor || {})
    };
  }
  function hexOf(s, fallback) { return (s && /^#[0-9a-fA-F]{6}$/.test(s)) ? parseInt(s.slice(1), 16) : fallback; }
  var renderer, scene, camPersp, camOrtho, cam, mode = "persp";
  var curView = "front", viewSel = null, modeSel = null, saveTimer = null;
  var root = null, baseGroup = null, nodes_ = {}, meshes = {};
  var container, canvas;
  var target = new T.Vector3(0, 0, 0.45), radius = 3.0, theta = -Math.PI / 2, phi = Math.PI / 2.6;
  var drag = null, moved = false, lastX = 0, lastY = 0;
  var frames = 0, fps = 0, fpsT = performance.now(), lastStats = 0;
  var raycaster = new T.Raycaster(), ndc = new T.Vector2();
  var showJointModel = true, showLinkModel = true, showSensorModel = true;
  var showJointAxes = false, showNames = false, showSensorNames = false, showSensorAxes = false;
  var showLinkNames = false, showLinkAxes = false;
  var builtCount = { link: 0, joint: 0, sensor: 0 };
  var started = false, warnShown = false;
  var pickedJoint = null;

  function cfg() { return (APP.store.cfg && APP.store.cfg.robot) || {}; }
  function links() { return cfg().links || {}; }

  function S() { return APP.scene; }
  function nodes() { return APP.scene ? APP.scene.nodes() : []; }
  function nodeById(id) { return APP.scene ? APP.scene.byId(id) : null; }
  function jointNodes() {
    return nodes().filter(function (n) { return n.type === "joint" && !n.special; });
  }
  function geomOf(jid) {
    return APP.scene ? APP.scene.geomOf(jid) : { shape: "cylinder", len: 0.2, r: 0.05, offset: [0, 0, 0], barrel: 0 };
  }
  function linkNode(jid) { return APP.scene ? APP.scene.linkOfJoint(jid) : null; }
  function baseSource() {
    var r = cfg();
    var s = r.baseSource || r.baseMode || "fixed";
    return s === "imu" ? "input" : s;
  }
  function imuList() { return (APP.mock && APP.mock.imus) || []; }

  function makeMat(color) {
    return new T.MeshStandardMaterial({ color: color, metalness: 0.2, roughness: 0.6 });
  }
  function pureMat(hex) { return new T.MeshBasicMaterial({ color: hex, toneMapped: false }); }

  function axisArrow(dir, hex, len) {
    var g = new T.Group();
    var mat = pureMat(hex);
    var L = len || 0.5;
    var shaft = new T.Mesh(new T.CylinderGeometry(L * 0.012, L * 0.012, L, 8), mat);
    shaft.rotation.x = Math.PI / 2; shaft.position.z = L / 2;
    var tip = new T.Mesh(new T.ConeGeometry(L * 0.04, L * 0.12, 10), mat);
    tip.rotation.x = Math.PI / 2; tip.position.z = L + L * 0.05;
    g.add(shaft); g.add(tip);
    g.quaternion.setFromUnitVectors(new T.Vector3(0, 0, 1), dir.clone().normalize());
    return g;
  }

  function makeLabel(text) {
    var c = document.createElement("canvas");
    c.width = 320; c.height = 72;
    var x = c.getContext("2d");
    x.fillStyle = "rgba(8,12,17,0.72)"; x.fillRect(0, 0, 320, 72);
    x.strokeStyle = "rgba(90,120,150,0.8)"; x.lineWidth = 3; x.strokeRect(1.5, 1.5, 317, 69);
    x.fillStyle = "#cfe0f2"; x.font = "30px sans-serif"; x.textBaseline = "middle";
    x.fillText(text, 12, 38);
    var sp = new T.Sprite(new T.SpriteMaterial({ map: new T.CanvasTexture(c), transparent: true, depthWrite: false, depthTest: false }));
    sp.scale.set(0.34, 0.077, 1);
    return sp;
  }

  function initScene() {
    scene = new T.Scene();
    scene.background = new T.Color(0x0d1117);
    scene.add(new T.HemisphereLight(0xbfd4ea, 0x1a2028, 1.0));
    var d1 = new T.DirectionalLight(0xffffff, 1.1); d1.position.set(2.5, -3, 4); scene.add(d1);
    var d2 = new T.DirectionalLight(0x88aaff, 0.45); d2.position.set(-3, 2, 1.5); scene.add(d2);
    var grid = new T.GridHelper(6, 60, 0x2a3642, 0x1b242e);
    grid.rotation.x = Math.PI / 2; scene.add(grid);
    var axes = new T.Group();
    axes.add(axisArrow(new T.Vector3(1, 0, 0), 0xff0000, 0.5));
    axes.add(axisArrow(new T.Vector3(0, 1, 0), 0x00ff00, 0.5));
    axes.add(axisArrow(new T.Vector3(0, 0, 1), 0x0000ff, 0.5));
    scene.add(axes);
    baseGroup = new T.Group(); scene.add(baseGroup);
  }

  /* 画一个几何块：offset/rot 各自独立，一根杆可以挂多个 */
  function drawPart(part, parentObj, key) {
    part = part || {};
    var g = new T.Group();
    var off = part.offset || [0, 0, 0];
    g.position.set(Number(off[0]) || 0, Number(off[1]) || 0, Number(off[2]) || 0);
    var rr = part.rot || [0, 0, 0];
    g.quaternion.setFromEuler(new T.Euler((Number(rr[0]) || 0) * DEG, (Number(rr[1]) || 0) * DEG, (Number(rr[2]) || 0) * DEG, "XYZ"));
    parentObj.add(g);

    var shape = part.shape || "none";
    var r = Number(part.r) || 0.04, h = Number(part.h) || 0.1;
    var sx = Number(part.sx) || 0.1, sy = Number(part.sy) || 0.1, sz = Number(part.sz) || 0.1;
    var mesh = null;
    if (shape === "cylinder") {
      mesh = new T.Mesh(new T.CylinderGeometry(r, r, h, 24), makeMat(0x5a6b7c));
      mesh.rotation.z = -Math.PI / 2; mesh.position.x = h / 2;
    } else if (shape === "capsule") {
      var cg = (T.CapsuleGeometry ? new T.CapsuleGeometry(r, Math.max(0.001, h), 6, 16) : new T.CylinderGeometry(r, r, h, 20));
      mesh = new T.Mesh(cg, makeMat(0x5a6b7c));
      mesh.rotation.z = -Math.PI / 2; mesh.position.x = h / 2;
    } else if (shape === "box") {
      mesh = new T.Mesh(new T.BoxGeometry(sx, sy, sz), makeMat(0x5a6b7c));
      mesh.position.x = sx / 2;
    } else if (shape === "sphere") {
      mesh = new T.Mesh(new T.SphereGeometry(r, 24, 16), makeMat(0x5a6b7c));
      mesh.position.x = r;
    } else if (shape === "mesh") {
      var mg = APP.mesh && APP.mesh.get(key);
      if (mg) {
        mesh = new T.Mesh(mg, makeMat(0x7c8b99));
        var scale = Number(part.scale) || 1;
        mesh.scale.set(scale, scale, scale);
      }
    }
    if (mesh && showLinkModel) {
      var lc = (part.color && /^#[0-9a-fA-F]{6}$/.test(part.color)) ? parseInt(part.color.slice(1), 16) : LINK_COLOR;
      mesh.material.color.setHex(lc);
      mesh.userData.nodeId = key.split(":")[0];
      mesh.userData.baseColor = lc;
      g.add(mesh);
      meshes[key] = mesh;
      return { group: g, mesh: mesh };
    }
    return { group: g, mesh: null };
  }

  function drawLink(geo, parentObj, nodeId) {
    geo = geo || {};
    var pri = drawPart(geo, parentObj, nodeId);
    var holder = pri.group;
    if (pri.mesh) builtCount.link++;

    if (showLinkNames) {
      var ln = APP.scene && APP.scene.byId(nodeId);
      var llab = makeLabel("连杆 " + ((ln && ln.name) || nodeId));
      llab.position.set(0.02, 0, 0.06);
      llab.userData.nodeId = nodeId;
      holder.add(llab);
    }
    if (showLinkAxes) {
      var lax = new T.Group();
      lax.userData.linkAxes = true;
      lax.userData.nodeId = nodeId;
      lax.add(axisArrow(new T.Vector3(1, 0, 0), 0xff0000, 0.08));
      lax.add(axisArrow(new T.Vector3(0, 1, 0), 0x00ff00, 0.08));
      lax.add(axisArrow(new T.Vector3(0, 0, 1), 0x0000ff, 0.08));
      holder.add(lax);
    }
    (geo.parts || []).forEach(function (pt, i) {
      pt = pt || {};
      var key = nodeId + ":" + (pt.pid || ("p" + (i + 1)));
      drawPart(pt, parentObj, key);
    });
    if (APP.scene) {
      APP.scene.children(nodeId).forEach(function (k) { if (k.type === "sensor") drawSensor(k, holder); });
    }
    return holder;
  }

  function drawSensor(sensorNode, parent) {
    var off = sensorNode.offset || [0, 0, 0];
    var g = new T.Group();
    g.position.set(Number(off[0]) || 0, Number(off[1]) || 0, Number(off[2]) || 0);
    var rr2 = sensorNode.rot || [0, 0, 0];
    g.quaternion.setFromEuler(new T.Euler((Number(rr2[0]) || 0) * DEG, (Number(rr2[1]) || 0) * DEG, (Number(rr2[2]) || 0) * DEG, "XYZ"));
    if (showSensorModel) {
      var apS = ap().sensor;
      var sz = Math.max(0.001, Number(apS.size) || 0.03);
      var box = new T.Mesh(new T.BoxGeometry(sz, sz, sz), makeMat(hexOf(apS.color, 0xff8c00)));
      box.userData.nodeId = sensorNode.id;
      g.add(box);
      box.userData.baseColor = hexOf(apS.color, 0xff8c00);
      meshes[sensorNode.id] = box;
      builtCount.sensor++;
    }
    if (showSensorNames) {
      var lab = makeLabel("传感器 " + (sensorNode.name || sensorNode.id));
      lab.position.set(0, 0, 0.07);
      lab.userData.nodeId = sensorNode.id;
      g.add(lab);
    }
    if (showSensorAxes) {
      var sax = new T.Group();
      sax.userData.sensorAxes = true;
      sax.userData.nodeId = sensorNode.id;
      sax.add(axisArrow(new T.Vector3(1, 0, 0), 0xff0000, 0.08));
      sax.add(axisArrow(new T.Vector3(0, 1, 0), 0x00ff00, 0.08));
      sax.add(axisArrow(new T.Vector3(0, 0, 1), 0x0000ff, 0.08));
      g.add(sax);
    }
    parent.add(g);
    return g;
  }

  function buildJoint(jn, parentObj) {
    var g = new T.Group();
    var mp = jn.mount || [0, 0, 0];
    g.position.set(Number(mp[0]) || 0, Number(mp[1]) || 0, Number(mp[2]) || 0);
    g.userData.nodeId = jn.id;
    var oe = jn.origin || [0, 0, 0];
    g.userData.q0 = new T.Quaternion().setFromEuler(new T.Euler(
      (Number(oe[0]) || 0) * DEG, (Number(oe[1]) || 0) * DEG, (Number(oe[2]) || 0) * DEG, "XYZ"));
    parentObj.add(g);
    nodes_[jn.id] = g;

    var link = linkNode(jn.id);
    var geo = (link && link.geometry) || geomOf(jn.id);
    var linkGroup = new T.Group();   /* 纯容器：offset/rot 统一在 drawLink 里套 */
    g.add(linkGroup);

    var drawn = drawLink(geo, linkGroup, link ? link.id : jn.id);
    var r = Math.max(0.02, Number(geo.r) || 0.04);

    if (showJointModel) {
      var apJ = ap().joint;
      var jr = r * (Number(apJ.rScale) || 1.6);
      var jh = r * (Number(apJ.hScale) || 2.0);
      var jb = new T.Mesh(new T.CylinderGeometry(jr, jr, jh, 22), makeMat(hexOf(apJ.color, 0x3fbf7f)));
      jb.rotation.x = Math.PI / 2;
      jb.userData.nodeId = jn.id;
      g.add(jb);
      jb.userData.baseColor = hexOf(apJ.color, 0x3fbf7f);
      meshes[jn.id + ":joint"] = jb;
      builtCount.joint++;
    }

    if (showJointAxes) {
      var ax = new T.Group();
      ax.add(axisArrow(new T.Vector3(1, 0, 0), 0xff0000, Math.max(0.1, r * 2.6)));
      ax.add(axisArrow(new T.Vector3(0, 1, 0), 0x00ff00, Math.max(0.1, r * 2.6)));
      ax.add(axisArrow(new T.Vector3(0, 0, 1), 0x0000ff, Math.max(0.1, r * 2.6)));
      ax.userData.nodeId = jn.id;
      g.add(ax);
    }
    if (showNames) {
      var lab = makeLabel("关节 " + (jn.name || jn.id));
      lab.position.set(r * 2.4, r * 1.6, 0);
      lab.userData.nodeId = jn.id;
      g.add(lab);
    }

    var kids = APP.scene.children(jn.id);
    var childJoints = kids.filter(function (k) { return k.type === "joint"; });
    kids.filter(function (k) { return k.type === "link" && k.id !== (link && link.id); }).forEach(function (k) { drawLink(k.geometry || {}, linkGroup, k.id); });
    kids.filter(function (k) { return k.type === "sensor"; }).forEach(function (k) { if (!link) drawSensor(k, linkGroup); });

    if (!childJoints.length) {
      var endX = 0.05;
      if (geo.shape === "cylinder" || geo.shape === "capsule") endX = Number(geo.h) || 0.05;
      else if (geo.shape === "box") endX = Number(geo.sx) || 0.05;
      else if (geo.shape === "sphere") endX = 2 * (Number(geo.r) || 0.03);
      var tipMark = new T.Object3D();
      tipMark.position.x = endX;
      tipMark.userData.nodeId = jn.id + ":tip";
      linkGroup.add(tipMark);
      meshes[jn.id + ":tip"] = tipMark;
    }
    /* 关节挂在父关节下：与 link 是兄弟，不受 link 的平移/旋转影响 */
    childJoints.forEach(function (c) { buildJoint(c, g); });
    return g;
  }

  function buildRobot() {
    if (root) baseGroup.remove(root);
    nodes_ = {}; meshes = {}; builtCount = { link: 0, joint: 0, sensor: 0 };
    root = new T.Group(); baseGroup.add(root);
    if (!APP.scene) { APP.log.error("场景树未初始化"); return root; }
    var base = APP.scene.root();
    if (!base) { APP.log.error("场景树缺少 base 节点"); return root; }

    var bg = new T.Group();
    bg.userData.nodeId = base.id;
    root.add(bg);
    nodes_[base.id] = bg;
    var kids = APP.scene.children(base.id);
    kids.forEach(function (k) {
      if (k.type === "sensor") drawSensor(k, bg);
      else if (k.type === "link") drawLink(k.geometry || {}, bg, k.id);
    });
    kids.filter(function (k) { return k.type === "joint"; }).forEach(function (c) { buildJoint(c, bg); });
    updateFK();
    refreshHighlight();
    return root;
  }

  function selectedNodeId() {
    if (APP.ui && APP.ui.selNode) return APP.ui.selNode;
    return null;
  }

  function refreshHighlight() {
    var cur = selectedNodeId();
    var curJoint = cur ? (nodeById(cur) && (nodeById(cur).type === "joint" ? cur : null)) : null;
    if (!curJoint && cur) {
      var sn = nodeById(cur);
      if (sn && sn.parent) curJoint = (nodeById(sn.parent) || {}).type === "joint" ? sn.parent : null;
    }
    Object.keys(meshes).forEach(function (k) {
      var m = meshes[k];
      if (!m || !m.material) return;
      var owner = k.split(":")[0];
      var on = owner === cur || owner === curJoint || (k.indexOf(":joint") >= 0 && owner === curJoint);
      if (k.indexOf(":joint") >= 0) {
        m.material.color.setHex(on ? 0x2d7dd2 : (m.userData.baseColor || hexOf(ap().joint.color, 0x3fbf7f)));
        if (m.material.emissive) m.material.emissive.setHex(on ? 0x12395c : 0x000000);
      } else {
        var node = nodeById(owner);
        var base = (m.userData && m.userData.baseColor) || ((node && node.type === "sensor") ? hexOf(ap().sensor.color, 0xff8c00) : LINK_COLOR);
        m.material.color.setHex(on ? 0x2d7dd2 : base);
      }
    });
  }

  function motorAngle(motorId) {
    var m = APP.mock && APP.mock.find ? APP.mock.find(motorId) : null;
    return m ? m.angle() : 0;
  }

  function nodeAngle(jn) {
    if (jn.motorId == null) return 0;
    return motorAngle(jn.motorId);
  }

  function updateFK() {
    if (!APP.scene) return;
    nodes().forEach(function (jn) {
      if (jn.type !== "joint") return;
      var g = nodes_[jn.id];
      if (!g) return;
      var a = (nodeAngle(jn) - (Number(jn.zero) || 0)) * (Number(jn.dir) || 1) * DEG;
      var axis = jn.axis || [0, 0, 1];
      var v = new T.Vector3(axis[0] || 0, axis[1] || 0, axis[2] || 0);
      if (v.length() < 1e-6) v.set(0, 0, 1);
      var qA = new T.Quaternion().setFromAxisAngle(v.normalize(), a);
      var q0 = g.userData.q0 || new T.Quaternion();
      g.quaternion.copy(q0).multiply(qA);
    });
    if (APP.scene.root()) {
      var bg = nodes_[APP.scene.root().id];
      if (bg && baseGroup) { bg.matrixAutoUpdate = true; }
    }
    applyBase();
  }

  /* 安装朝向：IMU 自己的 xyz 轴与建模坐标系不一定一致（装在定子上转了 90°、
     或者某根轴朝反），所以把 IMU 读数先转到建模坐标系里再用。
     存的是三轴欧拉角（ZYX，与 IMU 读数同一口径），默认 [0,0,0] = 不做任何变换
     （与加入本功能之前的行为完全一致）。挂在 IMU 对象上而不是基座上：同一台
     IMU 换给别的节点用，安装关系也不变。 */
  function mountQuat(im) {
    var m = (im && im.mountRpy) || [0, 0, 0];
    return new T.Quaternion().setFromEuler(new T.Euler(
      (Number(m[0]) || 0) * DEG, (Number(m[1]) || 0) * DEG, (Number(m[2]) || 0) * DEG, "ZYX"));
  }

  function applyBase() {
    if (!baseGroup) return;
    var r = cfg();
    var src = baseSource();
    var e = new T.Euler(0, 0, 0, "ZYX");
    if (src === "input") {
      var id = r.baseImuId || "base";
      var im = imuList().filter(function (x) { return x.id === id; })[0];
      if (im && !im.lost) {
        e.set(im.roll * DEG, im.pitch * DEG, im.yaw * DEG, "ZYX");
        /* IMU 自身的姿态，右边再乘安装朝向：安装朝向描述的是“建模坐标系的轴
           在 IMU 坐标里怎么摆”，属于同一刚体的体坐标系变换，必须右乘；
           左乘等于在世界系里再转一次，轴向对不上时滚转符号会反。 */
        baseGroup.quaternion.copy(new T.Quaternion().setFromEuler(e)).multiply(mountQuat(im));
        return;
      } else if (!warnShown) {
        warnShown = true;
        APP.log.warn("基座姿态输入源（" + id + "）不可用，已回退到固定（世界水平）");
      }
    } else if (src === "manual") {
      var m = r.baseEuler || [0, 0, 0];
      e.set(m[0] * DEG, m[1] * DEG, m[2] * DEG, "ZYX");
    }
    baseGroup.quaternion.setFromEuler(e);
  }

  /* 面板读数用：当前基座的实际姿态（已含安装朝向）与所取 IMU 的原始读数。 */
  function baseState() {
    var r = cfg(), src = baseSource(), out = { src: src, imuId: r.baseImuId || "base", imuEuler: null };
    if (src === "input") {
      var id = out.imuId;
      var im = imuList().filter(function (x) { return x.id === id; })[0];
      if (im && !im.lost) out.imuEuler = [im.roll, im.pitch, im.yaw];
    }
    if (baseGroup) {
      var e = new T.Euler().setFromQuaternion(baseGroup.quaternion, "ZYX");
      out.euler = [e.x / DEG, e.y / DEG, e.z / DEG];
    } else out.euler = [0, 0, 0];
    return out;
  }

  /* 以当前姿态为零：把此刻的 IMU 读数当作“建模坐标系里的零姿态”，
     反解出安装朝向。用它对准一次，以后就只显示相对这个姿态的变化。 */
  function baseMountZero() {
    var st = baseState();
    if (!st.imuEuler) return null;
    var q = new T.Quaternion().setFromEuler(new T.Euler(
      st.imuEuler[0] * DEG, st.imuEuler[1] * DEG, st.imuEuler[2] * DEG, "ZYX"));
    var e = new T.Euler().setFromQuaternion(q.clone().invert(), "ZYX");
    return [e.x / DEG, e.y / DEG, e.z / DEG];
  }

  /* 轴向对应：sel[k] 是“建模第 k 根轴在 IMU 坐标里对应哪根轴、什么符号”，
    形如 ["+y","-x","+z"]。矩阵的第 k 列就是它。只有行列式 +1 的
     选择才能用旋转表示（镜像会改变手性，四元数表达不了）。 */
  var AXIS_NAMES = ["x", "y", "z"];
  function axesMatrix(sel) {
    var cols = [];
    for (var k = 0; k < 3; k++) {
      var s = String((sel && sel[k]) || ("+" + AXIS_NAMES[k])).trim();
      var sign = s.charAt(0) === "-" ? -1 : 1;
      var ax = AXIS_NAMES.indexOf(s.replace(/^[+-]/, "").toLowerCase());
      if (ax < 0) return null;
      var v = new T.Vector3(0, 0, 0);
      v.setComponent(ax, sign);
      cols.push(v);
    }
    return new T.Matrix4().makeBasis(cols[0], cols[1], cols[2]);
  }
  function axesToRpy(sel) {
    var m = axesMatrix(sel);
    if (!m || Math.abs(m.determinant() - 1) > 1e-6) return null;
    var e = new T.Euler().setFromQuaternion(new T.Quaternion().setFromRotationMatrix(m), "ZYX");
    return [e.x / DEG, e.y / DEG, e.z / DEG];
  }
  function rpyToAxes(rpy) {
    var v = rpy || [0, 0, 0];
    var q = new T.Quaternion().setFromEuler(new T.Euler(
      (Number(v[0]) || 0) * DEG, (Number(v[1]) || 0) * DEG, (Number(v[2]) || 0) * DEG, "ZYX"));
    var m = new T.Matrix4().makeRotationFromQuaternion(q);
    var out = [];
    for (var c = 0; c < 3; c++) {
      var hit = 0, idx = -1;
      for (var r = 0; r < 3; r++) {
        var val = m.elements[c * 4 + r];
        if (Math.abs(Math.abs(val) - 1) < 1e-6) { hit++; idx = r; }
        else if (Math.abs(val) > 1e-6) return null;
      }
      if (hit !== 1) return null;
      out.push((m.elements[c * 4 + idx] < 0 ? "-" : "+") + AXIS_NAMES[idx]);
    }
    return out;
  }

  /* 面板只让用户定 X、Y 两根轴的对应，第三根按右手系自动算（叉乘），
     这样永远凑不出镜像，也就不会出现“改一根轴另一根被拒”的死循环。 */
  var AXIS_VEC = { x: [1, 0, 0], y: [0, 1, 0], z: [0, 0, 1] };
  function axisVec(s) {
    var t = String(s || "").trim();
    var sign = t.charAt(0) === "-" ? -1 : 1;
    var v = AXIS_VEC[t.replace(/^[+-]/, "").toLowerCase()];
    return v ? [sign * v[0], sign * v[1], sign * v[2]] : null;
  }
  function crossAxis(a0, a1) {
    var p = axisVec(a0), q = axisVec(a1);
    if (!p || !q) return null;
    var c = [p[1] * q[2] - p[2] * q[1], p[2] * q[0] - p[0] * q[2], p[0] * q[1] - p[1] * q[0]];
    var idx = -1, cnt = 0, sign = "";
    for (var i = 0; i < 3; i++) {
      if (Math.abs(c[i]) > 1e-9) { cnt++; idx = i; sign = c[i] > 0 ? "+" : "-"; }
    }
    return cnt === 1 ? (sign + AXIS_NAMES[idx]) : null;
  }

  function applyCamera() {
    var sinp = Math.sin(phi);
    var pos = new T.Vector3(
      target.x + radius * sinp * Math.cos(theta),
      target.y + radius * sinp * Math.sin(theta),
      target.z + radius * Math.cos(phi)
    );
    cam.position.copy(pos);
    cam.up.set(0, 0, 1);
    cam.lookAt(target);
    if (cam.isOrthographicCamera) {
      var h = radius * 0.5, w = h * cam.aspect;
      cam.left = -w; cam.right = w; cam.top = h; cam.bottom = -h;
      cam.near = -200; cam.far = 200;
      cam.updateProjectionMatrix();
    }
  }

  function fit() {
    var box = new T.Box3().setFromObject(root || baseGroup);
    if (!box.isEmpty()) {
      var c = new T.Vector3(); box.getCenter(c);
      target.copy(c);
      var size = new T.Vector3(); box.getSize(size);
      radius = Math.max(size.length() * 1.15, 0.6);
    }
    saveViewSoon();
    applyCamera();
  }

  var VIEWS = {
    front: [0, -1, 0], back: [0, 1, 0], left: [-1, 0, 0], right: [1, 0, 0],
    top: [0, 0, 1], bottom: [0, 0, -1],
    iso: [1, -1, 0.75], iso2: [1, -1, 1], iso3: [-1, -1, 1]
  };

  function viewCfg() { return (APP.store.cfg.view) || (APP.store.cfg.view = {}); }
  function saveView() {
    if (!APP.store || !APP.store.cfg) return;
    var v = viewCfg();
    v.saved = true; v.mode = mode; v.view = curView;
    v.theta = theta; v.phi = phi; v.radius = radius;
    v.target = [target.x, target.y, target.z];
    APP.store.save();
  }
  function saveViewSoon() {
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(saveView, 250);
  }
  function syncViewUI() {
    if (viewSel) viewSel.value = curView;
    if (modeSel) modeSel.value = mode;
  }

  function setView(name) {
    curView = VIEWS[name] ? name : "iso";
    var d = VIEWS[name] || VIEWS.iso;
    var off = new T.Vector3(d[0], d[1], d[2]).normalize().multiplyScalar(radius);
    phi = Math.acos(Math.max(-1, Math.min(1, off.z / radius)));
    theta = Math.atan2(off.y, off.x);
    applyCamera();
    syncViewUI(); saveViewSoon();
  }

  function setMode(m) {
    mode = m;
    syncViewUI(); saveViewSoon();
    var pos = cam.position.clone();
    cam = (m === "ortho") ? camOrtho : camPersp;
    cam.position.copy(pos);
    cam.up.set(0, 0, 1);
    cam.lookAt(target);
    applyCamera();
  }

  function jointAt(ev) {
    if (!root) return null;
    var r = canvas.getBoundingClientRect();
    ndc.x = ((ev.clientX - r.left) / r.width) * 2 - 1;
    ndc.y = -((ev.clientY - r.top) / r.height) * 2 + 1;
    raycaster.setFromCamera(ndc, cam);
    var hits = raycaster.intersectObjects(root.children, true);
    for (var i = 0; i < hits.length; i++) {
      var o = hits[i].object;
      while (o && !o.userData.nodeId) o = o.parent;
      if (o && o.userData.nodeId) return o.userData.nodeId;
    }
    return null;
  }

  function onPointerDown(ev) {
    if (ev.button === 0) {
      /* 左键：点在关节上=选择；点在空白处拖动=平移 */
      drag = jointAt(ev) ? "pick" : "pan";
      moved = false; lastX = ev.clientX; lastY = ev.clientY;
      if (canvas.setPointerCapture) { try { canvas.setPointerCapture(ev.pointerId); } catch (e) {} }
      return;
    }
    if (ev.button === 1 || ev.button === 2) {
      drag = (ev.ctrlKey || ev.shiftKey || ev.button === 2) ? "pan" : "rotate";
      moved = false; lastX = ev.clientX; lastY = ev.clientY;
      if (canvas.setPointerCapture) { try { canvas.setPointerCapture(ev.pointerId); } catch (e) {} }
      ev.preventDefault();
    }
  }

  function onPointerMove(ev) {
    if (!drag) return;
    var dx = ev.clientX - lastX, dy = ev.clientY - lastY;
    lastX = ev.clientX; lastY = ev.clientY;
    if (Math.abs(dx) + Math.abs(dy) > 2) moved = true;
    if (drag === "rotate") {
      theta -= dx * 0.008;
      phi = Math.max(0.05, Math.min(Math.PI - 0.05, phi - dy * 0.008));
    } else if (drag === "pan") {
      var dir = new T.Vector3().subVectors(target, cam.position).normalize();
      var right = new T.Vector3().crossVectors(dir, cam.up).normalize();
      var up = new T.Vector3().crossVectors(right, dir).normalize();
      var k = radius * 0.0016;
      target.addScaledVector(right, -dx * k);
      target.addScaledVector(up, dy * k);
    }
    applyCamera();
  }

  function clearSelection() {
    if (!APP.ui) return;
    APP.ui.selNode = null; APP.ui.sel = null; APP.ui.selKind = null;
    APP.ui.renderSidebar(); APP.ui.renderContext();
    refreshHighlight();
  }

  function onPointerUp(ev) {
    if (drag === "pick") { if (!moved) pick(ev); drag = null; return; }
    if (drag === "pan" && !moved && !jointAt(ev)) { clearSelection(); }
    if (drag === "rotate" || drag === "pan") saveViewSoon();
    drag = null;
    if (canvas.releasePointerCapture) { try { canvas.releasePointerCapture(ev.pointerId); } catch (e) {} }
  }

  function onWheel(ev) {
    radius = Math.max(0.15, Math.min(40, radius * Math.exp(ev.deltaY * 0.0012)));
    applyCamera();
    saveViewSoon();
    ev.preventDefault();
  }

  function pick(ev) {
    if (!root) return;
    var r = canvas.getBoundingClientRect();
    ndc.x = ((ev.clientX - r.left) / r.width) * 2 - 1;
    ndc.y = -((ev.clientY - r.top) / r.height) * 2 + 1;
    raycaster.setFromCamera(ndc, cam);
    var hits = raycaster.intersectObjects(root.children, true);
    if (!hits.length) return;
    var jid = null;
    for (var i = 0; i < hits.length && !jid; i++) {
      var o = hits[i].object;
      while (o && !o.userData.nodeId) o = o.parent;
      if (o && o.userData.nodeId) jid = o.userData.nodeId;
    }
    if (!jid) return;
    var n = nodeById(jid);
    if (!n) return;
    pickedJoint = jid;
    APP.ui.selNode = (jid.indexOf(":") >= 0 ? jid.split(":")[0] : jid);
    if (n.type === "joint" && n.motorId != null) { APP.ui.sel = n.motorId; APP.ui.tab = "状态"; }
    APP.ui.renderSidebar(); APP.ui.renderContext();
    refreshHighlight();
    APP.log.info("三维视图选中：" + (n.type === "joint" ? "关节 " : (n.type === "link" ? "连杆 " : "传感器 ")) + (n.name || n.id));
  }

  function resize() {
    if (!renderer || !container) return;
    var w = container.clientWidth, h = container.clientHeight;
    if (w < 2 || h < 2) return;
    renderer.setSize(w, h, false);
    camPersp.aspect = w / h; camPersp.updateProjectionMatrix();
    camOrtho.aspect = w / h; camOrtho.updateProjectionMatrix();
    applyCamera();
  }

  function frame() {
    if (!started) return;
    requestAnimationFrame(frame);
    if (!container || container.clientWidth < 2) return;
    updateFK();
    renderer.render(scene, cam);
    frames++;
    var now = performance.now();
    if (now - fpsT > 500) { fps = Math.round(frames * 1000 / (now - fpsT)); frames = 0; fpsT = now; }
    if (now - lastStats > 250) { lastStats = now; paintStats(); }
  }

  function tipWorld() {
    var tip = new T.Vector3();
    var keys = Object.keys(meshes).filter(function (k) { return k.indexOf(":tip") >= 0; });
    if (keys.length) meshes[keys[keys.length - 1]].getWorldPosition(tip);
    return tip;
  }

  function paintStats() {
    var el = document.getElementById("v3dStats");
    if (!el) return;
    var tip = tipWorld();
    var srcName = baseSource() === "input" ? ("IMU 输入（" + (cfg().baseImuId || "base") + "）")
      : (baseSource() === "manual" ? "手动欧拉角" : "固定（世界水平）");
    el.textContent = fps + " fps · 基座输入：" + srcName + " · 末端 (" + tip.x.toFixed(2) + ", " + tip.y.toFixed(2) + ", " + tip.z.toFixed(2) + ") m";
  }

  function inputOptions() {
    var out = [["fixed", "基座输入：固定"], ["manual", "基座输入：手动欧拉角"]];
    imuList().forEach(function (x) { out.push(["imu:" + x.id, "基座输入：IMU #" + x.id + " " + x.name]); });
    return out;
  }

  function refreshBaseShow() {
    var el = document.getElementById("v3dBaseShow");
    if (!el) return;
    var s = baseSource();
    var txt = s === "fixed" ? "基座输入：固定" : (s === "manual" ? "基座输入：手动" : ("基座输入：IMU #" + (cfg().baseImuId || "base")));
    el.textContent = txt;
  }

  function currentInputValue() {
    var s = baseSource();
    return s === "input" ? ("imu:" + (cfg().baseImuId || "base")) : s;
  }

  function applyInputValue(v) {
    var r = APP.store.cfg.robot;
    if (v.indexOf("imu:") === 0) { r.baseSource = "input"; r.baseImuId = v.slice(4); }
    else { r.baseSource = v; }
    APP.store.save(); warnShown = false; applyBase(); APP.ui.renderSidebar();
    APP.log.info("基座姿态输入改为：" + v);
  }

  function buildBar() {
    var bar = document.getElementById("v3dBar");
    if (!bar) return;
    bar.innerHTML = "";
    function sel(opts, val, onChange, title) {
      var s = document.createElement("select");
      if (title) s.title = title;
      opts.forEach(function (o) {
        var op = document.createElement("option");
        op.value = o[0]; op.textContent = o[1];
        if (o[0] === val) op.selected = true;
        s.appendChild(op);
      });
      s.onchange = function () { onChange(s.value); };
      return s;
    }

    var lab = document.createElement("span"); lab.className = "v3d-lab"; lab.textContent = "视图定向";
    bar.appendChild(lab);
    viewSel = sel([
      ["iso", "等轴测"], ["front", "前视"], ["back", "后视"], ["left", "左视"], ["right", "右视"],
      ["top", "俯视"], ["bottom", "仰视"], ["iso2", "上下二等角轴测"], ["iso3", "左右二等角轴测"]
    ], curView, function (v) { setView(v); }, "视图定向（SW 式）");
    bar.appendChild(viewSel);

    var fb = document.createElement("button");
    fb.className = "ghost"; fb.textContent = "适应"; fb.title = "缩放到合适大小（画布内双击同效）";
    fb.onclick = fit; bar.appendChild(fb);

    modeSel = sel([["persp", "透视"], ["ortho", "正交"]], mode, function (v) { setMode(v); }, "投影类型");
    bar.appendChild(modeSel);
    var sep = document.createElement("span"); sep.className = "tb-sep"; bar.appendChild(sep);

    function toggle(text, on, cb, title) {
      var l = document.createElement("label");
      l.className = "chk" + (on ? " on" : "");
      if (title) l.title = title;
      var cbx = document.createElement("input"); cbx.type = "checkbox"; cbx.checked = on;
      cbx.onchange = function () { l.classList.toggle("on", cbx.checked); cb(cbx.checked); };
      l.appendChild(cbx); l.appendChild(document.createTextNode(text));
      return l;
    }
    function dd(label, items) {
      var wrap = document.createElement("div"); wrap.className = "dd";
      var btn = document.createElement("button"); btn.className = "ghost dd-btn";
      var menu = document.createElement("div"); menu.className = "dd-menu";
      function refresh() {
        var on = items.filter(function (i) { return i.get(); }).map(function (i) { return i.text; });
        btn.textContent = label + "：" + (on.length ? on.join(" + ") : "全隐藏");
      }
      items.forEach(function (it) {
        var l = document.createElement("label");
        var cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = it.get();
        cb.onchange = function () { it.set(cb.checked); buildRobot(); refresh(); };
        l.appendChild(cb); l.appendChild(document.createTextNode(it.text));
        menu.appendChild(l);
      });
      btn.onclick = function (e) {
        e.stopPropagation();
        var open = menu.classList.contains("open");
        document.querySelectorAll(".dd-menu.open").forEach(function (m) { m.classList.remove("open"); });
        if (!open) menu.classList.add("open");
      };
      wrap.appendChild(btn); wrap.appendChild(menu);
      refresh();
      return wrap;
    }
    bar.appendChild(dd("关节", [
      { text: "模型", get: function () { return showJointModel; }, set: function (v) { showJointModel = v; } },
      { text: "名称", get: function () { return showNames; }, set: function (v) { showNames = v; } },
      { text: "坐标系", get: function () { return showJointAxes; }, set: function (v) { showJointAxes = v; } }
    ]));
    bar.appendChild(dd("连杆", [
      { text: "模型", get: function () { return showLinkModel; }, set: function (v) { showLinkModel = v; } },
      { text: "名称", get: function () { return showLinkNames; }, set: function (v) { showLinkNames = v; } },
      { text: "坐标系", get: function () { return showLinkAxes; }, set: function (v) { showLinkAxes = v; } }
    ]));
    bar.appendChild(dd("传感器", [
      { text: "模型", get: function () { return showSensorModel; }, set: function (v) { showSensorModel = v; } },
      { text: "名称", get: function () { return showSensorNames; }, set: function (v) { showSensorNames = v; } },
      { text: "坐标系", get: function () { return showSensorAxes; }, set: function (v) { showSensorAxes = v; } }
    ]));
    document.addEventListener("pointerdown", function (e) {
      document.querySelectorAll(".dd").forEach(function (d) {
        if (!d.contains(e.target)) { var m = d.querySelector(".dd-menu"); if (m) m.classList.remove("open"); }
      });
    });

    var st = document.createElement("div"); st.id = "v3dStats"; st.className = "v3d-stats";
    container.appendChild(st);
  }

  function rebuildDevSel() {
    var old = document.getElementById("v3dBaseImu");
    if (!old) return;
    var s = document.createElement("select");
    s.id = "v3dBaseImu"; s.title = old.title;
    imuList().forEach(function (x) {
      var op = document.createElement("option"); op.value = x.id; op.textContent = "输入设备：#" + x.id + " " + x.name;
      if ((cfg().baseImuId || "base") === x.id) op.selected = true;
      s.appendChild(op);
    });
    s.disabled = baseSource() !== "input";
    s.onchange = function () {
      APP.store.cfg.robot.baseImuId = s.value; APP.store.save(); warnShown = false; applyBase(); APP.ui.renderSidebar();
    };
    old.parentNode.replaceChild(s, old);
  }

  V.init = function () {
    container = document.getElementById("v3d");
    canvas = document.getElementById("v3dCanvas");
    if (!container || !canvas) return false;

    renderer = new T.WebGLRenderer({ canvas: canvas, antialias: true });
    renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
    renderer.toneMapping = T.NoToneMapping;

    camPersp = new T.PerspectiveCamera(45, 1, 0.01, 400);
    camOrtho = new T.OrthographicCamera(-1, 1, 1, -1, -200, 200);
    cam = camPersp;

    initScene();
    buildRobot();
    requestAnimationFrame(function () {
      resize();
      var sv = (APP.store.cfg && APP.store.cfg.view) || null;
      if (sv && sv.saved) {
        mode = (sv.mode === "ortho") ? "ortho" : "persp";
        cam = (mode === "ortho") ? camOrtho : camPersp;
        curView = sv.view || "front";
        theta = Number(sv.theta); if (!isFinite(theta)) theta = 0;
        phi = Number(sv.phi); if (!isFinite(phi)) phi = Math.PI / 2;
        radius = Number(sv.radius); if (!isFinite(radius) || radius <= 0) radius = 1.2;
        if (sv.target && sv.target.length === 3) target.set(Number(sv.target[0]) || 0, Number(sv.target[1]) || 0, Number(sv.target[2]) || 0);
        applyCamera();
      } else {
        setView("front");   /* 默认侧视：与构型画布视角一致 */
        fit();
      }
      syncViewUI();
    });

    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerUp);
    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("dblclick", function () { fit(); });
    canvas.addEventListener("contextmenu", function (e) { e.preventDefault(); });

    if (window.ResizeObserver) new ResizeObserver(resize).observe(container);
    window.addEventListener("resize", resize);

    buildBar();
    APP.bus.on("motors-changed", function () { buildRobot(); refreshBaseShow(); });
    APP.bus.on("motor-cfg-changed", refreshHighlight);

    started = true;
    requestAnimationFrame(frame);
    APP.log.ok("三维视图就绪：" + jointNodes().length + " 个关节（左键空白拖平移 / 点关节选中 / 中键旋转 / 右键平移 / 滚轮缩放 / 双击适应）");
    return true;
  };

  V.screenOf = function (jid) {
    var g = nodes_[jid];
    if (!g || !canvas) return null;
    var p = new T.Vector3(); g.getWorldPosition(p); p.project(cam);
    var r = canvas.getBoundingClientRect();
    return { x: r.left + (p.x + 1) / 2 * r.width, y: r.top + (1 - p.y) / 2 * r.height };
  };
  V.jointFrames = function () {
    var out = {};
    Object.keys(nodes_).forEach(function (id) {
      var q = nodes_[id].getWorldQuaternion(new T.Quaternion());
      var x = new T.Vector3(1, 0, 0).applyQuaternion(q);
      var z = new T.Vector3(0, 0, 1).applyQuaternion(q);
      var p = new T.Vector3(); nodes_[id].getWorldPosition(p);
      out[id] = { x: [+x.x.toFixed(3), +x.y.toFixed(3), +x.z.toFixed(3)],
                  z: [+z.x.toFixed(3), +z.y.toFixed(3), +z.z.toFixed(3)],
                  p: [+p.x.toFixed(3), +p.y.toFixed(3), +p.z.toFixed(3)] };
    });
    return out;
  };
  V.refresh = function () { buildRobot(); refreshBaseShow(); };
  V.refreshBaseShow = refreshBaseShow;
  V.baseState = baseState;
  V.baseMountZero = baseMountZero;
  V.axesToRpy = axesToRpy;
  V.rpyToAxes = rpyToAxes;
  V.crossAxis = crossAxis;
  V.colors = function () {
    var out = { joint: [], link: [], sensor: [] };
    if (!root) return out;
    root.traverse(function (o) {
      if (!o.material || !o.material.color) return;
      var id = o.userData && (o.userData.nodeId || "");
      var n = id ? nodeById(String(id).split(":")[0]) : null;
      if (!n) return;
      var hex = "#" + o.material.color.getHexString();
      if (n.type === "joint") out.joint.push([id, hex]);
      else if (n.type === "sensor") out.sensor.push([id, hex]);
      else out.link.push([id, hex]);
    });
    return out;
  };
  V.fit = fit;
  V.setView = setView;
  V.setMode = setMode;
  V.state = function () {
    if (!renderer || !cam) return { ok: false, joints: 0, tip: [0, 0, 0], camera: [0, 0, 0], target: [0, 0, 0], radius: 0 };
    var tip = tipWorld();
    return {
      ok: !!renderer, fps: fps, joints: jointNodes().length, mode: mode, base: baseSource(),
      baseImu: cfg().baseImuId || "base", names: showNames, jointAxes: showJointAxes,
      names: showNames, jointAxes: showJointAxes, sensorNames: showSensorNames, sensorAxes: showSensorAxes,
      jointModel: showJointModel, linkModel: showLinkModel, sensorModel: showSensorModel,
      linkNames: showLinkNames, linkAxes: showLinkAxes,
      linkAxesCount: (function () { var n = 0; if (root) root.traverse(function (o) { if (o.userData && o.userData.linkAxes) n++; }); return n; })(),
      counts: JSON.parse(JSON.stringify(builtCount)),
      labels: (function () { var n = 0; if (root) root.traverse(function (o) { if (o.isSprite) n++; }); return n; })(),
      sensorAxesCount: (function () { var n = 0; if (root) root.traverse(function (o) { if (o.userData && o.userData.sensorAxes) n++; }); return n; })(),
      appearance: ap(),
      camera: [cam.position.x, cam.position.y, cam.position.z],
      target: [target.x, target.y, target.z], radius: radius,
      tip: [tip.x, tip.y, tip.z],
      drawCalls: renderer ? renderer.info.render.calls : 0,
      selected: selectedNodeId(), picked: pickedJoint
    };
  };

  /* 自检用：取某个连杆/传感器模型的整体位姿（holder 的局部平移 + 世界位姿） */
  V.viewState = function () {
    return { mode: mode, view: curView, theta: theta, phi: phi, radius: radius, target: [target.x, target.y, target.z], saved: !!(APP.store.cfg.view && APP.store.cfg.view.saved) };
  };

  V.debugNode = function (id) {
    var m = meshes[id];
    if (!m || !m.parent) return null;
    var wp = new T.Vector3(); m.parent.getWorldPosition(wp);
    var wq = new T.Quaternion(); m.parent.getWorldQuaternion(wq);
    return { local: [m.parent.position.x, m.parent.position.y, m.parent.position.z], world: [wp.x, wp.y, wp.z], quat: [wq.x, wq.y, wq.z, wq.w], meshPos: [m.position.x, m.position.y, m.position.z] };
  };
})(window.APP);
