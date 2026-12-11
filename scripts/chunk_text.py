r"""文字版 PDF 切块（通用版）：定标题（书签或版式）→ 按节切 → 按字数滑窗 → 并短块。

标题从哪来，两条路自动选：
  1. PDF 自带书签能读出「第X篇/章/节」——用书签。docA 走这条，产物与
     chunks_v2_256.jsonl 逐字节一致（关掉并短块时），这是回归基准。
  2. 没有书签，或书签里的标题不是「第X章」式——用版式推断：字号比正文大、
     行长 3–40 字、不带句末标点、不是页眉页脚；若已经认出标题，再补认
     与正文同字号、但用黑体的块首「第X章」。手册走这条。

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
    _at_edge as at_edge,
    _lines_with_y as lines_with_y,
    build_page_index,
    clean_page_text,
    leaf_indexes,
    load_headings,
    locate_title,
    merge_short_chunks,
    normalize,
    page_of,
    repeat_edge_lines,
    section_path,
    split_with_offsets,
)

ROOT = Path(__file__).resolve().parents[1]


TOC_LINE = re.compile(r"[.·…]{3,}\s*\d+\s*$")
CHAPTER_HEADING = re.compile(r"^第[一二三四五六七八九十百千0-9]+章")
ARTICLE_HEADING = re.compile(r"^第[一二三四五六七八九十百千0-9]+条")

# 表格里表示「这一列不设目标」的符号。国内规划/统计表统一用它，不是缺失值。
DASH_TOKENS = {"—", "–", "-", "——", "－"}

# 表下注的起头。这类句子解释表里的记号含义（例如「注：①〔〕内为5年累计数」），
# 必须跟着表格走，不能让它被切到别的块里。
NOTE_PREFIXES = ("注：", "注:", "注 ", "说明：", "说明:", "备注：")

# 括号包的累计数记号，如 〔1〕〔13.5〕。中文规划表格里它表示「五年累计变化量」，
# 不是「第 n 条脚注」，也不是该列的目标值。
BRACKET_NUM = re.compile(r"^〔\s*([0-9.]+)\s*〕$")


def translate_cell(value: str) -> str:
    """把一个表格格子翻成人话。只做两件通用的事，不认任何具体文档。

    「—」= 该列没有目标值（不是 0、不是缺失）
    「〔1〕」= 五年累计变化 1（不是目标值 1，也不是脚注编号）
    """
    text = value.strip()
    if not text:
        return ""
    if text in DASH_TOKENS:
        return "未设目标"
    match = BRACKET_NUM.match(text)
    if match:
        return f"五年累计 {match.group(1)}"
    return text


def table_to_text(tab) -> str:
    """把一张表按「列名=值」逐行铺开，一表一行，行与行之间用换行隔开。

    为什么这么做：pymupdf 的 get_text() 会把整张表压成一串没有分隔的字符，
    模型（和人）都分不清哪个数属于哪一列。按列名配对之后，`2025 年=未设目标`
    和 `年均/累计=五年累计 1` 各自有归属，就不会被读成「提高到 1 岁」。
    """
    data = tab.extract()
    if not data or len(data) < 2:
        return ""

    # 表头不一定是第 0 行：有的表第 0 行是跨列的合并标题（如「专栏1 ……主要指标」），
    # 取第一行「至少两个非空格子」的当表头。
    header_index = 0
    for index, row in enumerate(data):
        if sum(1 for cell in row if cell and str(cell).strip()) >= 2:
            header_index = index
            break
    header = [
        translate_cell(str(cell).replace("\n", "")) if cell else ""
        for cell in data[header_index]
    ]

    lines: list[str] = []
    for row in data[header_index + 1:]:
        pairs: list[str] = []
        for name, cell in zip(header, row):
            if cell is None:
                continue
            value = translate_cell(str(cell).replace("\n", ""))
            if not value:
                continue
            pairs.append(f"{name}={value}" if name else value)
        if pairs:
            lines.append("｜".join(pairs))
    return "\n".join(lines)


def page_text_with_tables(page) -> str:
    """取一页的文字：表格换成结构化版本，正文照旧，表下注跟着表格走。

    没有表格的页面**原样返回 get_text()**，这样既有的逐字节回归不受影响。
    """
    tabs = page.find_tables().tables
    if not tabs:
        return page.get_text()

    rects = [pymupdf.Rect(tab.bbox) for tab in tabs]
    body: list[str] = []
    notes: list[str] = []
    note_top: float | None = None
    for block in page.get_text("blocks"):
        text = block[4].strip()
        if not text:
            continue
        rect = pymupdf.Rect(block[:4])
        if any(rect.intersects(table_rect) for table_rect in rects):
            continue  # 表格区域由结构化版本接管，原始压平文本丢掉
        # 表下注常被 PDF 拆成好几个 block（一行一个），不能只认第一行：
        # 一旦见到以「注：」开头的 block，它和它下方（y 更大）的整段都算注。
        if note_top is None and text.startswith(NOTE_PREFIXES):
            note_top = rect.y0
        if note_top is not None and rect.y0 >= note_top - 2:
            notes.append(text)
        else:
            body.append(text)

    parts: list[str] = ["\n".join(body)]
    for tab in tabs:
        rendered = table_to_text(tab)
        if rendered:
            parts.append(rendered)
    if notes:
        parts.append("\n".join(notes))
    return "\n".join(piece for piece in parts if piece)


def build_page_index_with_tables(doc: pymupdf.Document, body_start: int = 0, drop_repeats: bool = True):
    """与 chunk_core.build_page_index 同一套偏移语义，只把「正文里的表格」换成结构化文本。

    不含表格的页仍走原来那条路径（含页眉页脚剔除），所以无表格的文档
    产物与历史逐字节一致；含表格的页因为文本变了，字节必然不同，这是预期内的。

    body_start 之前的页（封面、目录）一律不碰：目录页也是「一行行对齐的文字」，
    pymupdf 会把它误认成表格，结构化之后字数翻倍、还把页码挤散。
    """
    drop = repeat_edge_lines(doc) if drop_repeats else set()
    norms: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    cursor = 0
    for pno, page in enumerate(doc):
        if pno >= body_start and page.find_tables().tables:
            raw = page_text_with_tables(page)
        elif drop:
            height = page.rect.height
            raw = "\n".join(
                text
                for text, y0 in lines_with_y(page)
                if not (text in drop and at_edge(y0, height))
            )
        else:
            raw = page.get_text()
        norm = normalize(clean_page_text(raw))
        norms.append(norm)
        starts.append(cursor)
        ends.append(cursor + len(norm))
        cursor += len(norm)
    return "".join(norms), starts, ends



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


def _infer_chapter_headings(doc: pymupdf.Document, body_start: int) -> list[dict]:
    """补认与正文同字号的「第X章」标题。

    有些公文把章标题设成 15pt 黑体，正文也是 15pt 仿宋；只按字号门槛会把它们
    全部漏掉。这里只在块首认「第X章」，并把同一块、同字体、连续的短标题行合并
    （例如「第一章 / 总 / 则」），遇到「第X条」或正文句就停。它比放宽全局字号
    阈值保守，宁可漏认，也不把正文句子当标题。
    """
    found: list[dict] = []
    for pno in range(body_start, len(doc)):
        page = doc[pno]
        for block in page.get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            rows: list[tuple[str, dict, dict]] = []
            for line in block.get("lines", []):
                text = "".join(span["text"] for span in line["spans"]).strip()
                if text:
                    rows.append((text, line, line["spans"][0]))
            if not rows:
                continue

            first_text, first_line, first_span = rows[0]
            if not CHAPTER_HEADING.match(first_text):
                continue

            parts = [first_text]
            font = first_span.get("font", "")
            for text, _, span in rows[1:]:
                if ARTICLE_HEADING.match(text):
                    break
                if span.get("font") != font:
                    break
                if len(text) > 20:
                    break
                if text.endswith(("。", "！", "？", "；", "，", "、", "：", ":", "…")):
                    break
                if "。" in text:
                    break
                if len("".join(parts)) + len(text) > 40:
                    break
                parts.append(text)

            title = "".join(parts).strip()
            if len(title) < 3:
                continue
            found.append({
                "level": 2,
                "kind": "章",
                "title": title,
                "page": pno + 1,
                "y": first_line["bbox"][1],
            })
    return found


def infer_headings(doc: pymupdf.Document, body_start: int) -> list[dict]:
    """没有书签时靠版式猜标题：字号比正文大、够短、不带句末标点、不是页眉页脚。

    如果已经认出至少一个标题，再补认与正文同字号、块首为「第X章」的黑体标题；
    完全认不出标题的文档仍交给按页兜底。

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
    inferred = [
        {
            "level": level_of[round(item["size"], 1)],
            "kind": "章" if "章" in item["text"][:6] else "节",
            "title": item["text"],
            "page": item["page"],
            "y": item["y"],
        }
        for item in merged
    ]

    # 字号推断会漏掉「与正文同字号、但用黑体」的章标题；再补一轮更保守的块首识别。
    # 只在已经认出过标题的文档上补认：完全没有标题的样本（如 test-cn）继续走按页兜底，
    # 避免把「无标题」验收基线悄悄改成按章切。
    if inferred:
        existing_chapters: dict[tuple[int, str], dict] = {}
        for heading in inferred:
            match = CHAPTER_HEADING.match(normalize(heading["title"]))
            if match:
                existing_chapters[(heading["page"], match.group(0))] = heading

        for heading in _infer_chapter_headings(doc, body_start):
            match = CHAPTER_HEADING.match(normalize(heading["title"]))
            if not match:
                continue
            key = (heading["page"], match.group(0))
            previous = existing_chapters.get(key)
            if previous is not None:
                if len(heading["title"]) > len(previous["title"]):
                    previous["title"] = heading["title"]
                continue
            existing_chapters[key] = heading
            inferred.append(heading)

    return sorted(inferred, key=lambda item: (item["page"], item.get("y", 0.0)))


