r"""R3 第三档：bge-reranker-v2-m3 精排。

为什么加：向量看语义、BM25 看字面，两者都读不出「同一个名字出现在不同列」这层区别。
c08 就是这一族：表格里「人均预期寿命（岁）77.3」是现状值，正文里「人均预期寿命提高 1 岁」
才是目标值，字面上两处都命中关键词，前五被表格块占满，正文块被挤出去。reranker 把
「问题」和「候选」拼在一起逐条对比打分，能读出这层区别。

做法：向量 + BM25 混合分先取 top-20（**留出腾挪空间，不对 top-5 直接重排**——那样没有
可换的余地），再用 CrossEncoder 对这 20 条打相关性分，取 top-5，沿用按页判定的命中规则。

验收线：≥ 29/30 才采纳；低于 29/30 就回退到 256 + BM25，rerank 只当实验记录。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p6_rerank.py
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
RESULTS = ROOT / "results" / "data"
CHUNKS = OUT / "data" / "chunks" / "chunks_v2_256.jsonl"
EMB = OUT / "data" / "emb" / "emb_v2_256.npy"
GOLD = ROOT / "gold" / "qa.csv"
# ModelScope 的缓存结构与 HF 不同：models/<namespace>--<name>/snapshots/master
MODEL = Path(r"D:\models\modelscope\models\BAAI--bge-reranker-v2-m3\snapshots\master")
TOP_N = 20
TOP_K = 5


def load_p5():
    """复用 p5 的分词、BM25、归一化与判定，避免两套口径各写一份。"""
    spec = importlib.util.spec_from_file_location("p5_bm25", ROOT / "scripts" / "p5_bm25.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    ap = argparse.ArgumentParser(description="向量 + BM25 取 top-20，再精排取 top-5")
    ap.add_argument("--chunks", type=Path, default=CHUNKS)
    ap.add_argument("--emb", type=Path, default=EMB)
    ap.add_argument("--gold", type=Path, default=GOLD,
                    help="题集。docA 用 gold/qa.csv（自动跳过 refuse）；docB 也是这份，"
                         "因为 docB 的 30 道题就是 qa.csv 去掉 5 道拒答题")
    ap.add_argument("--table-qids", default="docA",
                    help="哪些题算「表格题」，用于分组统计。传 none 关掉，或传 s01,s02 这样的列表")
    ap.add_argument("--out", type=Path, default=RESULTS / "hits_v2_rerank.csv")
    ap.add_argument("--top-n", type=int, default=TOP_N, help="精排候选数（先粗排取这么多）")
    ap.add_argument("--model", type=Path, default=MODEL)
    args = ap.parse_args()

    p5 = load_p5()
    records = [json.loads(line) for line in args.chunks.open(encoding="utf-8")]
    vectors = np.load(args.emb)
    if len(records) != len(vectors):
        raise SystemExit(f"块 {len(records)} 条，向量 {len(vectors)} 行，对不上")
    if not args.model.exists():
        raise SystemExit(f"模型不在：{args.model}（先跑 snapshot_download('BAAI/bge-reranker-v2-m3')）")

    print(f"块 {len(records)}，向量 {vectors.shape}，精排候选 {args.top_n}", flush=True)
    docs = [p5.tokenize(record["text"]) for record in records]
    index = p5.build_index(docs)
    print("BM25 索引建好", flush=True)

    rows = [row for row in csv.DictReader(args.gold.open(encoding="utf-8-sig")) if row["type"] != "refuse"]
    if args.table_qids == "docA":
        table_qids = p5.TABLE_PAGE_QIDS
    elif args.table_qids.lower() == "none":
        table_qids = set()
    else:
        table_qids = {q.strip() for q in args.table_qids.split(",") if q.strip()}

    from sentence_transformers import SentenceTransformer
    from sentence_transformers import CrossEncoder
    import torch

    bi_model = SentenceTransformer(r"D:\models\bge-m3", device="cpu")
    q_vecs = bi_model.encode([row["question"] for row in rows], normalize_embeddings=True,
                             batch_size=8, show_progress_bar=False)
    print("问题向量编码完成", flush=True)

    # 5.68 亿参数，FP32 约 2.27 GB；4060 只有 8 GB，用 FP16 留出激活的余量
    reranker = CrossEncoder(str(args.model), device="cuda", max_length=512,
                            automodel_args={"torch_dtype": torch.float16})
    print("reranker 已加载", flush=True)

    out_rows: list[dict] = []
    stats = {"single": [0, 0], "cross": [0, 0], "table": [0, 0], "total": [0, 0]}

    for row, q_vec in zip(rows, q_vecs):
        v_scores = vectors @ q_vec
        b_scores = p5.bm25_scores(index, p5.tokenize(row["question"]))
        combined = p5.ALPHA * p5.minmax(v_scores) + (1 - p5.ALPHA) * p5.minmax(b_scores)
        coarse = np.argsort(-combined)[: args.top_n]

        pairs = [(row["question"], records[int(i)]["text"]) for i in coarse]
        r_scores = np.asarray(reranker.predict(pairs, batch_size=8), dtype=np.float32)
        order = coarse[np.argsort(-r_scores)][:TOP_K]

        hit, rank, covered = p5.judge(row, records, order)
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

    with args.out.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)

    print(f"\n=== {args.chunks.name} + BM25 + rerank（候选 {args.top_n}）===", flush=True)
    print(f"Recall@5：{stats['total'][0]}/{stats['total'][1]} = {stats['total'][0] / stats['total'][1]:.3f}", flush=True)
    print(f"  single {stats['single'][0]}/{stats['single'][1]}｜cross {stats['cross'][0]}/{stats['cross'][1]}"
          f"｜表格 {stats['table'][0]}/{stats['table'][1]}", flush=True)
    print(f"明细 → {args.out}", flush=True)


if __name__ == "__main__":
    main()
