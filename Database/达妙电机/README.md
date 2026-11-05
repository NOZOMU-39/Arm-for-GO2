相关资料：https://gllpo2nscb.feishu.cn/drive/folder/RJL7fFT4ll9PDSdvM6Pc5vntnPw
         https://gitee.com/kit-miao/damiao/tree/master

## 本地资料索引（2026-09-07 从 gitee damiao 仓库复制，AI 查阅重点）

**DM-S2325-1EC（后续使用电机）**：
- `DM-S2325-1EC/说明书/` — 用户手册 V1.1 + 减速电机（含 DM3520-1EC 驱动器）说明书 V1.0【协议/参数核心文档】
- `DM-S2325-1EC/测试数据/` — 2325 测试数据 PDF + 效率曲线
- 完整 2D 图纸/3D 模型在 `E:\Work and Study Project\资料库\达妙电机相关资料\电机产品\分立系列\DM-S2325-1EC`

**达妙电机协议例程（与 2325 同协议族，CAN 控制通用）**：
- `电机SDK/Python例程/` — Python（u2can/u2canfd）
- `电机SDK/C++例程/` — C++（含 aarch64 libdm_device.so，Jetson 可用）
- `电机控制例程/ROS2 例程/`、`SocketCan控制例程/`、`orin载板can控制达妙电机例程/`（Jetson 同环境）

**调试工具（Windows + Linux/Jetson 可用）**：
- `工具和上位机/电机调试上位机/` — DMTool 上位机（Windows/Linux 版 + 说明书 PDF）
- `工具和上位机/USB2CANFD通用升级工具/` — 固件升级工具

完整仓库与其余型号资料在 `E:\Work and Study Project\资料库\达妙相关资料`（gitee 子模块按需补拉：`git submodule update --init <路径>`）