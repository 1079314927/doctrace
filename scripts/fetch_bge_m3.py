r"""把 bge-m3 的权重与配置下到本地目录 D:\models\bge-m3。

为什么不用 HF 默认下载：
1. BAAI/bge-m3 仓库没有 model.safetensors，只有 pytorch_model.bin。
   加载器默认先找 safetensors，撞 404 后会一直等，看起来像卡死。
2. hf-mirror 实测 0.45 MB/s（2.27 GB 要三个多小时），ModelScope 5.5 MB/s。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\fetch_bge_m3.py
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

DEST = Path(r"D:\models\bge-m3")
API = "https://hf-mirror.com/api/models/BAAI/bge-m3"
BASE = "https://modelscope.cn/models/BAAI/bge-m3/resolve/master/"
SKIP_PREFIX = ("imgs/", "onnx/")  # onnx 是另一套推理权重，PyTorch 路径用不上
SKIP_SUFFIX = (".md", ".jpg", ".jpeg", ".png", ".gitattributes")


def list_files() -> list[str]:
    request = urllib.request.Request(API, headers={"User-Agent": "fetch-bge-m3"})
    meta = json.load(urllib.request.urlopen(request, timeout=30))
    names = [item["rfilename"] for item in meta["siblings"]]
    return [n for n in names if not n.startswith(SKIP_PREFIX) and not n.endswith(SKIP_SUFFIX)]


def download(name: str, target: Path) -> None:
    url = BASE + urllib.parse.quote(name)
    request = urllib.request.Request(url, headers={"User-Agent": "fetch-bge-m3"})
    written = 0
    last_report = 0
    t0 = time.time()
    with urllib.request.urlopen(request, timeout=90) as response, target.open("wb") as handle:
        while True:
            buf = response.read(256 * 1024)
            if not buf:
                break
            handle.write(buf)
            written += len(buf)
            if written - last_report >= 100 * 1024 * 1024:
                speed = written / max(time.time() - t0, 0.01) / 1048576
                print(f"    … 已下 {written / 1048576:.0f} MB，{speed:.2f} MB/s", flush=True)
                last_report = written
    elapsed = time.time() - t0
    print(f"    完成 {written / 1048576:.1f} MB，{elapsed:.1f} 秒", flush=True)


def main() -> None:
    names = list_files()
    DEST.mkdir(parents=True, exist_ok=True)
    print(f"共 {len(names)} 个文件，落到 {DEST}", flush=True)
    for index, name in enumerate(names, 1):
        target = DEST / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.stat().st_size > 0:
            print(f"[{index}/{len(names)}] 已存在，跳过 {name}", flush=True)
            continue
        print(f"[{index}/{len(names)}] 下载 {name}", flush=True)
        download(name, target)
    total = sum(p.stat().st_size for p in DEST.rglob("*") if p.is_file())
    print(f"全部完成，{DEST} 合计 {total / 1048576:.0f} MB", flush=True)


if __name__ == "__main__":
    main()
