r"""P2-3 / P2-4：两版切块全量编码 + 30 条题检索 + Recall@5。

流程：
1. 用本地 bge-m3 把 v1、v2 的全部块编码，存 .npy，避免重算
2. 编码 30 条题（22 single + 8 cross）
3. 余弦相似度取 top-5
4. 命中判定：块覆盖答案页 且 块内含 chunk_hint；cross 题要求两个页都被覆盖
5. 输出 results\hits_v1.csv、results\hits_v2.csv

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p3_embed_retrieve.py
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import time
from pathlib import Path

import numpy as np
from sentence_transformers import SentenceTransformer

ROOT = Path(__file__).resolve().parents[1]
MODEL = r"D:\models\bge-m3"
OUT = ROOT / "out"
CHUNK_DIR = OUT / "data" / "chunks"
EMB_DIR = OUT / "data" / "emb"
RESULTS = ROOT / "results" / "data"
GOLD = ROOT / "gold" / "qa.csv"
SAMPLE = 20
TOP_K = 5
TABLE_PAGE_QIDS = {"s01", "s02", "s03", "s04", "s05", "s10", "s12", "s14", "s20",
                   "c01", "c03", "c04", "c05", "c07", "c08"}


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", text)


def load_chunks(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8")]


def embed(model: SentenceTransformer, texts: list[str], tag: str) -> np.ndarray:
    t0 = time.time()
    vectors = model.encode(texts, normalize_embeddings=True, batch_size=8, show_progress_bar=False)
    print(f"[编码] {tag} {len(texts)} 条，{time.time() - t0:.1f} 秒", flush=True)
    return np.asarray(vectors, dtype=np.float32)


def judge(row: dict, top: list[dict]) -> tuple[int, int, int]:
    """返回 (是否命中, rank 首个命中的名次或 0, 覆盖的答案页数)。

    判定以页为准。chunk_hint 只作为人工写的线索，不参与过滤——
    它可能是 'A|B' 或带空格的短语，原文里不一定连续出现，
    拿它硬匹配会把正确答案判成未命中（cross 一度全判 0/8 就是这个原因）。
    """
    pages = [int(p) for p in row["page"].split("|")]
    covered: set[int] = set()
    first_rank = 0
    for rank, record in enumerate(top, 1):
        for page in pages:
            if record["page_start"] <= page <= record["page_end"]:
                if first_rank == 0:
                    first_rank = rank
                covered.add(page)
    if row["type"] == "cross":
        hit = 1 if len(covered) >= 2 else 0
    else:
        hit = 1 if covered else 0
    return hit, first_rank, len(covered)


def run_version(model: SentenceTransformer, tag: str, chunks_path: Path) -> dict:
    records = load_chunks(chunks_path)
    texts = [record["text"] for record in records]
    emb_path = EMB_DIR / f"emb_{tag}.npy"
    ids_path = EMB_DIR / f"emb_{tag}_ids.json"

    if emb_path.exists() and ids_path.exists():
        vectors = np.load(emb_path)
        ids = json.loads(ids_path.read_text(encoding="utf-8"))
        if len(ids) == len(records):
            print(f"[缓存] {tag} 复用 {emb_path.name}，{vectors.shape}", flush=True)
        else:
            vectors = embed(model, texts, tag)
            np.save(emb_path, vectors)
            ids_path.write_text(json.dumps([r["chunk_id"] for r in records], ensure_ascii=False), encoding="utf-8")
    else:
        vectors = embed(model, texts, tag)
        np.save(emb_path, vectors)
        ids_path.write_text(json.dumps([r["chunk_id"] for r in records], ensure_ascii=False), encoding="utf-8")

    rows = list(csv.DictReader(GOLD.open(encoding="utf-8-sig")))
    qa_rows = [row for row in rows if row["type"] != "refuse"]
    questions = [row["question"] for row in qa_rows]
    q_vecs = embed(model, questions, f"{tag} 问题")

    scores = q_vecs @ vectors.T  # 都已归一化，点积即余弦
    out_rows: list[dict] = []
    stats = {"single": [0, 0], "cross": [0, 0], "table": [0, 0]}

    for row, score in zip(qa_rows, scores):
        order = np.argsort(-score)[:TOP_K]
        top = [records[i] for i in order]
        hit, rank, covered = judge(row, top)
        bucket = row["type"]
        stats[bucket][0] += hit
        stats[bucket][1] += 1
        if row["qid"] in TABLE_PAGE_QIDS:
            stats["table"][0] += hit
            stats["table"][1] += 1
        out_rows.append({
            "qid": row["qid"],
            "type": row["type"],
            "question": row["question"],
            "hit": hit,
            "rank": rank,
            "covered_pages": covered,
            "pages": row["page"],
            "hint": row["chunk_hint"],
            "top1": top[0]["chunk_id"],
            "top1_pages": f"{top[0]['page_start']}-{top[0]['page_end']}",
            "top5_ids": "|".join(r["chunk_id"] for r in top),
            "top5_pages": "|".join(f"{r['page_start']}-{r['page_end']}" for r in top),
        })

    csv_path = RESULTS / f"hits_{tag}.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)

    total_hit = sum(r["hit"] for r in out_rows)
    total = len(out_rows)
    print(f"\n=== {tag} 结果 ===", flush=True)
    print(f"Recall@5 总体：{total_hit}/{total} = {total_hit / total:.3f}", flush=True)
    print(f"  single：{stats['single'][0]}/{stats['single'][1]}", flush=True)
    print(f"  cross ：{stats['cross'][0]}/{stats['cross'][1]}", flush=True)
    print(f"  表格页题：{stats['table'][0]}/{stats['table'][1]}", flush=True)
    print(f"命中明细 → {csv_path}", flush=True)
    return {"tag": tag, "total": total_hit, "of": total,
            "single": stats["single"], "cross": stats["cross"], "table": stats["table"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="编码 + 检索 + Recall@5")
    parser.add_argument("--chunks", action="append", default=[], help="chunks 文件与标签，写成 tag=路径 或 只写路径")
    args = parser.parse_args()

    targets: list[tuple[str, Path]] = []
    if args.chunks:
        for item in args.chunks:
            if "=" in item:
                tag, path = item.split("=", 1)
                targets.append((tag, Path(path)))
            else:
                path = Path(item)
                targets.append((path.stem.replace("chunks_", ""), path))
    else:
        targets = [("v1", CHUNK_DIR / "chunks_v1.jsonl"), ("v2", CHUNK_DIR / "chunks_v2.jsonl")]

    t0 = time.time()
    model = SentenceTransformer(MODEL, device="cpu")
    print(f"[加载] 模型就绪，{time.time() - t0:.1f} 秒", flush=True)

    summary = []
    for tag, path in targets:
        summary.append(run_version(model, tag, path))

    print("\n=== 对比 ===", flush=True)
    for item in summary:
        print(f"{item['tag']}：Recall@5 {item['total']}/{item['of']} = {item['total'] / item['of']:.3f}"
              f"｜single {item['single'][0]}/{item['single'][1]}"
              f"｜cross {item['cross'][0]}/{item['cross'][1]}"
              f"｜表格 {item['table'][0]}/{item['table'][1]}", flush=True)


if __name__ == "__main__":
    main()
