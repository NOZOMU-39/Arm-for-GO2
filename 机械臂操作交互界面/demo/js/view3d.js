/* view3d.js — 三维主视图（P3 A 档：能看能动）
 * 约定：世界系 Z 朝上；连杆沿各自局部 +Z 延伸；关节绕配置里的 axis 向量旋转。
 * 视角操作沿用 SolidWorks 习惯：中键拖=旋转，Ctrl/Shift+中键拖=平移，右键拖=平移，滚轮=缩放，双击=适应。
 * 只做显示与预演，不下发任何指令。
 */
(function (APP) {
  "use strict";
  var V = APP.view3d = {};
  var T = window.THREE;
  if (!T) { APP.log.error("three.js 未加载：三维视图不可用"); return; }

  var DEG = Math.PI / 180;
  var renderer, scene, camPersp, camOrtho, cam, mode = "persp";
  var root = null, baseGroup = null, nodes = {}, meshes = {};
  var container, canvas;
  var target = new T.Vector3(0, 0, 0.45), radius = 3.0, theta = -Math.PI / 2, phi = Math.PI / 2.6;
  var drag = null, moved = false, lastX = 0, lastY = 0;
  var frames = 0, fps = 0, fpsT = performance.now(), lastStats = 0;
  var raycaster = new T.Raycaster(), ndc = new T.Vector2();
  var showAxes = false, started = false, warnShown = false;

  function cfg() { return (APP.store.cfg && APP.store.cfg.robot) || {}; }
  function joints() { return cfg().joints || []; }
  function baseSource() {
    var r = cfg();
    var s = r.baseSource || r.baseMode || "fixed";
    return s === "imu" ? "input" : s;
  }

  /* ---------- 场景 ---------- */
  function initScene() {
    scene = new T.Scene();
    scene.background = new T.Color(0x0d1117);

    var hemi = new T.HemisphereLight(0xbfd4ea, 0x1a2028, 1.0); scene.add(hemi);
    var d1 = new T.DirectionalLight(0xffffff, 1.1); d1.position.set(2.5, -3, 4); scene.add(d1);
    var d2 = new T.DirectionalLight(0x88aaff, 0.5); d2.position.set(-3, 2, 1.5); scene.add(d2);

    var grid = new T.GridHelper(6, 60, 0x2a3642, 0x1b242e);
    grid.rotation.x = Math.PI / 2; scene.add(grid);

    var wAxes = new T.AxesHelper(0.6); scene.add(wAxes);

    baseGroup = new T.Group(); scene.add(baseGroup);
  }

  function makeMat(color) {
    return new T.MeshStandardMaterial({ color: color, metalness: 0.25, roughness: 0.65 });
  }

  function buildRobot() {
    if (root) { baseGroup.remove(root); root = null; }
    nodes = {}; meshes = {};
    root = new T.Group(); baseGroup.add(root);

    var list = joints();
    var byId = {};
    list.forEach(function (j) { byId[j.id] = j; });

    function axisVec(j) {
      var a = j.axis || [0, 0, 1];
      var v = new T.Vector3(a[0] || 0, a[1] || 0, a[2] || 0);
      if (v.length() < 1e-6) v.set(0, 0, 1);
      return v.normalize();
    }

    function addOne(j, parentGroup, offsetZ) {
      var g = new T.Group();
      g.position.set(0, 0, offsetZ || 0);
      g.userData.jointId = j.id;
      parentGroup.add(g);
      nodes[j.id] = g;

      var len = Number(j.len) || 0.2;
      var sh = j.shape || {};
      var r = Number(sh.r) || Math.min(Number(sh.w) || 0.08, Number(sh.h) || 0.08) / 2 || 0.04;

      var mat = makeMat(j.id === selectedJointId() ? 0x2d7dd2 : 0x46596c);
      var link, geo;
      if (sh.type === "box") {
        geo = new T.BoxGeometry(Number(sh.w) || r * 2, Number(sh.h) || r * 2, len);
        link = new T.Mesh(geo, mat);
        link.position.z = len / 2;
      } else {
        geo = new T.CylinderGeometry(r, r, len, 20);
        link = new T.Mesh(geo, mat);
        link.rotation.x = Math.PI / 2;
        link.position.z = len / 2;
      }
      link.userData.jointId = j.id;
      g.add(link);
      meshes[j.id] = link;

      var hub = new T.Mesh(new T.BoxGeometry(r * 2.4, r * 2.4, Math.min(0.07, len * 0.4)), makeMat(0x2b3a4a));
      hub.userData.jointId = j.id;
      g.add(hub);
      meshes[j.id + ":hub"] = hub;

      if (showAxes) {
        var ax = new T.AxesHelper(Math.max(0.12, r * 3));
        ax.userData.jointId = j.id;
        g.add(ax);
      }

      var kids = list.filter(function (c) { return (c.parent || "") === j.id; });
      if (!kids.length) {
        var tip = new T.Mesh(new T.ConeGeometry(r * 1.1, 0.07, 14), makeMat(0xd08a2a));
        tip.rotation.x = Math.PI / 2;
        tip.position.z = len + 0.035;
        tip.userData.jointId = j.id;
        g.add(tip);
        meshes[j.id + ":tip"] = tip;
      }
      kids.forEach(function (c) { addOne(c, g, len); });
    }

    list.filter(function (j) { return !j.parent || j.parent === "base"; }).forEach(function (j) { addOne(j, root, 0); });
    updateFK();
    return root;
  }

  function selectedJointId() {
    var sel = APP.ui && APP.ui.sel;
    if (typeof sel !== "number") return null;
    var hit = joints().filter(function (j) { return j.motorId === sel; })[0];
    return hit ? hit.id : null;
  }

  function refreshHighlight() {
    var cur = selectedJointId();
    Object.keys(meshes).forEach(function (k) {
      if (k.indexOf(":") >= 0) return;
      var m = meshes[k];
      if (!m) return;
      m.material.color.setHex(k === cur ? 0x2d7dd2 : 0x46596c);
      m.material.emissive.setHex(k === cur ? 0x123a5c : 0x000000);
    });
  }

  /* ---------- 正向运动学 ---------- */
  function motorAngle(motorId) {
    var m = APP.mock && APP.mock.find ? APP.mock.find(motorId) : null;
    return m ? m.angle() : 0;
  }

  function updateFK() {
    var list = joints();
    list.forEach(function (j) {
      var g = nodes[j.id];
      if (!g) return;
      var a = (motorAngle(j.motorId) - (Number(j.zero) || 0)) * (Number(j.dir) || 1) * DEG;
      var axis = j.axis || [0, 0, 1];
      var v = new T.Vector3(axis[0] || 0, axis[1] || 0, axis[2] || 0);
      if (v.length() < 1e-6) v.set(0, 0, 1);
      g.quaternion.setFromAxisAngle(v.normalize(), a);
    });
    applyBase();
  }

  function applyBase() {
    if (!baseGroup) return;
    var r = cfg();
    var src = baseSource();
    var e = new T.Euler(0, 0, 0, "ZYX");
    if (src === "input") {
      var id = r.baseImuId || "base";
      var im = (APP.mock.imus || []).filter(function (x) { return x.id === id; })[0];
      if (im && !im.lost) {
        e.set(im.roll * DEG, im.pitch * DEG, im.yaw * DEG, "ZYX");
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

  /* ---------- 相机与交互 ---------- */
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
      cam.near = -100; cam.far = 100;
      cam.updateProjectionMatrix();
    }
  }

  function fit() {
    var box = new T.Box3().setFromObject(root || baseGroup);
    if (!box.isEmpty()) {
      var c = new T.Vector3(); box.getCenter(c);
      target.copy(c);
      var size = new T.Vector3(); box.getSize(size);
      radius = Math.max(size.length() * 1.1, 0.6);
    }
    applyCamera();
  }

  var VIEWS = {
    front: [0, -1, 0], back: [0, 1, 0], left: [-1, 0, 0], right: [1, 0, 0],
    top: [0, 0, 1], iso: [1, -1, 0.75]
  };

  function setView(name) {
    var d = VIEWS[name] || VIEWS.iso;
    var v = new T.Vector3(d[0], d[1], d[2]).normalize();
    var r0 = radius;
    var p = new T.Vector3().copy(target).add(v.multiplyScalar(r0));
    var off = new T.Vector3().subVectors(p, target);
    radius = off.length();
    phi = Math.acos(Math.max(-1, Math.min(1, off.z / radius)));
    theta = Math.atan2(off.y, off.x);
    applyCamera();
  }

  function setMode(m) {
    mode = m;
    var pos = cam.position.clone();
    cam = (m === "ortho") ? camOrtho : camPersp;
    cam.position.copy(pos);
    cam.up.set(0, 0, 1);
    cam.lookAt(target);
    applyCamera();
  }

  function onPointerDown(ev) {
    if (ev.button === 0) { drag = "pick"; moved = false; lastX = ev.clientX; lastY = ev.clientY; return; }
    if (ev.button === 1 || ev.button === 2) {
      drag = (ev.ctrlKey || ev.shiftKey || ev.button === 2) ? "pan" : "rotate";
      moved = false; lastX = ev.clientX; lastY = ev.clientY;
      canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId);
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
    } else {
      var right = new T.Vector3().subVectors(cam.position, target).cross(cam.up).normalize();
      var up = new T.Vector3().crossVectors(right, new T.Vector3().subVectors(cam.position, target)).normalize();
      var k = radius * 0.0016;
      target.addScaledVector(right, -dx * k);
      target.addScaledVector(up, dy * k);
    }
    applyCamera();
  }

  function onPointerUp(ev) {
    if (drag === "pick") { if (!moved) pick(ev); drag = null; return; }
    if (drag && !moved && ev.button === 0) pick(ev);
    drag = null;
    if (canvas.releasePointerCapture) try { canvas.releasePointerCapture(ev.pointerId); } catch (e) {}
  }

  function onWheel(ev) {
    var f = Math.exp(ev.deltaY * 0.0012);
    radius = Math.max(0.15, Math.min(40, radius * f));
    applyCamera();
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
      while (o && !o.userData.jointId) o = o.parent;
      if (o && o.userData.jointId) jid = o.userData.jointId;
    }
    if (!jid) return;
    var j = joints().filter(function (x) { return x.id === jid; })[0];
    if (!j || j.motorId == null) return;
    APP.ui.sel = j.motorId; APP.ui.tab = "状态";
    APP.ui.renderSidebar(); APP.ui.renderContext();
    refreshHighlight();
    APP.log.info("三维视图选中：" + j.name + "（电机 #" + j.motorId + "）");
  }

  function onDoubleClick() { fit(); }

  /* ---------- 尺寸 ---------- */
  function resize() {
    if (!renderer || !container) return;
    var w = container.clientWidth, h = container.clientHeight;
    if (w < 2 || h < 2) return;
    renderer.setSize(w, h, false);
    camPersp.aspect = w / h; camPersp.updateProjectionMatrix();
    camOrtho.aspect = w / h; camOrtho.updateProjectionMatrix();
    applyCamera();
  }

  /* ---------- 循环 ---------- */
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

  function paintStats() {
    var el = document.getElementById("v3dStats");
    if (!el) return;
    var tip = new T.Vector3();
    var last = joints().filter(function (j) { return !joints().some(function (c) { return c.parent === j.id; }); })[0];
    if (last && meshes[last.id + ":tip"]) meshes[last.id + ":tip"].getWorldPosition(tip);
    var srcName = { fixed: "固定（世界水平）", input: "IMU 输入", manual: "手动欧拉角" }[baseSource()] || baseSource();
    el.textContent = fps + " fps · 基座 " + srcName + " · 末端 (" + tip.x.toFixed(2) + ", " + tip.y.toFixed(2) + ", " + tip.z.toFixed(2) + ") m";
  }

  /* ---------- 对外 ---------- */
  V.init = function () {
    container = document.getElementById("v3d");
    canvas = document.getElementById("v3dCanvas");
    if (!container || !canvas) return false;

    renderer = new T.WebGLRenderer({ canvas: canvas, antialias: true });
    renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));

    camPersp = new T.PerspectiveCamera(45, 1, 0.01, 200);
    camOrtho = new T.OrthographicCamera(-1, 1, 1, -1, -100, 100);
    cam = camPersp;

    initScene();
    buildRobot();
    resize();
    setView("iso");
    fit();

    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerUp);
    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("dblclick", onDoubleClick);
    canvas.addEventListener("contextmenu", function (e) { e.preventDefault(); });

    if (window.ResizeObserver) new ResizeObserver(resize).observe(container);
    window.addEventListener("resize", resize);

    buildBar();
    APP.bus.on("motors-changed", function () { buildRobot(); refreshHighlight(); });
    APP.bus.on("motor-cfg-changed", refreshHighlight);

    started = true;
    requestAnimationFrame(frame);
    APP.log.ok("三维视图就绪：代理几何 " + joints().length + " 关节（SolidWorks 式视角：中键旋转 / 右键或 Ctrl+中键平移 / 滚轮缩放 / 双击适应）");
    return true;
  };

  function buildBar() {
    var bar = document.getElementById("v3dBar");
    if (!bar) return;
    bar.innerHTML = "";

    [["front", "前"], ["back", "后"], ["left", "左"], ["right", "右"], ["top", "俯"], ["iso", "等轴"]].forEach(function (v) {
      var b = document.createElement("button");
      b.className = "ghost"; b.textContent = v[1]; b.title = v[0] + " 视图";
      b.onclick = function () { setView(v[0]); };
      bar.appendChild(b);
    });
    var fb = document.createElement("button");
    fb.className = "ghost"; fb.textContent = "适应"; fb.title = "缩放到合适大小（双击画布同效）";
    fb.onclick = fit; bar.appendChild(fb);

    var sep = document.createElement("span"); sep.className = "tb-sep"; bar.appendChild(sep);

    var ms = document.createElement("select");
    [["persp", "透视"], ["ortho", "正交"]].forEach(function (o) {
      var op = document.createElement("option"); op.value = o[0]; op.textContent = o[1]; if (mode === o[0]) op.selected = true; ms.appendChild(op);
    });
    ms.onchange = function () { setMode(ms.value); };
    bar.appendChild(ms);

    var bs = document.createElement("select");
    [["fixed", "基座输入：固定（世界水平）"], ["input", "基座输入：IMU（base）"], ["manual", "基座输入：手动欧拉角"]].forEach(function (o) {
      var op = document.createElement("option"); op.value = o[0]; op.textContent = o[1];
      if (baseSource() === o[0]) op.selected = true; bs.appendChild(op);
    });
    bs.onchange = function () {
      var r = APP.store.cfg.robot;
      r.baseSource = bs.value;
      if (bs.value === "input") r.baseImuId = r.baseImuId || "base";
      APP.store.save();
      APP.log.info("基座姿态输入：" + bs.options[bs.selectedIndex].text);
      warnShown = false;
      applyBase();
    };
    bar.appendChild(bs);

    var ax = document.createElement("label");
    ax.className = "chk on";
    var cb = document.createElement("input"); cb.type = "checkbox";
    cb.onchange = function () { showAxes = cb.checked; buildRobot(); refreshHighlight(); };
    ax.appendChild(cb); ax.appendChild(document.createTextNode("局部轴"));
    bar.appendChild(ax);

    var st = document.createElement("div"); st.id = "v3dStats"; st.className = "v3d-stats";
    container.appendChild(st);
  }

  V.screenOf = function (jid) {
    var g = nodes[jid];
    if (!g || !canvas) return null;
    var p = new T.Vector3(); g.getWorldPosition(p); p.project(cam);
    var r = canvas.getBoundingClientRect();
    return { x: r.left + (p.x + 1) / 2 * r.width, y: r.top + (1 - p.y) / 2 * r.height };
  };
  V.refresh = function () { buildRobot(); refreshHighlight(); };
  V.fit = fit;
  V.setView = setView;
  V.setMode = setMode;
  V.state = function () {
    var tip = new T.Vector3();
    var last = joints().filter(function (j) { return !joints().some(function (c) { return c.parent === j.id; }); })[0];
    if (last && meshes[last.id + ":tip"]) meshes[last.id + ":tip"].getWorldPosition(tip);
    return {
      ok: !!renderer, fps: fps, joints: joints().length, mode: mode,
      base: baseSource(), camera: [cam.position.x, cam.position.y, cam.position.z],
      target: [target.x, target.y, target.z], radius: radius,
      tip: [tip.x, tip.y, tip.z],
      drawCalls: renderer ? renderer.info.render.calls : 0
    };
  };
})(window.APP);