def build_page_chunks(
    doc: pymupdf.Document,
    doc_name: str,
    max_chars: int,
    overlap_chars: int,
    start_page: int,
) -> list[dict]:
    """没有书签、版式也认不出标题时的兜底：按页切，超长再按字数拆。

    只在 page_fallback=True 时走；有标题的文档仍走按节切，不受影响。
    不做短块合并：一合并就可能跨页，页码会失真。
    """
    full, starts, ends = build_page_index(doc)
    records: list[dict] = []
    for p in range(start_page, len(starts)):
        page_text = full[starts[p]:ends[p]]
        if not page_text.strip():
            continue
        for piece, _, _ in split_with_offsets(page_text, max_chars, overlap_chars):
            if not piece.strip():
                continue
            records.append(
                {
                    "chunk_id": f"c{len(records) + 1:04d}",
                    "doc": doc_name,
                    "page_start": p + 1,
                    "page_end": p + 1,
                    "section_path": f"第 {p + 1} 页",
                    "text": f"第 {p + 1} 页\n{piece}",
                    "raw_text": piece,
                }
            )
    print(f"无标题，按页切块 {len(records)} 块（第 {start_page + 1} 页起，每页超长再拆）")
    return records


def build_chunks(
    pdf_path: Path,
    doc_name: str,
    max_chars: int = MAX_CHARS,
    overlap_ratio: float = OVERLAP_RATIO,
    body_start: int | None = None,
    merge_short: bool = True,
    table_struct: bool = False,
    page_fallback: bool = False,
) -> list[dict]:
    """把一份文字版 PDF 切成块记录。返回记录列表，不落盘。

    table_struct 默认关：把表格按列名铺开（可读性更好，但实测会让表格块在检索里
    更抢眼，挤掉正文块——docA 纯向量从 27/30 掉到 26/30，c04 掉出前五）。
    一期不调模型，结构化没有收益，所以默认走原路径；二期在「喂模型」那一步再开，
    索引仍用原文，两头都不吃亏。详见记录 15.21。

    page_fallback 默认关：没有书签、版式也认不出标题时，直接报错；开了才按页兜底。
    网页上传固定开，旧 CLI 默认关，避免悄悄改变旧命令行为。
    """
    doc = pymupdf.open(pdf_path)
    start_page = infer_body_start(doc) if body_start is None else body_start

    headings = load_headings(doc)
    source = "书签"
    if not headings:
        # 书签为空：退到版式推断（字号 + 行长 + 位置），这是业界 HeadingDetector 的同类做法
        headings = infer_headings(doc, start_page)
        source = "版式推断"
    if not headings:
        if page_fallback:
            records = build_page_chunks(
                doc, doc_name, max_chars, int(max_chars * overlap_ratio), start_page
            )
            doc.close()
            return records
        raise SystemExit(
            f"{pdf_path.name} 既没有可用的书签，版式也认不出标题，切不了节。\n"
            "两条路：① 用 --body-start 指定正文起始页再试；② 加 --page-fallback 改用按页切块。"
        )
    overlap_chars = int(max_chars * overlap_ratio)
    if table_struct:
        full, starts, ends = build_page_index_with_tables(doc, start_page)
    else:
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
    ap.add_argument("--table-struct", action="store_true", help="把表格按列名铺开（可读性好但检索会掉召回，二期给模型用时才开）")
    ap.add_argument("--out", type=Path, default=None, help="输出 jsonl，默认 out\\data\\chunks\\chunks_<doc>_<字数>.jsonl")
    args = ap.parse_args()

    pdf = args.pdf.resolve()
    if not pdf.exists():
        raise SystemExit(f"找不到文件：{pdf}")
    doc_name = args.doc or pdf.stem
    out = args.out or (ROOT / "out" / "data" / "chunks" / f"chunks_{doc_name}_{args.max_chars}.jsonl")
    body_start = None if args.body_start is None else args.body_start - 1

    records = build_chunks(pdf, doc_name, args.max_chars, args.overlap, body_start,
                           merge_short=not args.no_merge_short, table_struct=args.table_struct)

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"→ {out}")


if __name__ == "__main__":
    main()
