r"""二期 M2：把 M1 的逐题结果整理成可复核的评测表。

输入三份：
  gold\qa_phase2.csv          金标（答案、引文、块号、页码）
  results\data\answer_phase2.csv  M1 逐题结果（判分、引文分、延迟）
  out\checks\answer_raw.jsonl     原始输出（引用了哪些块）

输出：
  results\data\answer_phase2_eval.csv  逐题评测表（带 BOM，Excel 直接开）
  终端打印汇总与六条验收线的对照

为什么单列「引用页」：引文逐字对得上，只证明这句话在这块里；页码是否落在金标答案页，
才能看出「引用的是不是答这一题的那一页」。两者分开看，问题才定位得清。

用法：
    & .\.venv-doctrace\Scripts\python.exe .\scripts\eval_phase2.py
"""

from __future__ import annotations

import csv
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GOLD = ROOT / "gold" / "qa_phase2.csv"
ANS = ROOT / "results" / "data" / "answer_phase2.csv"
RAW = ROOT / "out" / "checks" / "answer_raw.jsonl"
CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2new_256.jsonl"
OUT = ROOT / "results" / "data" / "answer_phase2_eval.csv"
THRESHOLD = 90


def load_pages() -> dict[str, int]:
    pages = {}
    with CHUNKS.open(encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            pages[rec["chunk_id"]] = rec["page_start"]
    return pages


def main() -> None:
    pages = load_pages()
    ans = {r["qid"]: r for r in csv.DictReader(ANS.open(encoding="utf-8-sig"))}
    raw = {}
    with RAW.open(encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            raw[rec["qid"]] = rec
    gold = list(csv.DictReader(GOLD.open(encoding="utf-8-sig")))

    out_rows = []
    for g in gold:
        qid = g["qid"]
        a = ans[qid]
        parsed = raw.get(qid, {}).get("parsed") or {}
        cites = [c for c in (parsed.get("citations") or []) if isinstance(c, dict)]
        cited_ids = [str(c.get("chunk_id")) for c in cites]
        cited_pages = sorted({pages[c] for c in cited_ids if c in pages})
        gold_pages = sorted({int(p) for p in g["pages"].split("|") if p.strip()})
        hit = bool(set(cited_pages) & set(gold_pages)) if cited_pages else None
        min_score = a["min_score"]
        cite_pass = ""
        if cites and min_score not in ("", "-"):
            cite_pass = "是" if float(min_score) >= THRESHOLD else "否"
        out_rows.append({
            "qid": qid,
            "kind": g["kind"],
            "verdict": a["status"],
            "question": g["question"],
            "gold_answer": g["gold_answer"],
            "model_answer": a["model_answer"],
            "cite_n": len(cites),
            "cite_min": min_score,
            "cite_pass": cite_pass,
            "cite_pages": "|".join(str(p) for p in cited_pages),
            "gold_pages": "|".join(str(p) for p in gold_pages),
            "page_hit": "" if hit is None else ("是" if hit else "否"),
            "numbers_missing": a["missing_numbers"],
            "retried": a["retried"],
            "latency_s": a["latency_s"],
            "subq": a["sub_questions"],
            "note": "；".join(x for x in (a["issues"], g["note"]) if x),
        })

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)

    ans_rows = [r for r in out_rows if r["kind"] == "answerable"]
    un_rows = [r for r in out_rows if r["kind"] != "answerable"]
    correct = sum(r["verdict"] == "correct" for r in ans_rows)
    wrong = sum(r["verdict"] == "wrong" for r in ans_rows)
    refused = sum(r["verdict"] == "refused_wrong" for r in ans_rows)
    downgrade = sum(r["verdict"] == "downgrade" for r in ans_rows)
    un_refused = sum(r["verdict"] == "refused_correct" for r in un_rows)
    un_answered = len(un_rows) - un_refused

    cite_q = [r for r in out_rows if r["cite_pass"]]
    cite_pass_n = sum(r["cite_pass"] == "是" for r in cite_q)
    page_q = [r for r in ans_rows if r["page_hit"]]
    page_hit_n = sum(r["page_hit"] == "是" for r in page_q)
    caught = sum(r["numbers_missing"] not in ("", "[]") for r in out_rows)
    lat = [float(r["latency_s"]) for r in out_rows]

    print("=== 二期 M1 评测汇总 ===")
    print(f"可答 {len(ans_rows)}：正确 {correct}，错误 {wrong}，误拒 {refused}，降级 {downgrade}")
    print(f"不可答 {len(un_rows)}：正确拒答 {un_refused}，硬答 {un_answered}")
    print(f"引文闸门：{cite_pass_n}/{len(cite_q)} 题全部引文 ≥{THRESHOLD}")
    print(f"引用页命中金标页：{page_hit_n}/{len(page_q)} 题（可答）")
    print(f"被闸门拦下的数字：{caught} 题")
    print(f"延迟：平均 {statistics.mean(lat):.2f} 秒，最长 {max(lat):.1f} 秒")

    checks = [
        ("答案正确率 ≥17/20", correct, 17),
        ("不可答拒答 ≥9/10", un_refused, 9),
        ("可答误拒 ≤2/20", refused, 2),
        ("引文通过率 ≥95%", cite_pass_n, len(cite_q) * 0.95),
        ("引文外数字 0 题", caught, 0),
        ("单题 ≤8 秒", max(lat), 8),
    ]
    print("\n=== 六条验收线 ===")
    for name, got, line in checks:
        if "≤" in name:
            ok = got <= line
        else:
            ok = got >= line
        print(f"{'过' if ok else '未过'}  {name}：{got}")

    print(f"\n逐题表 → {OUT}")
    wrongs = [r for r in out_rows if r["verdict"] in ("wrong", "refused_wrong", "downgrade")]
    for r in wrongs:
        print(f"  错题 {r['qid']}：{r['note'][:120]}")


if __name__ == "__main__":
    main()
