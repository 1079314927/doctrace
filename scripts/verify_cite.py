"""R2 第二步：把模型给的 quote 拿回原文比对，算匹配分。

判定规则照 1.12：
  - 单条 citation 的归一化匹配分 ≥ 90 → 这条算「逐字匹配成功」
  - 一道题的所有 citation 都成功，这道题才算过
  - 逐字匹配率 = 过的题数 / 20

归一化做三件事：NFKC（全半角统一）、去空白、去标点类别字符。
另外同时算一个「不归一化」的分数作对照，用来看归一化救回了多少条。
"""
import argparse
import csv
import json
import re
import unicodedata
from pathlib import Path

from rapidfuzz import fuzz

from chunk_window import ChunkWindow

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "out" / "checks" / "cite_raw.jsonl"
CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2_256.jsonl"
OUT = ROOT / "results" / "cite.csv"
STATS = ROOT / "results" / "data" / "cite-stats.txt"

THRESHOLD = 90


def normalize(text):
    """NFKC 统一全半角，再丢掉空白、标点、控制字符，只留字母数字汉字。"""
    text = unicodedata.normalize("NFKC", text)
    kept = []
    for ch in text:
        if unicodedata.category(ch)[0] in ("P", "Z", "C"):
            continue
        kept.append(ch)
    return "".join(kept)


def load_raw(path: Path):
    records = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def score_pair(quote, chunk, win, cid):
    """返回（计分分，原始分，窗口分，单块分）。

    计分分取三处里的最高值：块正文、块 raw_text、以及「行首补丁 + 块正文」的窗口。
    第三个是为了认「跨重叠区」的引用——表行被切块重叠切开时，一句完整的话会落在
    两块的交界上，单看这一块永远对不上，但把补丁接回去就是原文。
    """
    q_norm = normalize(quote)
    if not q_norm:
        return 0.0, 0.0, 0.0, 0.0
    text_norm = normalize(chunk["text"])
    raw_norm = normalize(chunk["raw_text"])
    single = max(fuzz.partial_ratio(q_norm, text_norm), fuzz.partial_ratio(q_norm, raw_norm))

    frag = win.row_prefix(cid)
    window = fuzz.partial_ratio(q_norm, normalize(frag + win.body(chunk["text"]))) if frag else single

    raw_score = max(fuzz.partial_ratio(quote, chunk["text"]), fuzz.partial_ratio(quote, chunk["raw_text"]))
    return float(max(single, window)), float(raw_score), float(window), float(single)


