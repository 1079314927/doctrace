r"""切块核心：几种切法共用的常量、函数、后处理。

为什么有这个文件：
    原来切法函数散在 chunk_v2_titlepos.py（docA 专用老脚本，默认 512 字），
    chunk_text.py 和 chunk_content.py 都去借它的函数，等于两个在用的人依赖一个
    已经不该再跑的入口。这里把函数原样搬出来，老脚本删掉，谁也不再 import 它。

规矩：
    搬过来的函数一字不改——改了就跑不出 HASH-SAME 了。要加新行为一律加在
    这个文件的下半部分（清页眉、并短块），并留开关。
"""

from __future__ import annotations

import bisect
import re

import pymupdf

MAX_CHARS = 256          # 项目基线。实验结论就是 256，所有入口都该跟它对齐
OVERLAP_RATIO = 0.2      # 20% 整句重叠
PREFACE_MIN_CHARS = 80   # 第一个标题之前的散字，超过这个长度才单独成块
PAGE_EDGE_LINES = 2      # 兼容旧口径：没坐标可用时按前 2 行 / 后 2 行算
PAGE_EDGE_RATIO = 0.10   # 有坐标时按位置算：页面上下各 10% 才算页眉页脚
REPEAT_PAGE_RATIO = 0.3  # 一页出现还不够，得「全书三成以上页面」都有才算页眉
MIN_CHUNK_CHARS = 40     # 短于这个字数的块，并进前一块


