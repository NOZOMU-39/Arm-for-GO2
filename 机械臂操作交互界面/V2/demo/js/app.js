/* app.js — 启动装配 */
(function (APP) {
  "use strict";
  var U = APP.util, log = APP.log, bus = APP.bus;

  function boot() {
    window.onerror = function (msg, src, line) {
      var A = window.APP;
      A.log.error("脚本错误：" + msg + " @" + (src || "").split("/").pop() + ":" + line);
    };
    var cfg = APP.ready();
    /* 2026-11-27：只在"正常版本升级"后落盘。场景树丢失被重建（rebuilt）时绝不自动保存 ——
       否则一次读不到就会用默认模型永久覆盖用户模型（11-25、11-27 各一次）。 */
    if (APP.scene && APP.scene.init) {
      var sceneAction = APP.scene.init();
      if (sceneAction === "upgraded") APP.store.save();
    }
    APP.ui.init();
    if (APP.input && APP.input.init) APP.input.init();
    if (APP.view3d && APP.view3d.init) APP.view3d.init();
    var realLaunch = (typeof URLSearchParams !== "undefined") && new URLSearchParams(location.search).get("real") === "1";
    log.info("界面启动：机械臂操作交互界面（" + (realLaunch ? "真机固定" : "虚拟数据") + "）· 电机 " + APP.mock.motors.length + " 台 · IMU " + (cfg.imus || []).length + " 台");
    log.info("设计边界：界面只经一条 TCP 与 Jetson 控制/显示；电机 CAN 与 IMU 串口在 Jetson 上全速运行，互不抢占。急停保持中会拦截一切运动指令。");
    log.info("布局：每个面板右上角可折叠，面板之间可拖分隔条，双击分隔条恢复默认；顶栏左上角是文件操作，右上角是运动安全。");
    /* 版本标记：file:// 下 Edge 会缓存 js，用户重开界面后应能在日志里看到这一行 */
    log.info("前端版本 20261127a：启动不再无条件写盘、场景树重建先备份并告警、徽标按数据年龄分档");

    /* 2026-11-25：会话列表走 HTTP（不限条数），每 5 秒拉一次。
       不依赖遥测帧里那份最多 8 条的列表——列表多长都不会撑爆帧。 */
    setInterval(function () {
      var m = APP.mock;
      if (m && typeof m.refreshSessions === "function") m.refreshSessions();
      /* 回收站也顺带刷新：删除/恢复后在别的窗口或另一处动过时能自愈 */
      if (m && typeof m.listTrash === "function") m.listTrash();
    }, 5000);

    /* 低频心跳，证明总线在跑（不刷屏） */
    setInterval(function () {
      if (APP.real && APP.real.active) {
        /* 真机模式：不再拿模拟总线的心跳冒充“在线 4/4”（2026-11-19 只读回归发现）。 */
        if (!APP.real.link) {
          log.warn("真机遥测未连接：界面上的在线状态/曲线不是实时值；等待浏览器自动重连，或重开界面。");
        } else {
          var age = APP.real.lastTelemetryMs ? ((Date.now() - APP.real.lastTelemetryMs) / 1000).toFixed(1) : "—";
          log.tx("真机遥测心跳：已连接，数据年龄 " + age + " s");
        }
        return;
      }
      var on = APP.mock.motors.filter(function (m) { return m.online; }).length;
      log.tx("心跳：在线 " + on + "/" + APP.mock.motors.length + " 台，总线 " + APP.mock.framesPerSec + " 帧/秒，界面 " + APP.store.cfg.rates.uiPushMs + " ms");
    }, 15000);

    bus.on("motor-cfg-changed", function () { APP.ui.renderSidebar(); });
  }

  function safeBoot() {
    try { boot(); }
    catch (e) {
      APP.log.error("启动失败：" + (e && e.message || e) + (e && e.stack ? " | " + String(e.stack).split("\n").slice(0, 4).join(" / ") : ""));
      try { console.error(e); } catch (x) {}
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", safeBoot);
  else safeBoot();
})(window.APP);