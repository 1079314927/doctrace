r"""R1 文字与表格核对（pipeline / hybrid 两版产物通用）。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\r1_text_check.py
    & .\.venv-doctrace\Scripts\python.exe .\scripts\r1_text_check.py `
        --middle .\out\r1-docB-hybrid\docB-scan\hybrid_auto\docB-scan_middle.json `
        --content .\out\r1-docB-hybrid\docB-scan\hybrid_auto\docB-scan_content_list.json

说明：
- 以 docA-text.pdf 的文字层为底稿，对照 docB-scan.pdf 的解析结果。
- 正文页 = 第 6–60 页中，para_blocks 里没有 table / image 的页。
- pipeline 版有 preproc_blocks（保留分页），hybrid 版只有 para_blocks；
  脚本检测字段是否存在，缺失的口径自动跳过，不再报 KeyError。
- content_list 的 list 条目文字放在 list_items 里，block_text 一并读取，
  避免把目录页判成“丢字”。
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pymupdf
from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

ROOT = Path(__file__).resolve().parents[1]
MIDDLE = ROOT / "out" / "parse" / "r1-docB" / "docB-scan" / "auto" / "docB-scan_middle.json"
CONTENT = ROOT / "out" / "parse" / "r1-docB" / "docB-scan" / "auto" / "docB-scan_content_list.json"
DOC_A = ROOT / "docs" / "docA-text.pdf"


def block_text(block: dict) -> str:
    """递归读取块内文字。

    middle.json：文字在 lines[].spans[].content，表格块另有嵌套 blocks。
    content_list.json：list 条目的文字在 list_items，不在顶层 text。
    """
    parts: list[str] = []
    for line in block.get("lines", []):
        parts.append("".join(span.get("content") or "" for span in line.get("spans", [])))
    for sub in block.get("blocks", []):
        parts.append(block_text(sub))
    for item in block.get("list_items", []) or []:
        parts.append(item)
    return "".join(parts)


def page_text(page: dict, key: str) -> str:
    return "".join(block_text(block) for block in page.get(key, []))


def norm(text: str) -> str:
    return re.sub(r"\s+", "", text)


def accuracy(ocr: str, gt: str) -> tuple[int, int, int, float, float]:
    ocr_n, gt_n = norm(ocr), norm(gt)
    distance = Levenshtein.distance(ocr_n, gt_n)
    char_accuracy = (1 - distance / len(gt_n)) * 100 if gt_n else 0.0
    similarity = fuzz.ratio(ocr_n, gt_n)
    return len(ocr_n), len(gt_n), distance, char_accuracy, similarity


def main(middle: Path = MIDDLE, content: Path = CONTENT) -> None:
    data = json.loads(middle.read_text(encoding="utf-8"))
    items = json.loads(content.read_text(encoding="utf-8"))
    doc_a = pymupdf.open(DOC_A)

    body_pages: list[int] = []
    for page_no, page in enumerate(data["pdf_info"], 1):
        types = {block.get("type") for block in page.get("para_blocks", [])}
        if page_no >= 6 and "table" not in types and "image" not in types:
            body_pages.append(page_no)

    print(f"产物：{middle}")
    print(f"正文页：{len(body_pages)} 页（第 6–60 页，排除表格页和图片页）")
    print(f"正文页清单：{body_pages}\n")

    for key, label in (("preproc_blocks", "preproc（保留分页）"), ("para_blocks", "para（跨页合并）")):
        if not any(key in page for page in data["pdf_info"]):
            print(f"{label}：该产物没有 {key}，跳过\n")
            continue
        ocr = "".join(page_text(data["pdf_info"][i - 1], key) for i in body_pages)
        gt = "".join(doc_a[i - 1].get_text() for i in body_pages)
        ocr_len, gt_len, distance, char_acc, similarity = accuracy(ocr, gt)
        print(f"{label} 正文合计：OCR {ocr_len} 字 / 原稿 {gt_len} 字")
        print(f"  编辑距离 {distance}，字符准确率 {char_acc:.2f}%，相似度 {similarity:.2f}%")

        page_scores = []
        for page_no in body_pages:
            page_ocr = page_text(data["pdf_info"][page_no - 1], key)
            page_gt = doc_a[page_no - 1].get_text()
            page_scores.append((page_no, fuzz.ratio(norm(page_ocr), norm(page_gt))))
        page_scores.sort(key=lambda item: item[1])
        below = [(page_no, score) for page_no, score in page_scores if score < 95]
        print(f"  单页低于 95%：{len(below)} 页")
        print(f"  最低 5 页：{[(p, round(s, 2)) for p, s in page_scores[:5]]}")
        print(f"  最高 5 页：{[(p, round(s, 2)) for p, s in page_scores[-5:]]}\n")

    tables = [item for item in items if item.get("type") == "table"]
    empty_tables = [item.get("page_idx", -1) + 1 for item in tables if not (item.get("table_body") or "").strip()]
    print(f"表格块：{len(tables)} 个")
    print(f"table_body 为空：{empty_tables}")


def cli() -> None:
    parser = argparse.ArgumentParser(description="R1 文字与表格核对")
    parser.add_argument("--middle", default="", help="middle.json 路径，默认旧版 pipeline 产物")
    parser.add_argument("--content", default="", help="content_list.json 路径，默认旧版 pipeline 产物")
    args = parser.parse_args()
    main(Path(args.middle) if args.middle else MIDDLE, Path(args.content) if args.content else CONTENT)


if __name__ == "__main__":
    cli()
