# -*- mode: python ; coding: utf-8 -*-
# 交互界面 demo 的 onedir 打包：exe = 启动器，demo/ 作为数据随包，real_bridge 打进 exe，
# 启动器用同一个 exe 的 --bridge 分支拉桥，不再依赖本机 Python。
from pathlib import Path

a = Analysis(
    ['demo_launcher.py'],
    pathex=[str(SPECPATH)],
    binaries=[],
    datas=[('demo', 'demo')],
    hiddenimports=['real_bridge'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# 文档接口不随包分发；AGENTS/README 只留在源码目录
a.datas = [d for d in a.datas if Path(d[0]).as_posix() not in ('demo/AGENTS.md', 'demo/README.md')]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='机械臂操作交互界面',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='机械臂操作交互界面',
)
