# IMU 断线：无网络现场处置单

> 适用：靶场/外场，**没有网络、无法远程登录**，只有 Jetson 本体（HDMI 键鼠或直接看界面）。
> 症状：界面 IMU 数值冻结；或录制结束后 `imu/…/base.bin`、`muzzle.bin` 是 0 字节。
> 根因（2026-11-17 查实）：CH340 端点假死——USB 枚举正常、`open()` 成功、内核无报错，就是不回数据；**重开 tty 无效**，只有 USB 端口复位能解开。

## 一、30 秒判断（只做一件事）

在 Jetson 本地终端执行：

```bash
source ~/ROS2/arm_ws/install/setup.bash
IMU=~/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_ctl
$IMU status | head -6
```

- **frames 在涨**（隔着 5 秒看两次，数字变大）→ IMU 没死，不要动它，回到采集。
- **frames 不动 / idle_s 很大 / reconnects 在涨** → 判定 CH340 假死，走第二节。
- 节点名字变了（`ttyUSB2/3` 或 `ttyUSB0/1`）不重要，daemon 按 UUID 认设备。

## 二、恢复（按顺序，做到“frames 在涨”就停）

```bash
# ① 复位 CH340 所在 USB 端口（等价于把那个口重新上电枚举）
sudo python3 ~/imu_probe/baseline/ch340_recover.py
#   期望输出最后一行：RESULT: OK，可用口 2 个 ['/dev/ttyUSB2', '/dev/ttyUSB3']

# ② 重启采集服务
sudo systemctl restart imu-daemon
sleep 5
$IMU status | head -6        # 期望两路 streaming、frames 在涨、reconnects=0

# ③ 若当时正在录制：先停再起（旧的那段保留，缺口如实记录）
$IMU record stop
$IMU record start --tag 现场重录
```

**如果 ① 之后 frames 仍不动**：

1. 把两个 CH340 从 HUB 上拔下，等 3 秒，插回**原来的口**；
2. 再执行 ②；
3. 仍不动 → 换一个 HUB 口（避开与手柄同一个 4 口 HUB），重复 ②；
4. 最后手段：重启 Jetson（`sudo reboot`），开机后先看 `$IMU status` 再开实验。

## 三、不要做的事

- **不要反复 `imu_ctl rescan`**：它只是重开 tty，对端点假死无效，只会刷满日志、浪费现场时间。
- **不要拔插正在录制的那一路**：录制会断在文件中间，事后对不齐；先 `record stop`。
- **不要只看界面**：界面只显示有没有数，判断要以 `imu_ctl status` 的 `frames` 是否在涨为准。

## 四、已内置的自动恢复（2026-11-17 补丁起）

`imu-daemon` 在「连续 2 次重连后仍无帧」时会**自动复位该 USB 端口**（约 7 秒触发），并在日志写：

```
WARN 设备 … 3.4 s 无新帧：开始自动重连（按 UUID 找回）
已复位 USB 端口 1-3.2.3（/dev/bus/usb/001/012），等待重新枚举
设备已重连（第 N 次）…
```

所以现场第一步变成：**先等 15 秒**，再跑第一节的判断；仍不动才做第二节的手工复位。
关闭自动复位（回滚）：`~/.config/imu/daemon.json` 里写 `{"auto_usb_reset": false}` 后重启 daemon。

## 五、事后记录

在当次 session 目录旁边写一行 `notes.txt`：断线时刻、`imu_ctl status` 的快照、做了哪一步恢复、恢复后 frames 是否连续。**缺口时长要如实写**，后处理按真实时间戳做非均匀采样，不要插值补齐。
