#!/bin/bash
# 跑本包全部离线测试：pytest 全部用例（调度/指令口/会话/确定性/标定）+ 四个脚本式自测。
# 用法：bash test/run_all.sh   （在包的根目录或任意位置执行都可以）
set +u
cd "$(dirname "$0")/.." || exit 1
export PYTHONPATH="$PWD:$PWD/../arm_protocol:$PWD/../can_bridge:$PWD/../arm_controller${PYTHONPATH:+:$PYTHONPATH}"
fail=0
echo "== pytest (all)"
python3 -m pytest test -q || fail=1
for f in test_blackbox test_export test_safety test_safety_run; do
  echo "== $f"
  python3 "test/$f.py" | tail -2 || fail=1
done
if [ "$fail" -eq 0 ]; then echo "ALL TESTS PASS"; else echo "SOME TESTS FAILED"; fi
exit "$fail"
