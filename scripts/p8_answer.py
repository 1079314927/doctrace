r"""二期 M1：答案生成 + 引用闸门（先跑数，不动页面）。

做法：
  1. 检索沿用一期现行链路（结构化块 + BM25 + 精排 + 多目标拆句），取前五；
  2. 拼上下文时用 `chunk_window.context_text()`，表行缺行首的补上；
  3. 调模型输出 JSON（answer + citations），prompt 见 `scripts\prompt_answer.txt`；
  4. 闸门三条：
     - 每条 quote 在对应块里逐字比，≥90 分才过（复用 verify_cite 的口径）；
     - 每个 answer 句子必须挂 citation，序号不许越界，chunk_id 不许编；
     - answer 里的每个数字必须在 quote 里逐字出现；
  5. 不过就回喂失败原因重试一次；再不过就降级（答案不展示，只留位置）。

判分：`gold\qa_phase2.csv` 里每题带关键点，答案里关键点全中才算对；不可答题只认
「文档中未提及相关内容」。

用法：
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p8_answer.py
    # 只跑前几题看看通路
    & .\.venv-doctrace\Scripts\python.exe .\scripts\p8_answer.py --limit 3
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import chain  # noqa: E402  复用现行检索链路，避免两套口径各写一份
import answer_core as ac  # noqa: E402  答案生成与闸门和结果页共用
from answer_core import THRESHOLD, keep_text  # noqa: E402
from chunk_window import ChunkWindow  # noqa: E402

CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2new_256.jsonl"
EMB = ROOT / "out" / "data" / "emb" / "emb_v2new.npy"
GOLD = ROOT / "gold" / "qa_phase2.csv"
PROMPT = SCRIPTS / "prompt_answer.txt"
OUT = ROOT / "results" / "data" / "answer_phase2.csv"
RAW = ROOT / "out" / "checks" / "answer_raw.jsonl"
THRESHOLD = 90

# 判分用的关键点（人工从原文核过）：全中才算对。数字不带单位，避免「65% / 65」两种写法打架
KEY_CHECKS = {
    "s01": ["65"], "s02": ["12"], "s03": ["10"], "s04": ["5.5"], "s05": ["6.5"],
    "s06": ["56"], "s07": ["60"], "s08": ["92"], "s09": ["90"], "s10": ["8%"],
    "s11": ["国家实验室"],
    "s12": ["云计算", "大数据", "物联网", "工业互联网", "区块链", "人工智能", "虚拟现实", "增强现实"],
    "c01": ["56", "10%"],
    "c02": ["60", "92"],
    "c03": ["7%", "8%"],
    "c04": ["13亿", "95"],
    "c05": ["云计算", "大数据", "物联网", "工业互联网", "区块链", "人工智能", "虚拟现实",
            "新一代信息技术", "生物技术", "新能源", "新材料", "高端装备", "新能源汽车",
            "绿色环保", "航空航天", "海洋装备"],
    "c06": ["全面取消", "吸纳农业转移人口落户数量", "保障性住房规模"],
    "c07": ["10.75", "6.5"],
    "c08": ["1岁", "3.2"],
}


def main() -> None:
    ap = argparse.ArgumentParser(description="二期 M1：答案生成 + 引用闸门")
    ap.add_argument("--gold", type=Path, default=GOLD)
    ap.add_argument("--chunks", type=Path, default=CHUNKS)
    ap.add_argument("--emb", type=Path, default=EMB)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--raw", type=Path, default=RAW)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题（0 = 全跑）")
    ap.add_argument("--qid", default="", help="只跑指定题号，逗号分隔，如 s12,c05")
    ap.add_argument("--api-key", default=None, help="默认读 LLM_API_KEY")
    args = ap.parse_args()

    win = ChunkWindow(args.chunks)
    recs = win.records
    vecs = np.load(args.emb)
    if len(recs) != len(vecs):
        raise SystemExit(f"块 {len(recs)} 条、向量 {len(vecs)} 行，对不上")

    import bm25 as bm
    from sentence_transformers import SentenceTransformer

    index = bm.build_index([bm.tokenize(rec["text"]) for rec in recs])
    model = SentenceTransformer(r"D:\models\bge-m3", device="cpu")
    prompt = PROMPT.read_text(encoding="utf-8")
    print(f"块 {len(recs)}，向量 {vecs.shape}，检索链路就绪", flush=True)

    rows = list(csv.DictReader(args.gold.open(encoding="utf-8-sig")))
    if args.qid:
        wanted = {q.strip() for q in args.qid.split(",") if q.strip()}
        rows = [r for r in rows if r["qid"] in wanted]
    if args.limit:
        rows = rows[: args.limit]

    out_rows, raw_records = [], []
    stats = {"answerable": {"correct": 0, "wrong": 0, "refused": 0, "downgrade": 0},
             "unanswerable": {"refused": 0, "answered": 0},
             "cite_pass": 0, "cite_total": 0, "numbers_caught": 0,
             "latency": [], "retry": 0}

    for n, row in enumerate(rows, 1):
        qid, kind, question = row["qid"], row["kind"], row["question"]
        started = time.time()

        order, _, _, _, subs = chain.rank_chunks(question, recs, vecs, model, index)
        res = ac.generate(question, order, recs, win, prompt)
        order = res.order
        raw, parsed = res.raw, res.parsed
        ok, refused = res.ok, res.refused
        detail = {"issues": res.issues, "scores": res.scores, "cross": res.cross,
                  "missing_numbers": res.missing_numbers}
        retried = res.retried
        if retried:
            stats["retry"] += 1

        texts = [str(a.get("text", "")) for a in (parsed or {}).get("answer", [])
                 if isinstance(a, dict)] if parsed else []
        answer_text = "".join(texts)
        cited = bool((parsed or {}).get("citations"))
        latency = time.time() - started
        stats["latency"].append(latency)

        if refused:
            status = "refused_correct" if kind == "unanswerable" else "refused_wrong"
        elif not ok:
            status = "downgrade"
        elif kind == "unanswerable":
            status = "wrong"  # 不可答题却给了带引文的答案
        else:
            keys = KEY_CHECKS.get(qid, [])
            status = "correct" if all(k in keep_text(answer_text) for k in keys) else "wrong"

        if kind == "answerable":
            if status == "correct":
                stats["answerable"]["correct"] += 1
            elif status == "refused_wrong":
                stats["answerable"]["refused"] += 1
            elif status == "downgrade":
                stats["answerable"]["downgrade"] += 1
            else:
                stats["answerable"]["wrong"] += 1
        else:
            if status == "refused_correct":
                stats["unanswerable"]["refused"] += 1
            else:
                stats["unanswerable"]["answered"] += 1

        if not refused and cited:
            stats["cite_total"] += 1
            if ok:
                stats["cite_pass"] += 1
        if detail["missing_numbers"]:
            stats["numbers_caught"] += 1

        note = "；".join(detail["issues"][:2]) or ("拒答" if refused else "")
        print(f"[{n}/{len(rows)}] {qid:<4} {status:<16} 引文{len(detail['scores'])}条 "
              f"最低{min(detail['scores']) if detail['scores'] else '-'} "
              f"{latency:.1f}s {'重试 ' if retried else ''}{note}", flush=True)

        out_rows.append({
            "qid": qid, "kind": kind, "question": question, "gold": row["gold_answer"],
            "model_answer": answer_text, "status": status,
            "cite_count": len(detail["scores"]),
            "min_score": round(min(detail["scores"]), 1) if detail["scores"] else "",
            "cross_chunk": detail["cross"], "missing_numbers": "|".join(detail["missing_numbers"]),
            "retried": int(retried), "latency_s": round(latency, 1),
            "issues": note, "sub_questions": " || ".join(subs),
        })
        raw_records.append({"qid": qid, "raw": raw, "parsed": parsed, "chunk_ids":
                            [recs[i]["chunk_id"] for i in order]})

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)
    args.raw.parent.mkdir(parents=True, exist_ok=True)
    with args.raw.open("w", encoding="utf-8") as fh:
        for rec in raw_records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    a, u = stats["answerable"], stats["unanswerable"]
    print("\n=== 二期 M1 基线 ===")
    print(f"可答 20：正确 {a['correct']}，错误 {a['wrong']}，误拒 {a['refused']}，降级 {a['downgrade']}")
    print(f"不可答 10：正确拒答 {u['refused']}，硬答 {u['answered']}")
    if stats["cite_total"]:
        print(f"引文闸门：{stats['cite_pass']}/{stats['cite_total']} 题全部引文 ≥{THRESHOLD}")
    print(f"被闸门拦下的数字：{stats['numbers_caught']} 题")
    print(f"平均耗时：{sum(stats['latency']) / len(stats['latency']):.1f} 秒（含检索+生成）")
    print(f"明细 → {args.out}")


if __name__ == "__main__":
    main()
