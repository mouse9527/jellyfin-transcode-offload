"""假系统命令：fake_sys.py <ctl.json> temp|status|mutex|awake <tag>

battery：按 dumpsys battery 的格式打印 ctl 里的 battery_temp（°C）/ battery_level / battery_status / ac_powered / usb_powered；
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
elif what == "battery":
    # dumpsys battery 的格式：温度是 0.1°C
    if ctl.get("battery_unreadable"):
        sys.exit(1)
    print("Current Battery Service state:\n  AC powered: %s\n  USB powered: %s\n  status: %d\n  level: %d\n  temperature: %d"
          % (str(ctl.get("ac_powered", True)).lower(), str(ctl.get("usb_powered", False)).lower(),
             ctl.get("battery_status", 2), ctl.get("battery_level", 80), int(ctl.get("battery_temp", 32.0) * 10)))
elif what == "awake":
    with open(os.path.join(os.path.dirname(ctl_path), "awake.log"), "a", encoding="utf-8") as f:
        f.write(sys.argv[3] + "\n")
