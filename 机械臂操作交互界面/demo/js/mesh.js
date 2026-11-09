/* mesh.js — 连杆模型导入（STL / OBJ → THREE.BufferGeometry）
 * 只在内存里保存（键 = 场景节点 id）。刷新后模型不丢文件名，但几何需要重新导入；
 * 后续接 Jetson/本地文件系统后改成写盘 + 自动重载。
 */
(function (APP) {
  "use strict";
  var store = {};
  var names = {};
  var M = APP.mesh = {
    names: names,
    has: function (id) { return !!store[id]; },
    get: function (id) { return store[id] || null; },
    put: function (id, geo, name) { store[id] = geo; if (name) names[id] = name; },
    clear: function (id) { delete store[id]; delete names[id]; }
  };

  function geomFrom(positions) {
    var g = new window.THREE.BufferGeometry();
    g.setAttribute("position", new window.THREE.Float32BufferAttribute(positions, 3));
    g.computeVertexNormals();
    g.computeBoundingBox();
    g.computeBoundingSphere();
    return g;
  }

  function parseBinaryStl(buf) {
    var dv = new DataView(buf);
    var n = dv.getUint32(80, true);
    if (n === 0 || 84 + n * 50 > buf.byteLength) return null;
    var pos = new Float32Array(n * 9);
    var off = 84;
    for (var i = 0; i < n; i++) {
      off += 12; /* 跳过法向，读取时重算 */
      for (var k = 0; k < 9; k++) { pos[i * 9 + k] = dv.getFloat32(off, true); off += 4; }
      off += 2;
    }
    return geomFrom(pos);
  }

  function parseAsciiStl(text) {
    var re = /vertex\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)/g;
    var vals = [], m;
    while ((m = re.exec(text))) { vals.push(parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3])); }
    if (vals.length < 9 || vals.length % 9 !== 0) return null;
    return geomFrom(new Float32Array(vals));
  }

  function parseObj(text) {
    var verts = [], pos = [];
    var lines = text.split(/\r?\n/);
    for (var i = 0; i < lines.length; i++) {
      var ln = lines[i].trim();
      if (ln.indexOf("v ") === 0) {
        var a = ln.split(/\s+/);
        verts.push([parseFloat(a[1]), parseFloat(a[2]), parseFloat(a[3])]);
      } else if (ln.indexOf("f ") === 0) {
        var f = ln.split(/\s+/).slice(1).map(function (t) { return parseInt(t.split("/")[0], 10); });
        for (var k = 1; k + 1 < f.length; k++) {
          [f[0], f[k], f[k + 1]].forEach(function (idx) {
            var v = verts[idx - 1]; if (!v) return;
            pos.push(v[0], v[1], v[2]);
          });
        }
      }
    }
    if (!pos.length) return null;
    return geomFrom(new Float32Array(pos));
  }

  /* 返回 {ok:true, count} 或 {ok:false, error} */
  M.load = function (id, file, cb) {
    var rd = new FileReader();
    var lower = (file.name || "").toLowerCase();
    rd.onload = function () {
      try {
        var geo;
        if (lower.slice(-4) === ".stl") {
          geo = parseBinaryStl(rd.result);
          if (!geo) geo = parseAsciiStl(new TextDecoder("utf-8").decode(rd.result));
        } else if (lower.slice(-4) === ".obj") {
          geo = parseObj(new TextDecoder("utf-8").decode(rd.result));
        }
        if (!geo) { cb({ ok: false, error: "无法解析（支持 .stl / .obj）" }); return; }
        M.put(id, geo, file.name);
        var bb = geo.boundingBox || (geo.computeBoundingBox(), geo.boundingBox);
        var ctr = [0, 0, 0], size = [0, 0, 0];
        if (bb) { ctr = [(bb.min.x + bb.max.x) / 2, (bb.min.y + bb.max.y) / 2, (bb.min.z + bb.max.z) / 2]; size = [bb.max.x - bb.min.x, bb.max.y - bb.min.y, bb.max.z - bb.min.z]; }
        cb({ ok: true, count: geo.attributes.position.count / 3, name: file.name, center: ctr, size: size });
      } catch (e) { cb({ ok: false, error: e.message }); }
    };
    rd.onerror = function () { cb({ ok: false, error: "读取文件失败" }); };
    rd.readAsArrayBuffer(file);
  };
})(window.APP);
