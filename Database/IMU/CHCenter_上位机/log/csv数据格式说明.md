# CHCenter CSV 数据格式说明

---

## 1. 文件结构

CSV 由设备实时上报的“数据帧”逐行追加而成。**一个录制文件可能同时包含多种类型的帧**
（如 HI91、HI83、HI81、CAN/J1939、NMEA），它们按到达顺序交错排列。

- 每行前三列固定为：`session_id, node_id, type`
  - `session_id`：本次连接会话的唯一标识
  - `node_id`：节点（源）地址。仅 CAN/J1939 帧有值；HiPNUC 串口二进制帧（HI81/HI83/HI91）此列为空
  - `type`：帧类型，如 `HI91`、`HI83`、`HI81`、`CAN:0x...`、`GGA`、`RMC`、`SXT` 等
- 前三列之后，是该帧类型特有的数据字段。
- 每当出现一种新的帧类型（或新的字段组合），会先写入一行**表头**（列名），随后写入该类型的数据行。
  因此同一个 CSV 文件中可能存在**多行表头**。
- 用电子表格软件打开时，建议先按 `type` 列筛选，再分析同类数据。

### 数值格式

- 数值最多保留 **10 位有效数字**。
- `utc` 列以可读字符串写出：`yyMMdd-hhmmss.zzz`（UTC 时区，毫秒精度），而非原始秒数。

### 帧类型说明

- `HI91` / `HI90`：IMU/姿态固定格式帧，字段固定。
- `HI83`：INS 组合导航帧，字段由设备输出配置（位图）决定，**实际列会随设备配置增减**。
- `HI81`：INS 组合导航固定格式帧，字段固定。
- `CAN:0x...`：CAN / J1939 帧，复用下文同名字段；`node_id` 列为源地址。
- `GGA` / `RMC` / `SXT` / `GPGSV` 等：NMEA 语句，见“§9 NMEA 专有字段”。

---

## 2. 通用字段

- `pc_counter`：上位机侧该帧类型的接收计数（每收到一帧 +1），可用于检查丢帧
- `main_status`：主状态字（系统状态位）
- `ins_status`：组合导航状态字
- `node_id`：设备节点 ID（HI83 字段，区别于行首固定的 `node_id` 列）

---

## 3. 时间

- `sys_time`：设备系统时间（自设备启动以来计时），单位 s
- `utc`：设备 UTC 时间（字符串格式见 §1）
- `gps_wn`：GPS 周
- `gps_tow`：GPS 周内秒，单位 s

---

## 4. IMU 传感器

### 加速度，单位：G（1G = 9.8 m/s²）

- `acc_x` / `acc_y` / `acc_z`：X/Y/Z 轴加速度
- `acc_norm`：加速度矢量幅值

### 角速率，单位：deg/s（1 rad/s = 57.3 deg/s）

- `gyr_x` / `gyr_y` / `gyr_z`：绕 X/Y/Z 轴角速率
- `gyr_norm`：角速率矢量幅值

### 磁场，单位：uT

- `mag_x` / `mag_y` / `mag_z`：X/Y/Z 轴磁场强度
- `mag_norm`：磁场矢量幅值

### 其他

- `temperature`：设备内部温度，单位 °C
- `pressure`：大气压力，单位 Pa

---

## 5. 姿态

### 欧拉角，单位：deg

- `roll`：横滚角
- `pitch`：俯仰角
- `imu_yaw`：IMU 航向角（-180~180，逆时针为正）
- `ins_yaw`：INS（组合导航）航向角（0~360，顺时针为正）

### 四元数，单位：无

- `quat_w` / `quat_x` / `quat_y` / `quat_z`：四元数 W/X/Y/Z 分量

### 倾角，单位：deg

- `incli_x` / `incli_y` / `incli_z`：绕 X/Y/Z 轴倾角

---

## 6. 船舶运动

### 升沉/纵荡/横荡，单位：m

- `heave`：垂直位移（上/下）
- `surge`：纵向位移（前/后）
- `sway`：横向位移（左/右）

### 升沉/纵荡/横荡频率，单位：Hz

- `heave_frq`：升沉频率
- `surge_frq`：纵荡频率
- `sway_frq`：横荡频率

---

## 7. 导航（INS 组合导航输出）

### 位置

- `ins_lat`：INS 纬度，单位 deg
- `ins_lon`：INS 经度，单位 deg
- `ins_msl`：INS 海拔高度（平均海平面 MSL 以上），单位 m
- `undulation`：大地水准面差距（椭球高与海拔高之差），单位 m

### 速度（ENU），单位：m/s

- `ins_vel_e` / `ins_vel_n` / `ins_vel_u`：东/北/天向速度

### 加速度（ENU），单位：m/s²

- `acc_e` / `acc_n` / `acc_u`：重力补偿后东/北/天向加速度

### 里程计，单位：m/s

- `od_vel`：里程计速度

---

## 8. GNSS

### 解算质量与精度

- `solq_pos`：GNSS 位置解状态（定位类型）
- `solq_heading`：GNSS 航向解状态（定位类型）
- `nv`：参与定位的卫星数
- `nv_heading`：参与定向的卫星数
- `pdop`：位置精度因子
- `hdop`：水平精度因子
- `diff_age`：差分龄期，单位 s

## 10. NMEA 专有字段

- `rmc_mode`：RMC 定位模式
- `ground_speed`：对地速度，单位 m/s
- `course_over_ground`：对地航向，单位 deg
- `speed_yaw`：SXT 速度方向（航向），单位 deg
- `<星座><两位编号>_snr`：GSV 单星信噪比，单位 dB-Hz。前缀字母表示星座：
  `G`=GPS，`R`=GLONASS，`E`=Galileo，`C`=BeiDou，`Q`=QZSS（例：`G05_snr`）
