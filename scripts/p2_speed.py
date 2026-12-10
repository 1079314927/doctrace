r"""P2-2：bge-m3 向量化测速。

首次运行会先下载模型（约 2 GB，走 HF_ENDPOINT 镜像），
然后拿 v2 的 20 块测编码速度，按实测推算全量时间。

用法：
    cd D:\Code\doctrace-spike
    . .\env.ps1
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p2_speed.py
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from sentence_transformers import SentenceTransformer

ROOT = Path(__file__).resolve().parents[1]
CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2.jsonl"
MODEL = r"D:\models\bge-m3"  # 本地目录，由 scripts\fetch_bge_m3.py 从 ModelScope 拉取
SAMPLE = 20


def main() -> None:
    t0 = time.time()
    model = SentenceTransformer(MODEL, device="cpu")
    print(f"[加载] 模型就绪，耗时 {time.time() - t0:.1f} 秒", flush=True)

    records = [json.loads(line) for line in CHUNKS.open(encoding="utf-8")]
    sample = records[:SAMPLE]
    texts = [record["text"] for record in sample]

    # 预热一次，不计入计时，避免第一次调用的初始化开销污染结果
    model.encode([texts[0]], normalize_embeddings=True)

    t0 = time.time()
    vectors = model.encode(texts, normalize_embeddings=True, batch_size=8)
    elapsed = time.time() - t0
    per_chunk = elapsed / SAMPLE

    print(f"[测速] {SAMPLE} 块编码 {elapsed:.1f} 秒，{per_chunk:.3f} 秒/块", flush=True)
    print(f"[维度] {vectors.shape}", flush=True)
    print(f"[推算] v2 272 块约 {272 * per_chunk / 60:.1f} 分钟；v1 359 块约 {359 * per_chunk / 60:.1f} 分钟", flush=True)
    print(f"[合计] 两版 631 块约 {(272 + 359) * per_chunk / 60:.1f} 分钟", flush=True)


if __name__ == "__main__":
    main()
