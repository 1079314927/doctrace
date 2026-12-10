r"""P2-5 第二档：向量分 + BM25 关键词分混合。

为什么加 BM25：纯向量对“关键词明确但语义跑偏”的题不占优，例如
“5G 用户普及率”这种，字面几乎就是答案；BM25 按词频打分，正好补这一块。

做法：jieba 分词 → 自建 BM25（不装 rank_bm25）→ 两路分各自 min-max 归一化
→ 0.5 : 0.5 加权 → 取 top-5 → 沿用按页判定的命中规则。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p5_bm25.py
    # 换一套块做变体对比（不覆盖正式产物）：
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p5_bm25.py ^
        --chunks .\out\data\chunks\_new_docA_256.jsonl --emb .\out\data\emb\emb_v2new.npy ^
        --out .\results\data\hits_v2new_bm25.csv
"""

from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path

import jieba
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
RESULTS = ROOT / "results" / "data"
DEFAULT_CHUNKS = OUT / "data" / "chunks" / "chunks_v2_256.jsonl"
DEFAULT_EMB = OUT / "data" / "emb" / "emb_v2_256.npy"
GOLD = ROOT / "gold" / "qa.csv"
TOP_K = 5
K1 = 1.5
B = 0.75
ALPHA = 0.5  # 向量分权重；BM25 取 1-ALPHA
TABLE_PAGE_QIDS = {"s01", "s02", "s03", "s04", "s05", "s10", "s12", "s14", "s20",
                   "c01", "c03", "c04", "c05", "c07", "c08"}


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", text)


def tokenize(text: str) -> list[str]:
    return [w for w in jieba.lcut(text) if w.strip()]


def build_index(docs: list[list[str]]) -> dict:
    total = len(docs)
    df: dict[str, int] = {}
    for tokens in docs:
        for term in set(tokens):
            df[term] = df.get(term, 0) + 1
    idf = {term: math.log((total - n + 0.5) / (n + 0.5) + 1) for term, n in df.items()}
    avgdl = sum(len(tokens) for tokens in docs) / total
    tf_list: list[dict[str, int]] = []
    for tokens in docs:
        tf: dict[str, int] = {}
        for term in tokens:
            tf[term] = tf.get(term, 0) + 1
        tf_list.append(tf)
    return {"idf": idf, "avgdl": avgdl, "tf": tf_list, "len": [len(t) for t in docs]}


def bm25_scores(index: dict, query: list[str]) -> np.ndarray:
    scores = np.zeros(len(index["tf"]), dtype=np.float32)
    avgdl = index["avgdl"]
    for i, (tf, dl) in enumerate(zip(index["tf"], index["len"])):
        score = 0.0
        for term in query:
            weight = index["idf"].get(term)
            if weight is None:
                continue
            freq = tf.get(term, 0)
            if freq == 0:
                continue
            score += weight * freq * (K1 + 1) / (freq + K1 * (1 - B + B * dl / avgdl))
        scores[i] = score
    return scores


def minmax(values: np.ndarray) -> np.ndarray:
    low, high = float(values.min()), float(values.max())
    if high - low < 1e-9:
        return np.zeros_like(values)
    return (values - low) / (high - low)


