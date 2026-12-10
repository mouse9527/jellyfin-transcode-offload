"""假 ffprobe：文件内容以 FAKEPROBE: 开头时，把后面的 JSON 当作 ffprobe 输出打印。"""
import sys

path = sys.argv[-1]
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
