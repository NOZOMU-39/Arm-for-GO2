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
    APP.ui.init();
    log.info("界面启动：DEMO 版（虚拟数据）· 电机 " + APP.mock.motors.length + " 台 · IMU " + (cfg.imus || []).length + " 台");
    log.info("设计边界：界面只经一条 TCP 与 Jetson 控制/显示；电机 CAN 与 IMU 串口在 Jetson 上全速运行，互不抢占。");
    log.info("提示：左侧各分区可折叠，面板之间可拖拽分隔条；顶栏可切换虚拟/真机、一键失能、回默认位置、导入导出配置。");

    /* 低频心跳，证明总线在跑（不刷屏） */
    setInterval(function () {
      var on = APP.mock.motors.filter(function (m) { return m.online; }).length;
      log.tx("心跳：在线 " + on + "/" + APP.mock.motors.length + " 台，总线 " + APP.mock.framesPerSec + " 帧/秒，界面 " + APP.store.cfg.rates.uiPushHz + " Hz");
    }, 15000);

    bus.on("motor-cfg-changed", function () { APP.ui.renderSidebar(); });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})(window.APP);