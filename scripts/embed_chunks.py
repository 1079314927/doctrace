r"""块 → 向量：读 chunks.jsonl，算出向量，存 npy + ids.json。

从 p3_embed_retrieve.py 里抽出来的单步。那份把编码和评测写在一起（run_version 既算向量
又拿 gold 打分），chain 只想要编码这一步。

向量格式与现有产物一致：float32、L2 已归一化（normalize_embeddings=True）。所以检索时
直接点积就是余弦相似度，不用再除范数——dockB、docA 两套产物都是这么存的。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\embed_chunks.py --chunks .\out\data\chunks\chunks_docB.jsonl
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
EMB_DIR = ROOT / "out" / "data" / "emb"
MODEL = r"D:\models\bge-m3"


def load_chunks(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8")]


def embed(chunks_path: Path, tag: str = "", model_path: str = MODEL,
          on_progress=None) -> Path:
    """把 chunks.jsonl 编码成 emb_<tag>.npy，同时存一份 chunk_id 顺序表。

    on_progress(done, total) 可选，给上层把编码进度折算进总进度条用。
    """
    records = load_chunks(chunks_path)
    texts = [record["text"] for record in records]
    tag = tag or chunks_path.stem.removeprefix("chunks_")

    EMB_DIR.mkdir(parents=True, exist_ok=True)
    emb_path = EMB_DIR / f"emb_{tag}.npy"
    ids_path = EMB_DIR / f"emb_{tag}_ids.json"

    if on_progress:
        on_progress(0, len(texts))
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_path, device="cpu")
    t0 = time.time()
    batch, parts, last = 8, [], 0.0
    for start in range(0, len(texts), batch):
        parts.append(model.encode(texts[start:start + batch],
                                  normalize_embeddings=True, show_progress_bar=False))
        done = min(start + batch, len(texts))
        if done == len(texts) or time.time() - last > 1.5:
            last = time.time()
            print(f"\r  [编码] {done}/{len(texts)}  {done / len(texts) * 100:5.1f}%"
                  f"  已用 {time.time() - t0:.0f} 秒   ", end="", flush=True)
            if on_progress:
                on_progress(done, len(texts))
    print("", flush=True)
    vectors = np.vstack(parts) if parts else np.zeros((0, 1024), dtype=np.float32)
    vecs = np.asarray(vectors, dtype=np.float32)
    print(f"[编码] {tag} {len(texts)} 条，{vecs.shape}，{time.time() - t0:.1f} 秒")

    np.save(emb_path, vecs)
    ids_path.write_text(json.dumps([r["chunk_id"] for r in records], ensure_ascii=False), encoding="utf-8")
    print(f"→ {emb_path.name} / {ids_path.name}")
    return emb_path


def main() -> None:
    ap = argparse.ArgumentParser(description="块 → 向量")
    ap.add_argument("--chunks", type=Path, required=True, help="chunks.jsonl 路径")
    ap.add_argument("--tag", default="", help="产物标签，默认取文件名去掉 chunks_ 前缀")
    ap.add_argument("--model", default=MODEL, help="向量模型目录")
    args = ap.parse_args()

    if not args.chunks.exists():
        raise SystemExit(f"找不到 {args.chunks}")
    embed(args.chunks, args.tag, args.model)


if __name__ == "__main__":
    main()
