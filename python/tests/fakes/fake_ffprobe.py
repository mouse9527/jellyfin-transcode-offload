"""假 ffprobe：文件内容以 FAKEPROBE: 开头时，把后面的 JSON 当作 ffprobe 输出打印。
--sleep-part N --marker F（放在 ffprobe 参数前面）：探测 .part（校验成品）时先把自己的 pid 写进 F，再睡 N 秒（模拟读大文件很慢）。
--sleep-source N：同上，但探测的是原片（不是 .part；模拟经 HTTP 读原片卡住）。"""
import os
import sys
import time

path = sys.argv[-1]
flag = "--sleep-part" if path.endswith(".part") else "--sleep-source"
if flag in sys.argv:
    if "--marker" in sys.argv:
        with open(sys.argv[sys.argv.index("--marker") + 1], "w") as f:
            f.write(str(os.getpid()))
    time.sleep(float(sys.argv[sys.argv.index(flag) + 1]))
try:
    if path.startswith("http://") or path.startswith("https://"):
        import urllib.request
        with urllib.request.urlopen(path, timeout=10) as r:
            data = r.read()
    else:
        with open(path, "rb") as f:
            data = f.read()
except OSError as e:
    print(str(e), file=sys.stderr)
    sys.exit(1)
if not data.startswith(b"FAKEPROBE:"):
    print("not a fake media file", file=sys.stderr)
    sys.exit(1)
sys.stdout.write(data[len(b"FAKEPROBE:"):].decode("utf-8"))