def judge(row: dict, records: list[dict], order: np.ndarray) -> tuple[int, int, int]:
    pages = [int(p) for p in row["page"].split("|")]
    covered: set[int] = set()
    first_rank = 0
    for rank, index in enumerate(order, 1):
        record = records[int(index)]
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


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="向量 + BM25 混合检索，算 Recall@5")
    ap.add_argument("--chunks", type=Path, default=DEFAULT_CHUNKS, help="块文件（jsonl）")
    ap.add_argument("--emb", type=Path, default=DEFAULT_EMB, help="块向量（npy，行序须与块文件一致）")
    ap.add_argument("--out", type=Path, default=RESULTS / "hits_v2_bm25.csv", help="命中明细输出路径")
    ap.add_argument("--gold", type=Path, default=GOLD,
                    help="题集。docB 也用 gold/qa.csv：它的 30 道题就是 qa.csv 去掉 5 道拒答题")
    ap.add_argument("--table-qids", default="docA",
                    help="哪些题算「表格题」。传 none 关掉，或传 s01,s02 列表")
    args = ap.parse_args()

    records = [json.loads(line) for line in args.chunks.open(encoding="utf-8")]
    vectors = np.load(args.emb)

    # 向量是按行对齐块的，行数对不上就是对错了文件，直接报错比跑出一堆假数字好
    if len(records) != len(vectors):
        raise SystemExit(f"块 {len(records)} 条，向量 {len(vectors)} 行，对不上——请确认 --emb 与 --chunks 是同一批")
    # 若有配套 ids 文件，顺手校验顺序，防止同名不同长度的向量被错配
    ids_path = args.emb.with_name(args.emb.stem + "_ids.json")
    if ids_path.exists():
        ids = json.loads(ids_path.read_text(encoding="utf-8"))
        if ids != [record["chunk_id"] for record in records]:
            raise SystemExit(f"向量顺序与块文件不一致（{ids_path.name}）")

    print(f"块 {len(records)}，向量 {vectors.shape}", flush=True)

    docs = [tokenize(record["text"]) for record in records]
    print("分词完成，建 BM25 索引", flush=True)
    index = build_index(docs)

    rows = [row for row in csv.DictReader(args.gold.open(encoding="utf-8-sig")) if row["type"] != "refuse"]
    if args.table_qids == "docA":
        table_qids = TABLE_PAGE_QIDS
    elif args.table_qids.lower() == "none":
        table_qids = set()
    else:
        table_qids = {q.strip() for q in args.table_qids.split(",") if q.strip()}

    # 题目向量：直接复用 emb 缓存里对应的块不现实，单独编码一次最省事
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(r"D:\models\bge-m3", device="cpu")
    q_vecs = model.encode([row["question"] for row in rows], normalize_embeddings=True,
                          batch_size=8, show_progress_bar=False)

    out_rows: list[dict] = []
    stats = {"single": [0, 0], "cross": [0, 0], "table": [0, 0], "total": [0, 0]}

    for row, q_vec in zip(rows, q_vecs):
        v_scores = vectors @ q_vec
        b_scores = bm25_scores(index, tokenize(row["question"]))
        combined = ALPHA * minmax(v_scores) + (1 - ALPHA) * minmax(b_scores)
        order = np.argsort(-combined)[:TOP_K]
        hit, rank, covered = judge(row, records, order)
        stats[row["type"]][0] += hit
        stats[row["type"]][1] += 1
        stats["total"][0] += hit
        stats["total"][1] += 1
        if row["qid"] in table_qids:
            stats["table"][0] += hit
            stats["table"][1] += 1
        out_rows.append({
            "qid": row["qid"], "type": row["type"], "hit": hit, "rank": rank,
            "covered_pages": covered, "pages": row["page"],
            "top5_ids": "|".join(records[int(i)]["chunk_id"] for i in order),
            "top5_pages": "|".join(f"{records[int(i)]['page_start']}-{records[int(i)]['page_end']}" for i in order),
        })

    path = args.out
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)

    print(f"\n=== {args.chunks.name} + BM25（{ALPHA:.1f} : {1 - ALPHA:.1f}）===", flush=True)
    print(f"Recall@5：{stats['total'][0]}/{stats['total'][1]} = {stats['total'][0] / stats['total'][1]:.3f}", flush=True)
    print(f"  single {stats['single'][0]}/{stats['single'][1]}｜cross {stats['cross'][0]}/{stats['cross'][1]}"
          f"｜表格 {stats['table'][0]}/{stats['table'][1]}", flush=True)
    print(f"明细 → {path}", flush=True)


if __name__ == "__main__":
    main()
