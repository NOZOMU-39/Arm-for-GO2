# -*- coding: utf-8 -*-
"""ttydiag：串口底层诊断小工具（应急用，stdlib）。

由来：2026-11-06 排查 CH340「能 open 但不收数」时临时写在 Jetson 上的脚本，
只存在于部署机。2026-11-07 用户问「有没有代码只留在 Jetson 上」时收回仓库。

用法（在 Jetson 上）：
    python3 ttydiag.py /dev/ttyUSB0 /dev/ttyUSB1

它做四件事：open → tcgetattr 打印 iflag/lflag → 设 921600 原始模式 → 持续读并统计字节。
⚠️ 它会独占串口；daemon 在跑时不要用，先停 daemon。
"""
import os, select, termios, time, sys, faulthandler
faulthandler.dump_traceback_later(5, repeat=True)
BAUD = {921600: termios.B921600}
for dev in sys.argv[1:]:
    print('==', dev, flush=True)
    try:
        fd = os.open(dev, os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
    except OSError as e:
        print('  open FAIL', e, flush=True); continue
    print('  open OK', flush=True)
    a = termios.tcgetattr(fd)
    print('  tcgetattr OK iflag=%#x lflag=%#x' % (a[0], a[3]), flush=True)
    a[0]=0; a[1]=0; a[2]=termios.CS8|termios.CREAD|termios.CLOCAL; a[3]=0
    a[4]=a[5]=BAUD[921600]
    a[6] = list(a[6]); a[6][termios.VMIN]=0; a[6][termios.VTIME]=0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    print('  tcsetattr OK', flush=True)
    termios.tcflush(fd, termios.TCIOFLUSH)
    print('  tcflush OK', flush=True)
    t=time.monotonic(); n=os.write(fd, b'LOG VERSION\r\n'); print('  write %d bytes in %.3fs' % (n, time.monotonic()-t), flush=True)
    t=time.monotonic()
    try:
        r,_,_ = select.select([fd],[],[],0.3)
        print('  select -> %r in %.3fs' % (len(r), time.monotonic()-t), flush=True)
    except OSError as e:
        print('  select EXC', e, flush=True)
    time.sleep(0.3)
    try:
        t=time.monotonic(); d = os.read(fd, 8192); print('  read %d bytes in %.3fs: %r' % (len(d), time.monotonic()-t, d[:120]), flush=True)
    except OSError as e:
        print('  read EXC', e, flush=True)
    os.close(fd)
    print('  closed', flush=True)
