# 输入映射同步服务

给交互界面与 Jetson 手柄执行程序搭桥用的小服务：界面改完键位，把映射 JSON 推到这里落盘，Jetson 上读手柄的程序从同一份文件取配置。界面关掉、Windows 关机都不影响手柄执行程序继续用最后一次同步的配置。

## 怎么启动

板上已由 `input-map-sync.service` 常驻（unit 在 `Jetson_Orin_NX/deploy/`）：

```bash
sudo systemctl status input-map-sync
sudo systemctl restart input-map-sync
journalctl -u input-map-sync -n 50
```

手动调试也可以在 Jetson 上直接跑：

```
python3 server.py
```

默认监听 `0.0.0.0:8899`，默认保存到 `~/.config/armgo2/input-map.json`。要换端口或换文件位置，用环境变量：

```
PORT=8899 ARMG02_INPUT_MAP=/home/nvidia/armgo2/input-map.json python3 server.py
```

只用 Python 标准库，不需要装依赖。

## 界面那边怎么用

同步端口默认 `8899`；界面在真机桥模式下从 `hello` 消息自动取 Jetson 主机名，改完键位直接 POST 到 `http://<Jetson>:8899/api/input-map`，不用手填地址。每次改绑定、恢复默认、导入映射都会自动推一次；状态行会写清楚成功还是失败。

接收器插 Jetson 时，界面仍能通过 `/arm/gamepad_raw` 收到原始按键/轴并做按键绑定；绑定结果走同一同步接口落盘，`gamepad_node` 检测到文件 mtime 变化会自动重载。

## 接口

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | /api/health | 健康检查，返回保存路径与是否已有配置 |
| GET | /api/input-map | 取回当前保存的映射 |
| GET | /api/imu-files?session=<会话名> | 列出 `~/imu_data/<会话名>` 下的文件与大小 |
| GET | /api/imu-file?session=<会话名>&file=<文件名> | 流式下载一个 IMU 原始文件 |
| POST | /api/imu-delete | 删除一个已结束的 IMU 会话目录；录制中的会话拒绝 |
| POST | /api/input-map | 写入映射，校验 schema=armgo2.input-map.v1，原子替换文件 |
| GET | /api/gamepad-ctl | 读取界面→手柄的控制状态（急停/失能请求） |
| POST | /api/gamepad-ctl | 写入界面→手柄控制状态；body 例 `{"estop":true}` 或 `{"stopDisable":true}` |

跨域已放开（`Access-Control-Allow-Origin: *`），界面用 `file://` 直接打开也能推。

`/api/gamepad-ctl` 落盘 `~/.config/armgo2/gamepad-ctl.json`，`gamepad_node.py` 每 0.5 s 检查 mtime；界面急停按钮写 `estop`，停止(失能)写 `stopDisable`。手柄本地按钮的状态也会写回同一文件，所以界面和手柄两端看到的是同一份安全状态。

## 文件内容

与界面导出的 `armgo2-input-map.json` 同一份结构：

```json
{
  "schema": "armgo2.input-map.v1",
  "jog": { "stepDeg": 0.5, "rateHz": 30, "fastMul": 5 },
  "gamepad": { "enabled": true, "deadzone": 0.15 },
  "keyboard": { "enabled": true },
  "mouse": { "enabled": true },
  "map": { "keyboard": {}, "gamepad": {}, "mouse": {} }
}
```

每次写入会补一个 `savedAt`（本地时间带时区），方便确认拿到的是哪一版。
