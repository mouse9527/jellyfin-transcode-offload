"""假系统命令：fake_sys.py <ctl.json> temp|status|mutex|awake <tag>

temp：打印 ctl["temp_milli"]（默认 40000）；status：打印 "Thermal Status: N"；
mutex：ctl["mutex"] 为真时打印一个 pid 并退出 0，否则退出 1；awake：把 tag 追加到同目录 awake.log。
"""
import json
import os
import sys

ctl_path, what = sys.argv[1], sys.argv[2]
try:
    with open(ctl_path, encoding="utf-8") as f:
        ctl = json.load(f)
except (OSError, ValueError):
    ctl = {}
if what == "temp":
    print(ctl.get("temp_milli", 40000))
elif what == "status":
    print("Thermal Status: %d" % ctl.get("thermal_status", 0))
elif what == "mutex":
    if ctl.get("mutex"):
        print("12345")
        sys.exit(0)
    sys.exit(1)
elif what == "awake":
    with open(os.path.join(os.path.dirname(ctl_path), "awake.log"), "a", encoding="utf-8") as f:
        f.write(sys.argv[3] + "\n")
