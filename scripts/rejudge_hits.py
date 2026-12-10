r"""重算命中判定：把 hint 拆成多关键词，并给出两套口径。

背景：p3_embed_retrieve.py 的 judge() 把 chunk_hint 整串当一个词比，
遇到 cross 题的 "5G|数字经济核心产业" 必然匹配失败，导致 cross 全判 0。
这里不改检索结果，只改判定，基于已存的 top5_ids 重算。

两套口径：
- 严格：块覆盖答案页，且块内含该页对应的关键词之一
- 宽松：块覆盖答案页（页是最硬的证据，关键词只做辅助）

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\rejudge_hits.py
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results" / "data"
OUT = ROOT / "out"
TABLE_PAGE_QIDS = {"s01", "s02", "s03", "s04", "s05", "s10", "s12", "s14", "s20",
                   "c01", "c03", "c04", "c05", "c07", "c08"}


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", text)


def keywords(hint: str) -> list[str]:
    """hint 可能是 'A|B' 或 'A B'，拆成关键词列表。"""
    parts = re.split(r"[|｜]", hint)
    result: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        result.append(normalize(part))
        # 空格分隔的复合词再拆一层
        words = [normalize(w) for w in part.split() if w.strip()]
        if len(words) > 1:
            result.extend(words)
    return [k for k in result if k]


def load_chunks(path: Path) -> dict[str, dict]:
    return {rec["chunk_id"]: rec for rec in (json.loads(line) for line in path.open(encoding="utf-8"))}


def judge(row: dict, chunks: dict[str, dict], strict: bool) -> tuple[int, int]:
    pages = [int(p) for p in row["pages"].split("|")]
    hints = keywords(row["hint"])
    top_ids = row["top5_ids"].split("|")
    covered: set[int] = set()
    first_rank = 0

    for rank, cid in enumerate(top_ids, 1):
        record = chunks.get(cid)
        if record is None:
            continue
        text = normalize(record["raw_text"])
        pages_hit = [p for p in pages if record["page_start"] <= p <= record["page_end"]]
        if not pages_hit:
            continue
        if strict and hints and not any(k in text for k in hints):
            continue
        for page in pages_hit:
            covered.add(page)
        if first_rank == 0:
            first_rank = rank
        if len(covered) == len(pages):
            break

    if row["type"] == "cross":
        hit = 1 if len(covered) >= 2 else 0
    else:
        hit = 1 if covered else 0
    return hit, first_rank


def main() -> None:
    for tag in ("v1", "v2"):
        chunks = load_chunks(OUT / "data" / "chunks" / f"chunks_{tag}.jsonl")
        rows = list(csv.DictReader((RESULTS / f"hits_{tag}.csv").open(encoding="utf-8-sig")))
        print(f"\n=== {tag} ===")
        for strict in (True, False):
            label = "严格（页+关键词）" if strict else "宽松（只看页）"
            stats = {"single": [0, 0], "cross": [0, 0], "table": [0, 0], "total": [0, 0]}
            detail: list[dict] = []
            for row in rows:
                hit, rank = judge(row, chunks, strict)
                stats[row["type"]][0] += hit
                stats[row["type"]][1] += 1
                stats["total"][0] += hit
                stats["total"][1] += 1
                if row["qid"] in TABLE_PAGE_QIDS:
                    stats["table"][0] += hit
                    stats["table"][1] += 1
                detail.append({**row, "hit_strict": hit if strict else "", "hit_loose": "" if strict else hit, "rank_new": rank})
            if not strict:
                out = RESULTS / f"hits_{tag}_loose.csv"
                with out.open("w", encoding="utf-8-sig", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=list(detail[0].keys()))
                    writer.writeheader()
                    writer.writerows(detail)
            print(f"  {label}：Recall@5 {stats['total'][0]}/{stats['total'][1]} = {stats['total'][0] / stats['total'][1]:.3f}"
                  f"｜single {stats['single'][0]}/{stats['single'][1]}"
                  f"｜cross {stats['cross'][0]}/{stats['cross'][1]}"
                  f"｜表格 {stats['table'][0]}/{stats['table'][1]}")


if __name__ == "__main__":
    main()