def _lines_with_y(page) -> list[tuple[str, float]]:
    """取每行文字和它的顶部 y 坐标（PDF 原点在左上，y 往下增大）。"""
    data = page.get_text("dict")
    out: list[tuple[str, float]] = []
    for block in data["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                out.append((text, line["bbox"][1]))
    return out


def _at_edge(y0: float, height: float) -> bool:
    return y0 < height * PAGE_EDGE_RATIO or y0 > height * (1 - PAGE_EDGE_RATIO)


def is_heading(title: str) -> bool:
    """目录里混了正文句子，只认「第X篇/章/节」开头的短标题。"""
    text = title.strip()
    if text.startswith("第") and any(mark in text[:4] for mark in ("篇", "章", "节")):
        return True
    return False


def load_headings(doc: pymupdf.Document) -> list[dict]:
    headings: list[dict] = []
    for level, title, page in doc.get_toc():
        text = title.strip()
        if not is_heading(text):
            continue
        kind = "篇" if "篇" in text[:4] else ("章" if "章" in text[:4] else "节")
        headings.append({"level": level, "kind": kind, "title": text, "page": page})
    return headings


def leaf_indexes(headings: list[dict]) -> list[int]:
    """只取叶子标题做切块单元：后面没有更深层级的标题。"""
    picked: list[int] = []
    for index, heading in enumerate(headings):
        nxt = headings[index + 1] if index + 1 < len(headings) else None
        if nxt is not None and nxt["level"] > heading["level"]:
            continue
        picked.append(index)
    return picked


def section_path(headings: list[dict], target_index: int) -> str:
    """从叶子标题往上找最近的更高级标题，拼成「篇 > 章 > 节」。"""
    chain: list[str] = [headings[target_index]["title"]]
    current_level = headings[target_index]["level"]
    for index in range(target_index - 1, -1, -1):
        item = headings[index]
        if item["level"] < current_level:
            chain.append(item["title"])
            current_level = item["level"]
            if current_level == 1:
                break
    return " > ".join(reversed(chain))


def clean_page_text(text: str) -> str:
    """去掉页首/页尾的纯数字页码。"""
    lines = [line.rstrip() for line in text.splitlines()]
    while lines and re.fullmatch(r"[0-9IVXLCDMivxlcdm]{1,6}", lines[0].strip()):
        lines.pop(0)
    while lines and re.fullmatch(r"[0-9IVXLCDMivxlcdm]{1,6}", lines[-1].strip()):
        lines.pop()
    return "\n".join(lines)


def normalize(text: str) -> str:
    """去掉全部空白，标题跨行、全角空格都不会影响匹配。"""
    return re.sub(r"\s+", "", text)


def repeat_edge_lines(doc: pymupdf.Document, ratio: float = REPEAT_PAGE_RATIO, min_pages: int = 3) -> set[str]:
    """找出真正的页眉页脚：同一行字出现在「全书三成以上的页面」且贴在页首/页尾。

    为什么要三成以上，不是三页：docA 正文里有 13 页的页首正好是「第二节」这种
    跨页标题行，按「三页」就会把正文删掉。手册的英文页眉在 299 页里出现 148–149 页，
    正好落在这个判据里（147 页的 docA 则在 44 页门槛下一条都不命中）。

    为什么按 y 坐标而不是「前两行」：PDF 里文字的顺序不等于位置，有的页眉在
    get_text() 的行号里排到第三四行，按行号会漏。按「页面上下各 10%」才准。
    """
    counts: dict[str, int] = {}
    for page in doc:
        height = page.rect.height
        for text, y0 in set(_lines_with_y(page)):
            if _at_edge(y0, height):
                counts[text] = counts.get(text, 0) + 1
    threshold = max(min_pages, int(len(doc) * ratio))
    return {text for text, pages in counts.items() if pages >= threshold}


def build_page_index(doc: pymupdf.Document, drop_repeats: bool = True):
    """把每页正文去空白后首尾相接成一条长串，同时记下每页的起止偏移。

    drop_repeats=True 时，先把页眉页脚整行剔掉再拼接——这些行不属于正文，
    留着会拉长块、稀释 BM25 的命中，还会把向量带偏。

    注意：没有页眉可删时，走原来的 page.get_text() 路径，保证与历史产物逐字节一致。
    """
    drop = repeat_edge_lines(doc) if drop_repeats else set()
    norms: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    cursor = 0
    for page in doc:
        if drop:
            height = page.rect.height
            raw = "\n".join(
                text
                for text, y0 in _lines_with_y(page)
                if not (text in drop and _at_edge(y0, height))
            )
        else:
            raw = page.get_text()
        norm = normalize(clean_page_text(raw))
        norms.append(norm)
        starts.append(cursor)
        ends.append(cursor + len(norm))
        cursor += len(norm)
    return "".join(norms), starts, ends


def locate_title(full: str, starts: list[int], ends: list[int], key: str, toc_page: int, window: int = 2, body_start: int = 0):
    """在目录页码附近找标题的实际位置。

    先在本页找：封面通知里可能重复出现正文主标题，直接扫前后窗口会先抓到封面
    那次；本页找不到，再按页码圈 ±window 页的小窗口找，最后从正文首页全书扫。
    再不行退回页码所指页的开头。返回 (偏移, 命中方式)。

    body_start 是正文起始页下标：检索下界不会早于它，否则目录页里的同名条目
    会把定位骗到目录上（手册就这么被骗过一次）。
    """
    toc_page = min(max(toc_page, 1), len(starts))
    guard = starts[min(body_start, len(starts) - 1)]
    page_lo = max(starts[toc_page - 1], guard)
    page_hi = ends[toc_page - 1]
    pos = full.find(key, page_lo, page_hi)
    if pos >= 0:
        return pos, "window"

    lo = max(starts[max(1, toc_page - window) - 1], guard)
    hi = ends[min(len(starts), toc_page + window) - 1]
    pos = full.find(key, lo, hi)
    if pos >= 0:
        return pos, "window"
    pos = full.find(key, guard)
    if pos >= 0:
        return pos, "fallback"
    return starts[toc_page - 1], "toc"


def page_of(offset: int, starts: list[int]) -> int:
    """字符偏移反查物理页码（1 起算）。"""
    return bisect.bisect_right(starts, offset)


def split_with_offsets(text: str, max_chars: int, overlap_chars: int) -> list[tuple[str, int, int]]:
    """按句号/分号切句、按字数装箱；块间重叠按整句对齐。

    返回 (块文本, 块起始偏移, 块结束偏移)，偏移相对传入的 text。
    text 已去过空白，所以偏移可直接用来反查页码。
    """
    if not text:
        return []

    sentences = re.findall(r"[^。！？；]+[。！？；]?", text)
    units: list[str] = []
    for sentence in sentences:
        while len(sentence) > max_chars:
            units.append(sentence[:max_chars])
            sentence = sentence[max_chars - overlap_chars:]
        units.append(sentence)

    offsets: list[int] = []
    cursor = 0
    for unit in units:
        offsets.append(cursor)
        cursor += len(unit)

    pieces: list[tuple[str, int, int]] = []
    start = 0
    total = len(units)
    while start < total:
        size = 0
        end = start
        while end < total and size + len(units[end]) <= max_chars:
            size += len(units[end])
            end += 1
        if end == start:
            end = start + 1
            size = len(units[start])
        pieces.append(("".join(units[start:end]), offsets[start], offsets[start] + size))
        if end >= total:
            break
        back = end
        overlap = 0
        while back > start + 1 and overlap + len(units[back - 1]) <= overlap_chars:
            back -= 1
            overlap += len(units[back])
        start = back
    return pieces


def merge_short_chunks(records: list[dict], min_chars: int = MIN_CHUNK_CHARS, max_chars: int = MAX_CHARS) -> list[dict]:
    """把太短的块并进前一块——只在同一章节内并，跨章节不并。

    为什么并：12 字的块大多是「标题紧挨下一个标题」剩下的残余，检索时它可能
    因为字少而排得很高，但给不出任何可用信息。并进前一块，页码取并集。

    为什么只并前面：顺序读下来，前一块是同一节的正文，语义最连续；并到后面
    会让后一块的起点前移，页码反而乱。第一块就短的话留着不动。
    """
    merged: list[dict] = []
    for record in records:
        if not merged:
            merged.append(record)
            continue
        prev = merged[-1]
        if (
            len(record["raw_text"]) < min_chars
            and prev["section_path"] == record["section_path"]
            and len(prev["raw_text"]) + len(record["raw_text"]) <= max_chars
        ):
            prev["raw_text"] += record["raw_text"]
            prev["text"] = f'{prev["section_path"]}\n{prev["raw_text"]}'
            prev["page_end"] = max(prev["page_end"], record["page_end"])
            continue
        merged.append(record)

    for index, record in enumerate(merged, 1):
        record["chunk_id"] = f"c{index:04d}"
    return merged