def main():
    ap = argparse.ArgumentParser(description="R2 第二步：把 quote 拿回原文比对，算逐字匹配率")
    ap.add_argument("--raw", type=Path, default=RAW, help="cite.py 的产物 jsonl")
    ap.add_argument("--chunks", type=Path, default=CHUNKS,
                    help="比对用的切块文件，要和 cite.py 那次用的同一套")
    ap.add_argument("--out", type=Path, default=OUT, help="逐条明细 csv")
    ap.add_argument("--stats", type=Path, default=STATS, help="统计文本输出路径")
    args = ap.parse_args()

    win = ChunkWindow(args.chunks)
    chunks = win.by_id
    records = load_raw(args.raw)
    rows = []
    per_q = []

    for rec in records:
        qid = rec["qid"]
        parsed = rec.get("parsed") or {}
        citations = parsed.get("citations") or []
        answers = parsed.get("answer") or []

        if not rec.get("parse_ok") or not citations:
            per_q.append({"qid": qid, "n_cite": 0, "passed": 0, "reason": "解析失败或无 citation"})
            continue

        # 检查 answer 里的 citation 序号有没有越界（编造序号型）
        idx_oob = sum(
            1 for a in answers
            if isinstance(a.get("citation"), int) and not (1 <= a["citation"] <= len(citations))
        )
        # 检查 chunk_id 是不是编的（不在给出的 top-5 里）
        fake_ids = [c.get("chunk_id") for c in citations if c.get("chunk_id") not in rec["chunk_ids"]]

        scores = []
        for i, cite in enumerate(citations, 1):
            cid = cite.get("chunk_id")
            quote = cite.get("quote") or ""
            chunk = chunks.get(cid)
            cross = 0
            if chunk is None:
                norm_s = raw_s = 0.0
                exists = 0
            else:
                norm_s, raw_s, window_s, single_s = score_pair(quote, chunk, win, cid)
                exists = 1
                # 跨块：单看这一块过不了线，接上上一块的行首才过线
                if window_s >= THRESHOLD > single_s:
                    cross = 1
            scores.append(norm_s)
            rows.append({
                "qid": qid,
                "citation_idx": i,
                "chunk_id": cid,
                "chunk_exists": exists,
                "score_norm": round(norm_s, 1),
                "score_raw": round(raw_s, 1),
                "cross_chunk": cross,
                "quote_head": quote[:30],
            })

        passed = 1 if all(s >= THRESHOLD for s in scores) else 0
        per_q.append({
            "qid": qid,
            "n_cite": len(citations),
            "passed": passed,
            "min_score": round(min(scores), 1),
            "idx_out_of_range": idx_oob,
            "fake_chunk_ids": fake_ids,
        })

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "qid", "citation_idx", "chunk_id", "chunk_exists",
            "score_norm", "score_raw", "cross_chunk", "quote_head",
        ])
        writer.writeheader()
        writer.writerows(rows)

    # ---- 统计 ----
    all_scores = [r["score_norm"] for r in rows]
    buckets = {"90-100": 0, "70-89": 0, "below70": 0}
    for s in all_scores:
        if s >= 90:
            buckets["90-100"] += 1
        elif s >= 70:
            buckets["70-89"] += 1
        else:
            buckets["below70"] += 1

    passed_q = sum(1 for q in per_q if q["passed"] == 1)
    rate = passed_q / len(records) if records else 0

    # 归一化救回：原始分 < 90 但归一化后 ≥ 90
    rescued = sum(1 for r in rows if r["score_raw"] < 90 <= r["score_norm"])
    # 归一化拉低：原始 ≥90 但归一化 <90（理论上少见）
    hurt = sum(1 for r in rows if r["score_norm"] < 90 <= r["score_raw"])

    lines = []
    lines.append(f"题目数：{len(records)}")
    lines.append(f"citation 总数：{len(rows)}")
    lines.append(f"逐字匹配率（题级）：{passed_q}/{len(records)} = {rate:.3f}")
    lines.append(f"通过线：≥{THRESHOLD} 分；本题线 0.80")
    lines.append("")
    lines.append("单条 citation 匹配分分布：")
    for k, v in buckets.items():
        lines.append(f"  {k}: {v}")
    lines.append("")
    lines.append(f"归一化救回（原始 <90，归一化 ≥90）：{rescued} 条")
    lines.append(f"归一化拉低（原始 ≥90，归一化 <90）：{hurt} 条")
    cross_rows = [r for r in rows if r.get("cross_chunk") == 1]
    lines.append(f"跨块引用（单块过不了线、接上行首才过线）：{len(cross_rows)} 条")
    for r in cross_rows:
        lines.append(f"  {r['qid']} #{r['citation_idx']} {r['chunk_id']}  {r['quote_head']}")
    lines.append("")
    lines.append("逐题明细：")
    for q in per_q:
        if q["passed"] == 1:
            lines.append(f"  {q['qid']}  PASS  cite={q['n_cite']}  min={q['min_score']}")
        else:
            note = q.get("reason", "")
            extra = ""
            if q.get("idx_out_of_range"):
                extra += f" 序号越界={q['idx_out_of_range']}"
            if q.get("fake_chunk_ids"):
                extra += f" 编造chunk_id={q['fake_chunk_ids']}"
            lines.append(f"  {q['qid']}  FAIL  cite={q['n_cite']}  min={q.get('min_score')}{note}{extra}")

    text = "\n".join(lines)
    args.stats.parent.mkdir(parents=True, exist_ok=True)
    args.stats.write_text(text, encoding="utf-8")
    print(text)
    print(f"\n明细：{args.out}")


if __name__ == "__main__":
    main()
