# imu_core — IMU 核心层（与厂家无关）

> 一句话：**换 IMU 厂家时，只换驱动包，这一包一行不用改。** 接口都在代码 docstring 里。

## 它管什么

| 模块 | 作用 |
|---|---|
| `identity` | 设备身份：UUID（强）/ USB 端口（弱）/ 未知；弱身份会告警 |
| `roster` | 花名册：UUID → 岗位（muzzle 枪口端 / base 基座端 / unassigned），JSON 文件 |
| `registry` | 枚举 `/dev/ttyUSB*`、查 USB 物理口、批量派岗（含重复岗位告警） |
| `discriminator` | 现场核验：两台都认不出时，按角速度 RMS 判「谁在动」→ 谁是末端 |
| `quality` | 状态位解码（饱和 bit5/bit6、静止 bit9）+ 滚动窗口统计 |
| `types` | 统一样本 `ImuSample`（字段名与单位统一，语义不抽象） |
| `driver` | 驱动抽象基类：问名字 / 要数据 / 按需求配置 |
| `record` | 录制格式 `imu-record-v1`：64 B 定长记录、原子写 meta、校验 |
| `ring` | 内存环形缓冲（默认 60 s，约 7 MB） |
| `quota` | 配额：超限按创建时间删最老，keep 与录制中的不删 |
| `exporter` | 导出 CSV / JSONL，`verify()` 自检 |
| `sync` | 双路时差：`cross_lag()` 互相关 + `--scan` 扫最佳窗口 + 钟差斜率 |

## 三条铁律

1. **时间戳只有一个基准**：接收端 `CLOCK_MONOTONIC`（`t_rx_ns`）。帧内 `system_time` 是 u32 毫秒、24 h 回绕，**只做丢帧判据，绝不当时间基准**。
2. **认不出来也要出数据**：没有登记的设备 `role=unassigned`，照样输出，只告警。
3. **绝不瞎猜**：动臂判别只给建议，默认不采纳；要么人工 `--bind`，要么显式 `--auto-discriminate`。

## 怎么跑

```bash
# 单元测试（纯逻辑，任何机器都能跑；Windows 上用 E:\Program Files\Python312\python.exe -m unittest discover -s test -t .）
cd src/imu_core && python3 -m unittest discover -s test -t .

# 导出某次录制
python3 -c "from imu_core.exporter import export_csv, verify; d='/home/nvidia/imu_data/<目录>'; print(verify(d,'muzzle')); export_csv(d,'muzzle','/tmp/m.csv')"

# 双路时差（先扫窗再精算；必须同时看 NCC）
python3 -m imu_core.sync /home/nvidia/imu_data/<目录> --scan
```

## 状态

- M0–M5 全部完成（2026-11-07），**47 个单测通过**（test_core / test_m2 / test_sync / test_protocol 合计）。
- 被 `imu_hi12s2.daemon`（采集/录制）与 `imu_hi12s2.ros_node`（发布）共同使用。
- 未做：P3 标定（零偏/Allan/温漂）与坐标系定案。
