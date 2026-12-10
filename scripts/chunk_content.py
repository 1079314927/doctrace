r"""通用切块器：一份代码 + 每份文档一份 profile.json。

切法（512 字 / 按句号断 / 整句重叠 / 按标题分段）写在这里，跟文档无关。
每份文档的方言（水印、封面目录页、表格要不要进正文）放 profiles/<名字>.json。

换文档只加一个 json，不改代码：
  & .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_content.py --profile profiles\docC.json --content ...

用法：
  & .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_content.py                    # 默认 docB
  & .\.venv-doctrace\Scripts\python.exe .\scripts\chunk_content.py --stats            # 只看统计
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from bisect import bisect_right
from dataclasses import dataclass, field, fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chunk_core import split_with_offsets  # 同一套切法，不再复制一份


ROOT = Path(__file__).resolve().parents[1]
PROFILE_DIR = ROOT / "profiles"
DEFAULT_PROFILE = PROFILE_DIR / "docB.json"

HEADING_RE = re.compile(r"^第[一二三四五六七八九十百零〇0-9]{1,4}(篇|章|节)")


@dataclass
class Profile:
    """一份文档的方言配置。从 profiles/<name>.json 读。"""
    name: str = "unnamed"
    drop_types: tuple[str, ...] = ("page_number", "image")
    watermark_patterns: tuple[str, ...] = ()
    skip_pages: tuple[int, ...] = ()
    toc_pages: tuple[int, ...] = ()
    table_mode: str = "inline"          # inline=剥标签混进正文 / row=一行一块带表头 / index=整表一块+指标名索引 / drop=整表丢
    max_chars: int = 512
    overlap: int = 102

    @classmethod
    def load(cls, path: Path) -> "Profile":
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in raw.items() if k in known}
        for key in ("drop_types", "watermark_patterns", "skip_pages", "toc_pages"):
            if key in kwargs:
                kwargs[key] = tuple(kwargs[key])
        return cls(**kwargs)


def parse_list_str(s):
    """table_caption / table_footnote 是字符串形式的 list，如 "['注：①…']"。"""
    if not s:
        return []
    if isinstance(s, list):
        return s
    try:
        v = ast.literal_eval(s)
        return v if isinstance(v, list) else []
    except (ValueError, SyntaxError):
        return []


def strip_html(s: str) -> str:
    """表格 HTML → 纯文字。单元格之间空格，行之间换行。"""
    s = re.sub(r"</t[dh]>", " ", s)
    s = re.sub(r"</tr>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    return s.replace("&nbsp;", " ").replace("&amp;", "&")


WARNINGS: list[str] = []  # 结构自检发现的问题，跑完统一打印并落盘

CELL_RE = re.compile(r"<t[dh]([^>]*)>(.*?)</t[dh]>", re.S | re.I)
SPAN_ATTR_RE = re.compile(r"(rowspan|colspan)\s*=\s*[\"']?\s*(\d+)", re.I)


def _cell_text(body: str) -> str:
    return re.sub(r"<[^>]+>", "", body).replace("&nbsp;", " ").replace("&amp;", "&").strip()


def parse_table_grid(html: str) -> tuple[list[list[tuple[str, int, int]]], list[list[str],], list[tuple[int, int, int]]]:
    """解析表格成三部分：声明行（declared）、展开后的网格（grid）、没填满的行（holes）。

    declared  每行**声明**的格子 [(文字, rowspan, colspan)]。认表名行 / 表头行要用它，
              因为这两类判断看的是“这一行声明了几个格”，不能被 colspan 提前撑开。
    grid      展开后的等宽网格，跨行 / 跨列的值已填进它覆盖的每一格。
    holes     展开后仍有格位没填上的行 [(行索引, 实到格数, 应有格数)]。
              正常情况下 rowspan/colspan 会把每一行补齐；补不齐说明解析器丢格又没标合并，
              这时候任何算法都只能猜——所以单独记下来报警，而不是默默猜。

    为什么要分两份数据：第 15 页的“经济发展”带着 rowspan="3"，它自己声明管三行；
    第 17 页的“01”没有 rowspan，续行是 MinerU 留的空 <td></td>。前者是声明、后者是留白，
    展开后都能落到正确位置——不再需要“格数少一格就猜缺的是第 1 列”。
    """
    declared: list[list[tuple[str, int, int]]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells: list[tuple[str, int, int]] = []
        for attrs, body in CELL_RE.findall(tr):
            rs = cs = 1
            for name, num in SPAN_ATTR_RE.findall(attrs):
                if name.lower() == "rowspan":
                    rs = max(1, int(num))
                else:
                    cs = max(1, int(num))
            cells.append((_cell_text(body), rs, cs))
        if cells:
            declared.append(cells)
    if not declared:
        return [], [], []

    ncols = max(sum(cs for _, _, cs in row) for row in declared)
    nrows = len(declared)
    grid = [["" for _ in range(ncols)] for _ in range(nrows)]
    taken = [[False] * ncols for _ in range(nrows)]
    for r, row in enumerate(declared):
        c = 0
        for text, rs, cs in row:
            while c < ncols and taken[r][c]:
                c += 1
            if c >= ncols:
                break
            for dr in range(rs):
                for dc in range(cs):
                    rr, cc = r + dr, c + dc
                    if rr < nrows and cc < ncols:
                        grid[rr][cc] = text
                        taken[rr][cc] = True
            c += cs
    holes = [(r, sum(taken[r]), ncols) for r in range(nrows) if sum(taken[r]) < ncols]
    return declared, grid, holes


def parse_table_rows(html: str) -> list[list[str]]:
    """兼容旧调用：只取展开后的纯文本网格。"""
    return parse_table_grid(html)[1]


def align_row(head: list[str], cells: list[str], group: str) -> tuple[list[tuple[str, str]], str]:
    """把一行数据按表头对齐。

    表名行、表头行长度都不一样，组内数据行还会少一格（类别列纵向合并在 HTML 里丢了）。
    少一格时按“组名列缺位”处理，继承上一行记下的组名，其余列按顺序对上。
    """
    if not head:
        return [(None, c) for c in cells], group
    if len(cells) == len(head):
        pairs = list(zip(head, cells))
        if cells and cells[0].strip():
            group = cells[0].strip()
        return pairs, group
    if len(cells) == len(head) - 1:
        pairs = [(head[0], group)] + list(zip(head[1:], cells))
        return pairs, group
    n = min(len(head), len(cells))
    return list(zip(head[-n:], cells[-n:])), group


def table_chunks(tb: dict, prof: Profile) -> list[str]:
    """按 table_mode 把一张表变成若干块。row 模式每块都带列名，指标名和值不分离。"""
    cap = tb.get("caption") or ""
    grid = tb.get("rows") or []
    declared = tb.get("declared")
    if declared is None:  # 老调用方只给 rows，当作每格独立、无跨行
        declared = [[(c, 1, 1) for c in r] for r in grid]
    for r, got, want in (tb.get("holes") or []):
        WARNINGS.append(f"第 {tb.get('page', '?')} 页 表「{(cap or '无表名')[:18]}」"
                        f"第 {r + 1} 行只填到 {got}/{want} 格：解析器丢了格又没标合并，这一行只能猜")
    if not grid:
        raw = tb.get("raw") or ""
        return [f"{cap}\n{raw}" if cap else raw] if raw.strip() else []

    if prof.table_mode == "index":
        full = "\n".join(" | ".join(r) for r in grid)
        names = "\n".join("｜".join(c for c in r[:2] if c) for r in grid if any(r[:2]))
        out = []
        if full.strip():
            out.append(f"{cap}\n{full}" if cap else full)
        if names.strip():
            out.append(f"{cap}｜指标\n{names}" if cap else names)
        return out

    # row 模式：剥表名 → 认表头 → 按行切，首格为空的续行并回上一条
    title = ""
    if len(declared[0]) == 1:  # 声明了 1 个格（含 colspan 通栏）= 表名行
        title = declared[0][0][0].strip()
        declared = declared[1:]
        grid = grid[1:]
    if not grid:
        return []

    # 表头：首行声明了不止一格、且首格不是纯序号。专栏类版面常常没有表头行（表头印在图里）
    head: list[str] = []
    if len(declared[0]) >= 2 and not re.fullmatch(r"\d+", grid[0][0].strip()):
        head = grid[0]
        data = grid[1:]
    else:
        data = grid

    label = cap or title
    out: list[str] = []
    group = ""
    for r in data:
        if not any(c.strip() for c in r):
            continue
        # 首格为空 = 这一格跟上面是跨行合并的，属于上一条的续行，拼回去
        if r[0].strip() == "" and out:
            tail = "｜".join(c for c in r if c.strip())
            if tail:
                out[-1] = out[-1] + "\n" + tail
            continue
        pairs, group = align_row(head, r, group)
        line = "｜".join(f"{k} {v}" if k else v for k, v in pairs if v.strip())
        if not line.strip():
            continue
        out.append(f"{label}\n{line}" if label else line)
    return out


def reorder_two_column(items: list[dict]) -> list[dict]:
    """双栏页按“先左栏、再右栏”重排；单栏页原样返回，一个字不动。

    判据用 bbox 的**边界**，不用中心：
      左栏 = 右边界 <= 中线
      右栏 = 左边界 >= 中线
      跨中 = 左边界 < 中线 < 右边界（页眉 / 页脚 / 居中标题那一类）

    为什么用边界：第 54 页有块中心 x=503、504，只差 1 会一个判左一个判右，
    纯属随机。而那些“居中块”其实是横跨两栏的页眉页脚。
    只有左栏 >= 2 块、右栏 >= 2 块时才认为这页是双栏。

    动机：MinerU 的版面检测其实把两栏切得整整齐齐（第 54 页左右两个 table
    bbox 分别是 [68,119,495,461] 与 [510,118,936,460]，中间留 15 像素缝），
    但它输出的顺序是“从上到下、从左到右”的扫描序。双栏文档（尤其中葡对照）
    照这个顺序串，就会左栏一句中文、右栏一句葡文，交替缝在同一段里。
    """
    pages: dict[int, list[dict]] = {}
    for it in items:
        pages.setdefault(int(it.get("page_idx", 0)), []).append(it)

    out: list[dict] = []
    for page in sorted(pages):
        blocks = pages[page]
        boxes = [b["bbox"] for b in blocks if b.get("bbox")]
        if not boxes:
            out.extend(blocks)
            continue
        x0, x1 = min(b[0] for b in boxes), max(b[2] for b in boxes)
        if x1 <= x0:
            out.extend(blocks)
            continue
        mid = (x0 + x1) / 2

        left = [b for b in blocks if b.get("bbox") and b["bbox"][2] <= mid]
        right = [b for b in blocks if b.get("bbox") and b["bbox"][0] >= mid]
        if len(left) < 2 or len(right) < 2:
            out.extend(blocks)          # 单栏页，走原路径
            continue

        left_ids = {id(b) for b in left}
        right_ids = {id(b) for b in right}
        span = [b for b in blocks if id(b) not in left_ids and id(b) not in right_ids]

        key = lambda b: (b["bbox"][1], b["bbox"][0])
        out.extend(sorted(span, key=key))
        out.extend(sorted(left, key=key))
        out.extend(sorted(right, key=key))
    return out


def rebuild(items: list[dict], prof: Profile):
    """把 content_list 复原成一条连续文本，并记下标题位置。

    返回 (全文, spans, titles, tables)
      spans  每项 (起始, 结束, 页码1起算, 类型)
      titles 每项 (偏移, 标题文字)
      tables table_mode 为 row/index 时，表格不进正文流，单独收在这里
    """
    parts: list[str] = []
    spans: list[tuple[int, int, int, str]] = []
    titles: list[tuple[int, str]] = []
    tables: list[dict] = []
    cursor = 0

    for it in reorder_two_column(items):
        t = it.get("type")
        page = int(it.get("page_idx", 0)) + 1

        if t in prof.drop_types or page in prof.skip_pages:
            continue

        if t == "text":
            s = (it.get("text") or "").strip()
            if not s or any(p in s for p in prof.watermark_patterns):
                continue
        elif t == "list":
            s = "\n".join(str(x) for x in (it.get("list_items") or [])).strip()
            if not s:
                continue
        elif t == "table":
            if prof.table_mode == "drop":
                continue
            cap = parse_list_str(it.get("table_caption"))
            foot = parse_list_str(it.get("table_footnote"))
            raw = it.get("table_body") or ""
            if prof.table_mode in ("row", "index"):
                declared, grid, holes = parse_table_grid(raw)
                tables.append({
                    "page": page,
                    "caption": cap[0] if cap else "",
                    "rows": grid,
                    "declared": declared,
                    "holes": holes,
                    "raw": strip_html(raw),
                })
                continue
            body = strip_html(raw)
            s = "\n".join(x for x in [(cap[0] if cap else ""), body, (foot[0] if foot else "")] if x).strip()
            if not s:
                continue
        else:
            continue

        # 标题：MinerU 用 text_level==1 标，且要过正则、跳过目录页
        if t == "text" and it.get("text_level") == 1 and page not in prof.toc_pages:
            head = s.replace("\n", " ").strip()
            if HEADING_RE.match(head):
                titles.append((cursor, head))

        parts.append(s)
        spans.append((cursor, cursor + len(s), page, t))
        cursor += len(s)

    return "".join(parts), spans, titles, tables


def page_range(start: int, end: int, spans: list[tuple[int, int, int, str]]) -> tuple[int, int]:
    """用字符偏移反查起止页码。"""
    starts = [sp[0] for sp in spans]
    i = max(0, bisect_right(starts, start) - 1)
    j = max(0, bisect_right(starts, end - 1) - 1)
    return spans[i][2], spans[j][2]


def split_by_titles(text: str, spans, titles, prof: Profile):
    """先按标题分段，段内再按 512 字装箱。返回 (块文本, 起偏移, 止偏移, section_path)。"""
    bounds = sorted(set([0] + [off for off, _ in titles if off > 0] + [len(text)]))
    out = []
    for i in range(len(bounds) - 1):
        lo, hi = bounds[i], bounds[i + 1]
        seg = text[lo:hi]
        if not seg:
            continue
        title = ""
        for off, head in titles:
            if off == lo:
                title = head
                break
        for piece, s, e in split_with_offsets(seg, prof.max_chars, prof.overlap):
            body, shift = piece, 0
            # 段首那块的开头就是标题本身，剥掉，避免 text 里标题出现两次（docA v2 同口径）
            if title and body.startswith(title):
                body = body[len(title):].lstrip("\n")
                shift = len(piece) - len(body)
            if not body.strip():
                continue
            s_abs = lo + s + shift
            out.append((body, s_abs, s_abs + len(body), title))
    return out


def build_records(items: list[dict], prof: Profile) -> list[dict]:
    text, spans, titles, tables = rebuild(items, prof)
    pieces = split_by_titles(text, spans, titles, prof)
    prefix = prof.name or "doc"
    records = []
    for body, s, e, title in pieces:
        p_start, p_end = page_range(s, e, spans)
        records.append({
            "chunk_id": "",
            "doc": prof.name,
            "page_start": p_start,
            "page_end": p_end,
            "section_path": title,
            "text": f"{title}\n{body}" if title else body,
            "raw_text": body,
        })

    for tb in tables:
        for piece in table_chunks(tb, prof):
            records.append({
                "chunk_id": "",
                "doc": prof.name,
                "page_start": tb["page"],
                "page_end": tb["page"],
                "section_path": tb["caption"],
                "text": piece,
                "raw_text": piece,
            })

    records.sort(key=lambda r: r["page_start"])
    for i, r in enumerate(records, 1):
        r["chunk_id"] = f"{prefix}-{i:04d}"
    return records, text, titles


def main() -> None:
    ap = argparse.ArgumentParser(description="通用切块器（content_list 输入 + 每文档一份 profile）")
    ap.add_argument("--profile", type=Path, default=None,
                    help="profile.json 路径；不给就用通用默认（table_mode=inline、512 字、重叠 102）")
    ap.add_argument("--content", type=Path, default=None, help="content_list.json 路径；不给就用 profile 同目录约定")
    ap.add_argument("--out", type=Path, default=None, help="输出 jsonl")
    ap.add_argument("--stats", action="store_true", help="只打印统计，不写文件")
    ap.add_argument("--max-chars", type=int, default=None, help="覆盖 profile 的字数上限（默认 512）")
    args = ap.parse_args()

    if args.profile:
        prof = Profile.load(args.profile)
    else:
        prof = Profile()
    if args.max_chars:
        prof.max_chars = args.max_chars
    content = args.content or (ROOT / "out" / "parse" / f"r1-{prof.name}-hybrid" / f"{prof.name}-scan" / "hybrid_auto" / f"{prof.name}-scan_content_list.json")
    if not content.exists():
        raise SystemExit(f"找不到 content_list：{content}\n  没给 --profile 时要显式传 --content")
    out_path = args.out or (ROOT / "out" / "data" / "chunks" / f"chunks_{prof.name}.jsonl")

    items = json.loads(content.read_text(encoding="utf-8"))
    records, text, titles = build_records(items, prof)

    chars = [len(r["raw_text"]) for r in records]
    print(f"profile：{(args.profile.name if args.profile else '通用默认')}（{prof.name}）")
    print(f"全文复原：{len(text)} 字符，识别到 {len(titles)} 个标题")
    print(f"切出：{len(records)} 块")
    print(f"字数：最长 {max(chars)}，最短 {min(chars)}，平均 {sum(chars)//len(chars)}")
    print(f"页号范围：{records[0]['page_start']} – {records[-1]['page_end']}")

    if args.stats:
        return

    with out_path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"已写入 {out_path}")

    # 结构自检：表格展开后有没有补不齐的行。补不齐=解析器丢格又没标合并，切块时只能猜
    warn_path = ROOT / "out" / "checks" / "parse_warnings.txt"
    warn_path.parent.mkdir(parents=True, exist_ok=True)
    if WARNINGS:
        print(f"\n⚠ 表结构自检：{len(WARNINGS)} 处可疑")
        for w in WARNINGS:
            print("   " + w)
        warn_path.write_text("\n".join(WARNINGS) + "\n", encoding="utf-8")
        print(f"（已写入 {warn_path}）")
    else:
        print("\n表结构自检：所有表格每行的格位都补齐了，没有丢格")
        if warn_path.exists():
            warn_path.unlink()


if __name__ == "__main__":
    main()
