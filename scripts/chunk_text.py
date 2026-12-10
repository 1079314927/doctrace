r"""文字版 PDF 切块（通用版）：定标题（书签或版式）→ 按节切 → 按字数滑窗 → 并短块。

标题从哪来，两条路自动选：
  1. PDF 自带书签能读出「第X篇/章/节」——用书签。docA 走这条，产物与
     chunks_v2_256.jsonl 逐字节一致（关掉并短块时），这是回归基准。
  2. 没有书签，或书签里的标题不是「第X章」式——用版式推断：字号比正文大、
     行长 3–40 字、不带句末标点、不是页眉页脚。手册走这条。

正文起点：有书签取书签最小页码；没书签扫前 12 页认「标题……页码」点线目录页。

默认 256 字、20% 整句重叠，跟项目基线一致（chain.py 的默认也是 256）。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_text.py --pdf .\docs\docA-text.pdf
  回归（要求与历史产物逐字节一致）：
    ... --doc docA --max-chars 256 --no-merge-short
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pymupdf

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# 切法从共用核心模块来（原 chunk_v2_titlepos.py 的函数已整体搬进 chunk_core）
from chunk_core import (  # noqa: E402
    MAX_CHARS,
    MIN_CHUNK_CHARS,
    OVERLAP_RATIO,
    PREFACE_MIN_CHARS,
    build_page_index,
    leaf_indexes,
    load_headings,
    locate_title,
    merge_short_chunks,
    normalize,
    page_of,
    section_path,
    split_with_offsets,
)

ROOT = Path(__file__).resolve().parents[1]


TOC_LINE = re.compile(r"[.·…]{3,}\s*\d+\s*$")


def infer_body_start(doc: pymupdf.Document) -> int:
    """正文起始页（0 起算）。

    有书签：取书签里最小的页码。docA 的目录最小页码是 6，所以正文从第 5 个下标起——
    和旧脚本里 BODY_START_PAGE=6 完全等价。

    没书签：靠目录页自己认。目录页的特征是大量「标题……页码」的点线行，
    从前往后扫前 12 页，最后一个点线页的下一页就是正文首页。
    """
    toc = doc.get_toc()
    if toc:
        pages = [item[2] for item in toc if item[2] > 0]
        if pages:
            return max(min(pages) - 1, 0)

    last_toc_page = -1
    for pno in range(min(12, len(doc))):
        lines = doc[pno].get_text().splitlines()
        hits = sum(1 for line in lines if TOC_LINE.search(line.strip()))
        if hits >= 5:
            last_toc_page = pno
    return last_toc_page + 1 if last_toc_page >= 0 else 0


def _base_font_size(doc: pymupdf.Document) -> float:
    """全书正文的中位字号（按字符数加权，不是按行数）。"""
    pairs: list[tuple[float, int]] = []
    for page in doc:
        data = page.get_text("dict")
        for block in data["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                text = "".join(span["text"] for span in line["spans"]).strip()
                if not text:
                    continue
                pairs.append((max(span["size"] for span in line["spans"]), len(text)))
    if not pairs:
        return 0.0
    pairs.sort()
    total = sum(count for _, count in pairs)
    acc = 0
    for size, count in pairs:
        acc += count
        if acc >= total / 2:
            return size
    return pairs[-1][0]


def infer_headings(doc: pymupdf.Document, body_start: int) -> list[dict]:
    """没有书签时靠版式猜标题：字号比正文大、够短、不带句末标点、不是页眉页脚。

    这套判据对应业界 HeadingDetector 的常见做法（字号 + 行长 + 位置 + 重复度），
    纯规则、不调模型。宁可少认几个标题，也不要把正文句子认成标题——
    认错了会把正文拦腰截断，比不切节更伤。
    """
    base = _base_font_size(doc)
    if base <= 0:
        return []

    occurrences: dict[str, set[int]] = {}
    raw: list[dict] = []
    for pno in range(len(doc)):
        page = doc[pno]
        height = page.rect.height
        data = page.get_text("dict")
        for block in data["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                text = "".join(span["text"] for span in line["spans"]).strip()
                if not text:
                    continue
                size = max(span["size"] for span in line["spans"])
                y0 = line["bbox"][1]
                occurrences.setdefault(text, set()).add(pno + 1)
                raw.append(
                    {
                        "page": pno + 1,
                        "y": y0,
                        "last_y": y0,
                        "size": size,
                        "text": text,
                        "edge": y0 < height * 0.12 or y0 > height * 0.88,
                    }
                )

    candidates: list[dict] = []
    for item in raw:
        if item["page"] < body_start + 1:
            continue
        text = item["text"]
        if len(text) < 3 or len(text) > 40:
            continue
        if text.isdigit():
            continue
        if text.endswith(("。", "！", "？", "；", "，", "、", "：", ":", "…")):
            continue
        if "。" in text:
            continue
        if item["size"] < base * 1.12:
            continue
        # 页眉页脚：同一行字在 3 页及以上重复出现，且位于页面上下边缘
        if item["edge"] and len(occurrences.get(text, set())) >= 3:
            continue
        candidates.append(item)

    # 同页相邻、同字号、合计不超 40 字的行，视为一个换行标题，合并
    merged: list[dict] = []
    for item in sorted(candidates, key=lambda row: (row["page"], row["y"])):
        last = merged[-1] if merged else None
        if (
            last is not None
            and last["page"] == item["page"]
            and abs(last["size"] - item["size"]) < 0.6
            and item["y"] - last["last_y"] < last["size"] * 2.2
            and len(last["text"]) + len(item["text"]) <= 40
        ):
            last["text"] += item["text"]
            last["last_y"] = item["y"]
            continue
        merged.append(dict(item))

    sizes = sorted({round(item["size"], 1) for item in merged}, reverse=True)
    level_of = {size: min(index + 1, 3) for index, size in enumerate(sizes)}
    return [
        {
            "level": level_of[round(item["size"], 1)],
            "kind": "章" if "章" in item["text"][:6] else "节",
            "title": item["text"],
            "page": item["page"],
        }
        for item in merged
    ]


def build_chunks(
    pdf_path: Path,
    doc_name: str,
    max_chars: int = MAX_CHARS,
    overlap_ratio: float = OVERLAP_RATIO,
    body_start: int | None = None,
    merge_short: bool = True,
) -> list[dict]:
    """把一份文字版 PDF 切成块记录。返回记录列表，不落盘。"""
    doc = pymupdf.open(pdf_path)
    start_page = infer_body_start(doc) if body_start is None else body_start

    headings = load_headings(doc)
    source = "书签"
    if not headings:
        # 书签为空：退到版式推断（字号 + 行长 + 位置），这是业界 HeadingDetector 的同类做法
        headings = infer_headings(doc, start_page)
        source = "版式推断"
    if not headings:
        raise SystemExit(
            f"{pdf_path.name} 既没有可用的书签，版式也认不出标题，切不了节。\n"
            "两条路：① 用 --body-start 指定正文起始页再试；② 改用按页切块（一页一块）。"
        )
    overlap_chars = int(max_chars * overlap_ratio)
    full, starts, ends = build_page_index(doc)

    print(f"标题来源：{source}，共 {len(headings)} 条；正文起于第 {start_page + 1} 页")

    located: list[dict] = []
    ways = {"window": 0, "fallback": 0, "toc": 0}
    for heading in headings:
        key = normalize(heading["title"])
        pos, how = locate_title(full, starts, ends, key, heading["page"], body_start=start_page)
        ways[how] += 1
        located.append({"pos": pos, "title_end": pos + len(key), "how": how})

    print(f"标题定位：窗口命中 {ways['window']}，全书兜底 {ways['fallback']}，退回目录页 {ways['toc']}")

    records: list[dict] = []
    preface = full[starts[start_page]:located[0]["pos"]]
    if len(preface) >= PREFACE_MIN_CHARS:
        for piece, offset, _ in split_with_offsets(preface, max_chars, overlap_chars):
            records.append(
                {
                    "chunk_id": f"c{len(records) + 1:04d}",
                    "doc": doc_name,
                    "page_start": page_of(starts[start_page] + offset, starts),
                    "page_end": page_of(starts[start_page] + offset + len(piece) - 1, starts),
                    "section_path": "前言",
                    "text": f"前言\n{piece}",
                    "raw_text": piece,
                }
            )
        print(f"前言单独成块 {len(records)} 块，{len(preface)} 字")

    abnormal = 0
    for head_index in range(len(headings)):
        body_start_pos = located[head_index]["title_end"]
        body_end = located[head_index + 1]["pos"] if head_index + 1 < len(headings) else len(full)
        if body_end < body_start_pos:
            abnormal += 1
            continue
        if body_end == body_start_pos:
            continue

        body = full[body_start_pos:body_end]
        path = section_path(headings, head_index)
        for piece, offset, _ in split_with_offsets(body, max_chars, overlap_chars):
            records.append(
                {
                    "chunk_id": f"c{len(records) + 1:04d}",
                    "doc": doc_name,
                    "page_start": page_of(body_start_pos + offset, starts),
                    "page_end": page_of(body_start_pos + offset + len(piece) - 1, starts),
                    "section_path": path,
                    "text": f"{path}\n{piece}",
                    "raw_text": piece,
                }
            )

    before = len(records)
    if merge_short:
        records = merge_short_chunks(records, MIN_CHUNK_CHARS, max_chars)

    lengths = [len(r["raw_text"]) for r in records]
    print(f"生成 {len(records)} 块，最长 {max(lengths)} 字，平均 {sum(lengths) / len(lengths):.0f}")
    if merge_short:
        print(f"短块合并：{before} → {len(records)}（并掉 {before - len(records)} 块，阈值 {MIN_CHUNK_CHARS} 字）")
    print(f"正文合计 {sum(lengths)} 字；标题定位边界异常 {abnormal} 处")
    doc.close()
    return records


def main() -> None:
    ap = argparse.ArgumentParser(description="文字版 PDF 通用切块")
    ap.add_argument("--pdf", type=Path, required=True, help="文字版 PDF 路径")
    ap.add_argument("--doc", default="", help="文档名，写进每条块记录，默认用文件名")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS, help=f"单块字数上限，默认 {MAX_CHARS}")
    ap.add_argument("--overlap", type=float, default=OVERLAP_RATIO, help=f"重叠比例，默认 {OVERLAP_RATIO}")
    ap.add_argument("--body-start", type=int, default=None, help="正文起始页（1 起算），默认按目录推断")
    ap.add_argument("--no-merge-short", action="store_true", help="不合并短块（跑历史回归时用，产物才与旧文件逐字节一致）")
    ap.add_argument("--out", type=Path, default=None, help="输出 jsonl，默认 out\\data\\chunks\\chunks_<doc>_<字数>.jsonl")
    args = ap.parse_args()

    pdf = args.pdf.resolve()
    if not pdf.exists():
        raise SystemExit(f"找不到文件：{pdf}")
    doc_name = args.doc or pdf.stem
    out = args.out or (ROOT / "out" / "data" / "chunks" / f"chunks_{doc_name}_{args.max_chars}.jsonl")
    body_start = None if args.body_start is None else args.body_start - 1

    records = build_chunks(pdf, doc_name, args.max_chars, args.overlap, body_start, merge_short=not args.no_merge_short)

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"→ {out}")


if __name__ == "__main__":
    main()
