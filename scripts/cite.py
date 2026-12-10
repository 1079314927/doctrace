"""R2 第一步：拿 R3 的 top-5 当上下文，问模型，收集它的 JSON 输出。

不做任何评判，只负责：
  1. 取 20 条问题（12 single + 8 cross）
  2. 拼上下文（每块前面标 chunk_id）
  3. 调 DeepSeek，要 JSON
  4. 原样落盘到 out/cite_raw.jsonl，解析失败也照存
"""
import argparse
import csv
import json
import time
from pathlib import Path

from chunk_window import ChunkWindow
from llm_client import chat

ROOT = Path(__file__).resolve().parents[1]
CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2_256.jsonl"
HITS = ROOT / "results" / "data" / "hits_v2_bm25.csv"
QA = ROOT / "gold" / "qa.csv"
PROMPT = ROOT / "scripts" / "prompt.txt"
OUT = ROOT / "out" / "checks" / "cite_raw.jsonl"


def load_hits(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def load_questions(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return {row["qid"]: row for row in csv.DictReader(fh)}


def check_alignment(hits, chunks):
    """核对命中清单和切块文件是不是同一次切块出来的。

    为什么需要这道检查：chunk_id 只是顺序编号（c0001、c0002…），不是内容指纹。
    平铺切 398 块、结构化切 405 块，编号都从 c0001 排起，所以拿平铺版的
    hits 去配结构化块，每个 id 都「存在」，却能取到完全不相干的段落——
    模型只能说「未提及」，而脚本一声不响。用页码做交叉校验能直接抓住这种错配。
    """
    bad = []
    for rec in hits:
        ids = (rec.get("top5_ids") or "").split("|")
        pages = (rec.get("top5_pages") or "").split("|")
        if len(ids) != len(pages):
            continue
        for cid, pg in zip(ids, pages):
            chunk = chunks.get(cid)
            if chunk is None:
                bad.append(f"{rec['qid']}:{cid} 不在切块文件里")
                continue
            try:
                lo, hi = (int(x) for x in pg.split("-"))
                cs, ce = int(chunk["page_start"]), int(chunk["page_end"])
            except (ValueError, KeyError):
                continue
            if ce < lo or cs > hi:
                bad.append(f"{rec['qid']}:{cid} 记为 {pg} 页，块实际在 {cs}-{ce} 页")
    return bad


def build_context(ids, win):
    """把五块拼成上下文。半行开头的块，先把行首补上——不补，模型只看得到
    `2.9｜2025年=3.2`，不知道这两个数是谁的。"""
    parts = []
    for cid in ids:
        chunk = win.by_id.get(cid)
        if chunk is None:
            print(f"  [warn] {cid} 不在切块文件里，跳过")
            continue
        parts.append(f"[{cid}] {win.context_text(cid)}")
    return "\n\n".join(parts)


def parse_json(text):
    """模型偶尔会在 JSON 外面包一层 ``` 或加一句废话，尽量剥掉。"""
    raw = text.strip()
    if "```" in raw:
        raw = raw.split("```")[2] if raw.count("```") >= 3 else raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())


def main():
    ap = argparse.ArgumentParser(description="R2 第一步：拿 top-5 当上下文问模型，收集 JSON 输出")
    ap.add_argument("--chunks", type=Path, default=CHUNKS,
                    help="切块文件。默认平铺 398 块版；用结构化版传 chunks_v2new_256.jsonl")
    ap.add_argument("--hits", type=Path, default=HITS,
                    help="命中明细，决定抽哪 20 题、以及每题给哪五块")
    ap.add_argument("--out", type=Path, default=OUT, help="输出 jsonl")
    ap.add_argument("--skip-align-check", action="store_true",
                    help="跳过页码交叉校验（仅在明知要跨套跑的时候用）")
    args = ap.parse_args()

    win = ChunkWindow(args.chunks)
    chunks = win.by_id
    hits = load_hits(args.hits)
    questions = load_questions(QA)
    system_prompt = PROMPT.read_text(encoding="utf-8")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    print(f"切块：{args.chunks.name}（{len(chunks)} 块）")

    if not args.skip_align_check:
        bad = check_alignment(hits, chunks)
        if bad:
            print(f"\n[错配] 命中清单 {args.hits.name} 和切块 {args.chunks.name} 对不上，共 {len(bad)} 处：")
            for line in bad[:5]:
                print("  " + line)
            raise SystemExit(
                "\n命中清单必须用同一次切块算出来的那份（结构化块配结构化 hits）。"
                "\n如果确认要跨套跑，加 --skip-align-check。"
            )

    singles = sorted(r["qid"] for r in hits if r["type"] == "single")
    crosses = sorted(r["qid"] for r in hits if r["type"] == "cross")
    picked = singles[:12] + crosses
    print(f"抽题：single {len(singles[:12])} 条、cross {len(crosses)} 条，共 {len(picked)} 条")

    ok = fail = 0
    t0 = time.time()
    with args.out.open("w", encoding="utf-8") as fh:
        for idx, qid in enumerate(picked, 1):
            row = next(r for r in hits if r["qid"] == qid)
            ids = row["top5_ids"].split("|")
            question = questions[qid]["question"]
            context = build_context(ids, win)

            messages = [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": f"## 上下文\n\n{context}\n\n## 问题\n\n{question}",
                },
            ]

            record = {"qid": qid, "question": question, "chunk_ids": ids}
            prefixes = {cid: win.row_prefix(cid) for cid in ids if win.row_prefix(cid)}
            if prefixes:
                record["prefix_applied"] = prefixes   # 留痕：这块补过行首，核对时别当成原文
            try:
                answer_text = chat(
                    messages,
                    model="deepseek-chat",
                    temperature=0.3,
                    response_format={"type": "json_object"},
                )
                record["raw"] = answer_text
                try:
                    parsed = parse_json(answer_text)
                    record["parsed"] = parsed
                    record["parse_ok"] = 1
                    ok += 1
                except json.JSONDecodeError as exc:
                    record["parse_error"] = str(exc)
                    record["parse_ok"] = 0
                    fail += 1
            except Exception as exc:  # 网络/额度问题也要留痕，不能吞
                record["call_error"] = f"{type(exc).__name__}: {exc}"
                record["parse_ok"] = 0
                fail += 1

            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"[{idx:02d}/{len(picked)}] {qid} parse_ok={record['parse_ok']}")

    cost = time.time() - t0
    print(f"\n完成：解析成功 {ok}、失败 {fail}、耗时 {cost:.1f} 秒")
    print(f"输出：{args.out}")


if __name__ == "__main__":
    main()
