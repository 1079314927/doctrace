r"""R3 第四档实验：拆子问题检索（多种合并策略同跑一遍）。

为什么做：跨页题的两页答案分处两张表，整句检索会把其中一页挤出前五（docB c05：45 页
占了 3 席，29 页掉到第 7）。拆开后每个子问题只盯一个目标，第二页才有机会自己浮上来。

做法（对照实验，不动正式链路）：每题先跑一次整句（基线），拆得开的题再为每个子问题
各跑一次，然后按不同策略合并，比谁在「不伤既有题」的前提下把第二页救回来：

  base3   基线前 3 条不动 → 子问题轮流补 2 条（轮流 = 子1第1、子2第1、子1第2…）
  base4   基线前 4 条不动 → 子问题轮流补 1 条
  rr      纯拆句：子问题轮流取满 5 条，不看基线
  不够 5 条时一律用基线的候选补齐——基线对「整句」负责，补位不至于跑偏。

只看一个指标会看错：docA 本来就 30/30，拆句再「不掉分」也只是打平；要盯的是 Top1
（rank==1 的题数）和 docB 的 c05。改完接不接进 chain.py，看这张四档表再定。

用法：
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p7_subq.py ^
        --chunks .\out\data\chunks\chunks_v2new_256.jsonl --emb .\out\data\emb\emb_v2new.npy ^
        --tag v2new_subq
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results" / "data"
MODEL = Path(r"D:\models\modelscope\models\BAAI--bge-reranker-v2-m3\snapshots\master")
TOP_N = 20
TOP_K = 5
MODES = {"base3": 3, "base4": 4, "rr": 0}


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def merge(keep: int, subs: list[list[int]], baseline: list[int], limit: int) -> list[int]:
    """先保 baseline 前 keep 条，再让子问题轮流补；不足 limit 用 baseline 补齐。"""
    picked: list[int] = []
    seen: set[int] = set()
    for index in baseline[:keep]:
        seen.add(index)
        picked.append(index)

    depth = 0
    while len(picked) < limit and any(depth < len(items) for items in subs):
        for items in subs:
            if depth < len(items) and items[depth] not in seen:
                seen.add(items[depth])
                picked.append(items[depth])
                if len(picked) == limit:
                    break
        depth += 1

    for index in baseline:
        if len(picked) == limit:
            break
        if index not in seen:
            seen.add(index)
            picked.append(index)
    return picked[:limit]


def main() -> None:
    ap = argparse.ArgumentParser(description="拆子问题 vs 整句，多合并策略同跑对照")
    ap.add_argument("--chunks", type=Path, required=True)
    ap.add_argument("--emb", type=Path, required=True)
    ap.add_argument("--gold", type=Path, default=ROOT / "gold" / "qa.csv")
    ap.add_argument("--table-qids", default="docA", help="哪些题算表格题；传 none 关掉")
    ap.add_argument("--tag", default="subq", help="产物前缀：results/data/hits_<tag>_<档>.csv")
    ap.add_argument("--per-sub-top-k", type=int, default=3, help="每个子问题取几条进合并池")
    ap.add_argument("--top-n", type=int, default=TOP_N)
    ap.add_argument("--model", type=Path, default=MODEL)
    args = ap.parse_args()

    p5 = load_module("p5_bm25", "p5_bm25.py")
    sq = load_module("split_question", "split_question.py")

    records = [json.loads(line) for line in args.chunks.open(encoding="utf-8")]
    vectors = np.load(args.emb)
    if len(records) != len(vectors):
        raise SystemExit(f"块 {len(records)} 条，向量 {len(vectors)} 行，对不上")

    rows = [row for row in csv.DictReader(args.gold.open(encoding="utf-8-sig"))
            if row["type"] != "refuse"]
    if args.table_qids == "docA":
        table_qids = p5.TABLE_PAGE_QIDS
    elif args.table_qids.lower() == "none":
        table_qids = set()
    else:
        table_qids = {q.strip() for q in args.table_qids.split(",") if q.strip()}

    print(f"块 {len(records)}，向量 {vectors.shape}", flush=True)
    index = p5.build_index([p5.tokenize(record["text"]) for record in records])
    print("BM25 索引建好", flush=True)

    plans = [(row, sq.split_question(row["question"])) for row in rows]
    flat = [row["question"] for row in rows]
    for _, sub in plans:
        if sub:
            flat.extend(sub)
    print(f"题 {len(rows)} 道，其中拆开 {sum(1 for _, s in plans if s)} 道；"
          f"待编码问句 {len(flat)} 条", flush=True)

    from sentence_transformers import SentenceTransformer, CrossEncoder
    import torch

    bi_model = SentenceTransformer(r"D:\models\bge-m3", device="cpu")
    q_vecs = bi_model.encode(flat, normalize_embeddings=True, batch_size=8,
                             show_progress_bar=False)
    reranker = CrossEncoder(str(args.model), device="cuda", max_length=512,
                            automodel_args={"torch_dtype": torch.float16})
    print("两个模型就绪", flush=True)

    vec_of: dict[str, np.ndarray] = {}
    for text, vec in zip(flat, q_vecs):
        vec_of.setdefault(text, vec)

    def retrieve(question: str, take: int) -> list[int]:
        q_vec = vec_of[question]
        combined = p5.ALPHA * p5.minmax(vectors @ q_vec) + \
            (1 - p5.ALPHA) * p5.minmax(p5.bm25_scores(index, p5.tokenize(question)))
        coarse = np.argsort(-combined)[: args.top_n]
        scores = np.asarray(reranker.predict(
            [(question, records[int(i)]["text"]) for i in coarse], batch_size=8), dtype=np.float32)
        return [int(i) for i in coarse[np.argsort(-scores)][:take]]

    def blank_stats() -> dict:
        return {"single": [0, 0], "cross": [0, 0], "table": [0, 0], "total": [0, 0], "top1": 0}

    all_stats = {name: blank_stats() for name in ["base", *MODES]}
    all_rows: dict[str, list[dict]] = {name: [] for name in ["base", *MODES]}

    def record(name: str, row: dict, order: list[int], subs: list[str],
               per_sub: list[list[int]]) -> None:
        hit, rank, cov = p5.judge(row, records, np.asarray(order))
        stats = all_stats[name]
        stats[row["type"]][0] += hit
        stats[row["type"]][1] += 1
        stats["total"][0] += hit
        stats["total"][1] += 1
        stats["top1"] += 1 if rank == 1 else 0
        if row["qid"] in table_qids:
            stats["table"][0] += hit
            stats["table"][1] += 1
        all_rows[name].append({
            "qid": row["qid"], "type": row["type"], "hit": hit, "rank": rank,
            "covered_pages": cov, "pages": row["page"],
            "top5_ids": "|".join(records[i]["chunk_id"] for i in order),
            "top5_pages": "|".join(f"{records[i]['page_start']}-{records[i]['page_end']}"
                                   for i in order),
            "split": 1 if subs else 0, "n_sub": len(subs),
            "sub_questions": " || ".join(subs),
            "sub_top1_pages": "|".join(str(records[items[0]]["page_start"])
                                       for items in per_sub if items),
        })

    diffs: dict[str, list[str]] = {name: [] for name in MODES}

    for row, subs in plans:
        baseline = retrieve(row["question"], TOP_K)
        per_sub = [retrieve(sub, args.per_sub_top_k) for sub in subs] if subs else []
        record("base", row, baseline, [], [])
        for name, keep in MODES.items():
            order = merge(keep, per_sub, baseline, TOP_K) if subs else baseline
            record(name, row, order, subs or [], per_sub)
            base = all_rows["base"][-1]
            now = all_rows[name][-1]
            if (base["hit"], base["rank"]) != (now["hit"], now["rank"]):
                diffs[name].append(
                    f"{row['qid']:>4} 答案 {row['page']:>7}  "
                    f"基线 {base['hit']}/{base['rank']} [{base['top5_pages']}]  →  "
                    f"{name} {now['hit']}/{now['rank']} [{now['top5_pages']}]")

    for name, data in all_rows.items():
        path = RESULTS / f"hits_{args.tag}_{name}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(data[0].keys()))
            writer.writeheader()
            writer.writerows(data)

    def line(name: str) -> str:
        stats = all_stats[name]
        total = stats["total"]
        return (f"{name:<7}{total[0]}/{total[1]} = {total[0] / total[1]:.3f}"
                f"   Top1 {stats['top1']}/{total[1]}"
                f"   single {stats['single'][0]}/{stats['single'][1]}"
                f"｜cross {stats['cross'][0]}/{stats['cross'][1]}"
                f"｜表格 {stats['table'][0]}/{stats['table'][1]}")

    print("\n=== 四档对照（同一批块、同一批题）===")
    for name in ["base", *MODES]:
        print(line(name))

    for name in MODES:
        print(f"\n-- 差异：base → {name} --")
        print("\n".join("  " + item for item in diffs[name]) or "  无")
    print(f"\n明细 → {RESULTS}\\hits_{args.tag}_*.csv")


if __name__ == "__main__":
    main()
