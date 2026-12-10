"""R2 第一步：拿 R3 的 top-5 当上下文，问模型，收集它的 JSON 输出。

不做任何评判，只负责：
  1. 取 20 条问题（12 single + 8 cross）
  2. 拼上下文（每块前面标 chunk_id）
  3. 调 DeepSeek，要 JSON
  4. 原样落盘到 out/cite_raw.jsonl，解析失败也照存
"""
import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, r"D:\Code\fastapi-learn\eval")
from llm_client import chat  # noqa: E402

CHUNKS = ROOT / "out" / "data" / "chunks" / "chunks_v2_256.jsonl"
HITS = ROOT / "results" / "data" / "hits_v2_bm25.csv"
QA = ROOT / "gold" / "qa.csv"
PROMPT = ROOT / "scripts" / "prompt.txt"
OUT = ROOT / "out" / "checks" / "cite_raw.jsonl"


def load_chunks():
    index = {}
    with CHUNKS.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            index[obj["chunk_id"]] = obj
    return index


def load_hits():
    with HITS.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def load_questions():
    with QA.open(encoding="utf-8-sig", newline="") as fh:
        return {row["qid"]: row for row in csv.DictReader(fh)}


def build_context(ids, chunks):
    parts = []
    for cid in ids:
        chunk = chunks.get(cid)
        if chunk is None:
            print(f"  [warn] {cid} 不在切块文件里，跳过")
            continue
        parts.append(f"[{cid}] {chunk['text']}")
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
    chunks = load_chunks()
    hits = load_hits()
    questions = load_questions()
    system_prompt = PROMPT.read_text(encoding="utf-8")

    singles = sorted(r["qid"] for r in hits if r["type"] == "single")
    crosses = sorted(r["qid"] for r in hits if r["type"] == "cross")
    picked = singles[:12] + crosses
    print(f"抽题：single {len(singles[:12])} 条、cross {len(crosses)} 条，共 {len(picked)} 条")

    ok = fail = 0
    t0 = time.time()
    with OUT.open("w", encoding="utf-8") as fh:
        for idx, qid in enumerate(picked, 1):
            row = next(r for r in hits if r["qid"] == qid)
            ids = row["top5_ids"].split("|")
            question = questions[qid]["question"]
            context = build_context(ids, chunks)

            messages = [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": f"## 上下文\n\n{context}\n\n## 问题\n\n{question}",
                },
            ]

            record = {"qid": qid, "question": question, "chunk_ids": ids}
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
    print(f"输出：{OUT}")


if __name__ == "__main__":
    main()
