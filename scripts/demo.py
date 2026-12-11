r"""端到端演示：问题 → 检索前五 → 高亮框 → 一页 HTML。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\demo.py --qid s22 s16 c08
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from html import escape
from pathlib import Path

import numpy as np
import pymupdf

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
GOLD = ROOT / "gold" / "qa.csv"
RESULTS = ROOT / "results"
MODEL = r"D:\models\bge-m3"

DOCS = {
    "docB": {
        "chunks": OUT / "data" / "chunks" / "chunks_docB.jsonl",
        "emb": OUT / "data" / "emb" / "emb_docB.npy",
        "content": (OUT / "parse" / "r1-docB-hybrid" / "docB-scan" / "hybrid_auto"
                    / "docB-scan_content_list.json"),
        "pdf": ROOT / "docs" / "docB-scan.pdf",
        "kind": "scan", "pages": 60, "n_chunks": 212, "slug": "", "merge": "demo.html",
    },
    "docA": {
        "chunks": OUT / "data" / "chunks" / "chunks_v2_256.jsonl",
        "emb": OUT / "data" / "emb" / "emb_v2_256.npy",
        "content": None,
        "pdf": ROOT / "docs" / "docA-text.pdf",
        "kind": "text", "pages": 147, "n_chunks": 398, "slug": "docA-", "merge": "demo-docA.html",
    },
}


def detect_kind(pdf_path: Path) -> tuple[str, dict]:
    """抽样三页判断是扫描件还是文字版：看页均有效字数、页均图像数。

    判据（两份真实文档实测都判对）：
        页均有效字 >= 50 且 页均图 < 0.5  → 文字版
        否则                              → 扫描件
    """
    d = pymupdf.open(pdf_path)
    n = len(d)
    idx = [0, n // 2, n - 1] if n >= 3 else list(range(n))
    chars = sum(len(d[i].get_text().strip()) for i in idx) / len(idx)
    imgs = sum(len(d[i].get_images(full=True)) for i in idx) / len(idx)
    d.close()
    kind = "text" if chars >= 50 and imgs < 0.5 else "scan"
    return kind, {"chars": round(chars, 1), "imgs": round(imgs, 2), "sampled": len(idx)}


def pick_cfg(args) -> tuple[str, dict]:
    """决定走哪条线：给了 --pdf 就自己判类型并匹配已备料配置，否则用 --doc。"""
    if not args.pdf:
        return args.doc, DOCS[args.doc]

    pdf = Path(args.pdf).resolve()
    if not pdf.exists():
        raise SystemExit(f"找不到这个文件：{pdf}")

    kind, ev = detect_kind(pdf)
    label = "文字版" if kind == "text" else "扫描件"
    print(f"判定：{pdf.name} → {label}（抽样 {ev['sampled']} 页，"
          f"页均有效字 {ev['chars']}，页均图 {ev['imgs']}）")

    hit = [k for k, v in DOCS.items() if v["pdf"].resolve() == pdf]
    if hit:
        name = hit[0]
        if DOCS[name]["kind"] != kind:
            print(f"  注意：配置记为 {DOCS[name]['kind']}，探测判 {kind}，本次以配置为准")
        print(f"  命中已备料配置 → {name}（{DOCS[name]['n_chunks']} 块）")
        return name, DOCS[name]

    raise SystemExit(
        f"  这份 PDF 还没备料：判为{label}，但 out\\data 里没有它的块和向量。\n"
        f"  先跑解析（扫描件走 MinerU，文字版直接抽）→ 切块 → 编码，再回来跑 demo。"
    )


def body_of(chunk: dict) -> str:
    t = chunk["text"]
    return t.split("\n", 1)[1] if "\n" in t else t


def paint_of(chunk: dict, hint: str, answer: str) -> dict:
    """卡片里要涂的内容。表格行块涂数据行，正文块涂命中那一句。

    涂色不依赖坐标——这是它跟原文红框的分工：红框说“在哪一页”，涂色说“哪一句”。
    所以哪怕将来真拿到了行坐标，这里也不用改。
    """
    lines = chunk["text"].split("\n")
    if "｜" in chunk["text"] and len(lines) >= 2:
        return {"kind": "tablerow", "head": lines[0].strip(), "row": lines[1].strip()}

    body = body_of(chunk)
    words = [w for w in hint.replace("|", " ").split() if w]

    # docA 的表格块没有分隔符，整表文字连成一片（句号都少）：只摘含词的那一窗
    if len(body) > 200 and body.count("。") < 3:
        w = next((w for w in words if w in body), "")
        if not w:
            return {"kind": "plain", "text": body[:200]}
        at = body.find(w)
        pre = body[max(0, at - 34):at]
        post = body[at + len(w):at + len(w) + 44]
        pre = ("…" if at > 34 else "") + pre
        post = post + ("…" if at + len(w) + 44 < len(body) else "")
        return {"kind": "text", "pre": pre, "mark": w, "post": post}

    sents = [s for s in re.split(r"(?<=[。；！？])", body) if s.strip()]
    if not sents:
        return {"kind": "plain", "text": body[:200]}

    best = max(sents, key=lambda s: sum(1 for w in words if w in s))
    if sum(1 for w in words if w in best) == 0:
        return {"kind": "plain", "text": body[:200]}

    # 再细一层：按逗号、顿号切分句，只留含命中词的那一小句
    subs = [s for s in re.split(r"(?<=[，、：])", best) if s.strip()]
    sub = max(subs, key=lambda s: sum(1 for w in words if w in s))
    if len(sub) >= 8 and sum(1 for w in words if w in sub) > 0:
        best = sub

    seg = best
    if len(seg) > 60:  # 分句还过长才截窗口
        at, wlen = -1, 0
        for w in words:
            j = seg.find(w)
            if j >= 0:
                at, wlen = j, len(w)
                break
        if at >= 0:
            s = max(0, at - 16)
            e = min(len(seg), at + wlen + 30)
            head = "…" if s > 0 else ""
            tail = "…" if e < len(seg) else ""
            seg = head + seg[s:e] + tail

    i = body.find(best)
    pre, post = body[:i], body[i + len(best):]
    if len(pre) > 40:
        pre = "…" + pre[-40:]
    if len(post) > 60:
        post = post[:60] + "…"
    return {"kind": "text", "pre": pre, "mark": seg, "post": post}


def find_box(chunk: dict, content: list[dict], page_idx: int | None = None,
             hint: str = "") -> tuple[list[int], str, int]:
    """给一块在指定页上找位置。返回 (框, 类型, hint 词命中数)。"""
    pidx = page_idx if page_idx is not None else chunk["page_start"] - 1
    body = body_of(chunk)
    els = [e for e in content if e.get("page_idx") == pidx]

    if "｜" in chunk["text"]:
        for e in els:
            if e["type"] == "table":
                return e["bbox"], "table", 99

    cands = [e for e in els if e["type"] in ("text", "list")]
    if not cands:
        return [80, 80, 520, 760], "page", 0

    words = [w for w in hint.replace("|", " ").split() if w]

    def score(e: dict) -> int:
        t = e.get("text", "")
        return sum(1 for w in words if w in t) * 100 + len(set(body) & set(t))

    best = max(cands, key=score)
    t = best.get("text", "")
    return best["bbox"], "text", sum(1 for w in words if w in t)


def locate_lines(page, needle: str) -> list:
    """文字版专用：按字符定位，返回逐行矩形（PDF pt）。命中的话跨行会给多个框。

    不用 search_for——它按单行匹配，短语一跨行就搜不到（实测 0/4）。
    """
    key = needle.replace(" ", "").replace("　", "").replace("\n", "")
    if not key:
        return []
    d = page.get_text("rawdict")
    items, lid = [], -1
    for b in d["blocks"]:
        for ln in b.get("lines", []):
            lid += 1
            for sp in ln["spans"]:
                for ch in sp["chars"]:
                    if ch["c"].strip():
                        items.append((ch["c"], pymupdf.Rect(ch["bbox"]), lid))
    text = "".join(c for c, _, _ in items)
    at = text.find(key)
    if at < 0:
        return []
    groups: dict[int, list] = {}
    for _, r, l in items[at:at + len(key)]:
        groups.setdefault(l, []).append(r)
    out = []
    for l in sorted(groups):
        rs = groups[l]
        rr = rs[0]
        for x in rs[1:]:
            rr |= x
        out.append(rr)
    return out


def row_of(page, anchor) -> "pymupdf.Rect":
    """把一个小框横向扩成它所在的那一整行（表格题用：只框住指标名那一格不够，值在右边）。"""
    d = page.get_text("rawdict")
    y0, y1 = anchor.y0, anchor.y1
    rs = []
    for b in d["blocks"]:
        for ln in b.get("lines", []):
            for sp in ln["spans"]:
                for ch in sp["chars"]:
                    if not ch["c"].strip():
                        continue
                    r = pymupdf.Rect(ch["bbox"])
                    if y0 <= (r.y0 + r.y1) / 2 <= y1:
                        rs.append(r)
    if not rs:
        return anchor
    box = rs[0]
    for r in rs[1:]:
        box |= r
    return box


def span_area(rs) -> float:
    """一组矩形的外接框面积。不能把各自面积相加——48 个小框加起来不大，却能铺满整张表。"""
    if not rs:
        return 0.0
    box = rs[0]
    for r in rs[1:]:
        box |= r
    return box.width * box.height


def find_rects_text(pdf, chunk: dict, page_no: int, hint: str) -> tuple[list, str]:
    """docA 版 find_box：把块里的命中句定位回页面。返回 (逐行矩形, 定位到的文字)。

    降级顺序：分句（含词）→ 整句 → 关键词。先分句是因为文字版能到字级，
    没理由为了保险去框一整个长句（实测会把四行都涂上）。
    """
    page = pdf[page_no - 1]
    body = body_of(chunk)
    words = [w for w in hint.replace("|", " ").split() if w]

    sents = [s for s in re.split(r"(?<=[。；！？])", body) if s.strip()]
    best = max(sents, key=lambda s: sum(1 for w in words if w in s)) if sents else body

    page_area = page.rect.width * page.rect.height
    subs = [s for s in re.split(r"(?<=[，、：])", best) if s.strip()]
    for sb in sorted(subs, key=len, reverse=True):
        if any(w in sb for w in words):
            rs = locate_lines(page, sb)
            if rs and span_area(rs) <= page_area * 0.15:
                return rs, sb

    rs = locate_lines(page, best)
    if rs:
        if span_area(rs) <= page_area * 0.15:
            return rs, best
        # 框住一大片了，多半是没分隔符的表格块：退到指标名当锚点，再扩成整行
        rows = []
        for w in words:
            a = locate_lines(page, w)
            if a:
                rows.append(row_of(page, a[0]))
        if rows:
            return rows, "；".join(words[:3])
        return rs, best

    for w in sorted(words, key=len, reverse=True):
        rs = locate_lines(page, w)
        if rs:
            return rs, w
    return [], ""


def draw_box(tag: str, page_no: int, pdf_path: Path, *,
             box: list[int] | None = None, rects: list | None = None,
             slug: str = "") -> Path:
    """rects 给了就填色高亮（文字版）；否则按 0–1000 归一化 bbox 画空心框（扫描件）。"""
    doc = pymupdf.open(pdf_path)
    page = doc[page_no - 1]
    if rects:
        page.add_highlight_annot(rects)
    else:
        w, h = page.rect.width, page.rect.height
        rect = pymupdf.Rect(box[0] / 1000 * w, box[1] / 1000 * h,
                            box[2] / 1000 * w, box[3] / 1000 * h)
        page.draw_rect(rect, color=(0.78, 0.15, 0.15), width=2.2)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2))
    path = RESULTS / f"demo-hl-{slug}{tag}-p{page_no}.png"
    pix.save(path)
    return path


def run_one(row: dict, recs: list[dict], vecs: np.ndarray,
            model: SentenceTransformer, content, cfg: dict) -> dict:
    qv = model.encode([row["question"]], normalize_embeddings=True,
                      show_progress_bar=False)[0]
    order = np.argsort(-(vecs @ qv))[:5]
    pages = [int(p) for p in row["page"].split("|")]

    top = []
    first_hit = None
    for rank, idx in enumerate(order, 1):
        c = recs[int(idx)]
        covered = [p for p in pages if c["page_start"] <= p <= c["page_end"]]
        if covered and first_hit is None:
            first_hit = c
        top.append({
            "rank": rank, "chunk_id": c["chunk_id"],
            "pages": f"{c['page_start']}-{c['page_end']}",
            "sim": float(vecs[int(idx)] @ qv),
            "hit": bool(covered),
            "covered": "、".join(f"p{p}" for p in covered) if covered else "",
            "snippet": body_of(c)[:200].replace("\n", " "),
            "paint": paint_of(c, row["chunk_hint"], row["answer"]) if covered else None,
        })
    assert first_hit is not None, f"{row['qid']} 前五没有命中块"

    if cfg["kind"] == "text":
        pdf = pymupdf.open(cfg["pdf"])
        best_page, best_needle, best_rects = first_hit["page_start"], "", []
        for page_no in range(first_hit["page_start"], first_hit["page_end"] + 1):
            rs, needle = find_rects_text(pdf, first_hit, page_no, row["chunk_hint"])
            if len(needle) > len(best_needle):
                best_page, best_needle, best_rects = page_no, needle, rs
        if best_rects:
            img = draw_box(row["qid"], best_page, cfg["pdf"], rects=best_rects, slug=cfg["slug"])
        else:  # 一个字都没定位到，退整页框
            best_page = first_hit["page_start"]
            img = draw_box(row["qid"], best_page, cfg["pdf"], box=[40, 40, 960, 960], slug=cfg["slug"])
        pdf.close()
    else:
        best_page, best_hit, best_box = first_hit["page_start"], -1, None
        for page_no in range(first_hit["page_start"], first_hit["page_end"] + 1):
            box, _, hit_words = find_box(first_hit, content, page_no - 1, row["chunk_hint"])
            if hit_words > best_hit:
                best_page, best_hit, best_box = page_no, hit_words, box
        best_needle = ""
        img = draw_box(row["qid"], best_page, cfg["pdf"], box=best_box, slug=cfg["slug"])

    print(f"  {row['qid']}｜{row['question']}")
    print(f"    命中块 {first_hit['chunk_id']} p{first_hit['page_start']}-{first_hit['page_end']}"
          f"｜高亮 p{best_page} → {img.name}")

    return {
        "qid": row["qid"], "question": row["question"], "answer": row["answer"],
        "page": row["page"], "hit_chunk": first_hit["chunk_id"],
        "hit_page": best_page, "top": top, "needle": best_needle,
        "img": str(img).replace("\\", "/"),
    }


HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<style>
 *{box-sizing:border-box;margin:0;padding:0}
 body{background:#f6f7f9;color:#1f2329;font-family:"Microsoft YaHei","PingFang SC",sans-serif}
 .wrap{width:100%;max-width:1760px;margin:0 auto;padding:52px 60px 72px}
 h1{font-size:36px;font-weight:700;letter-spacing:-.3px}
 .sub{margin-top:12px;font-size:16px;color:#63707c;line-height:1.7}
 .q{margin-top:34px;background:#fff;border-radius:16px;padding:26px 28px;box-shadow:0 2px 10px rgba(20,30,50,.07)}
 .qt{font-size:22px;font-weight:700}
 .qa{margin-top:8px;font-size:15px;color:#63707c}
 .qa b{color:#2e7d32}
 .cards{margin-top:16px;display:flex;flex-direction:column;gap:8px}
 .card{display:flex;gap:14px;align-items:flex-start;padding:10px 14px;border-radius:10px;background:#f9fafb}
 .card.hit{background:#fff;border-left:4px solid #2e7d32;box-shadow:0 1px 5px rgba(20,30,50,.07)}
 .rk{width:26px;font-weight:700;color:#63707c;font-size:15px}
 .card.hit .rk{color:#2e7d32}
 .meta{width:250px;font-size:13.5px;color:#4a5561}
 .meta b{display:block;font-size:14.5px;color:#1f2329}
 .cov{color:#2e7d32;font-size:12.5px}
 .txt{flex:1;font-size:14px;line-height:1.6;color:#3a434d}
 .thead{font-size:12.5px;color:#7a8590;margin-bottom:5px}
 .rowline{display:inline-block;background:#FFE066;border-left:4px solid #D9A441;padding:5px 10px;
   border-radius:4px;font-size:14px;line-height:1.55;color:#3a434d}
 .mark{background:#FFE066;box-shadow:inset 3px 0 0 #D9A441;padding:1px 4px;border-radius:3px}
 .shot{margin-top:18px}
 .shot img{width:1300px;max-width:100%;height:auto;border:1px solid #e3e7ec;border-radius:10px}
 .cap{margin-top:8px;font-size:13px;color:#98a2ac}
</style></head><body><div class="wrap">
"""


def build_html(items: list[dict], path: Path, cfg: dict) -> None:
    parts = [HTML_HEAD]
    parts.append("<h1>问一句，指到那一页、那一句</h1>")
    if cfg["kind"] == "text":
        parts.append(f'<p class="sub">{cfg["pages"]} 页文字版 · {cfg["n_chunks"]} 块 · bge-m3 检索 · '
                     f'黄底直接压在原文的那句话上。文字层每个字都有坐标，所以不用退到块级框，'
                     f'命中的是哪几个字，就只涂哪几个字。</p>')
    else:
        parts.append(f'<p class="sub">{cfg["pages"]} 页扫描件 · {cfg["n_chunks"]} 块 · bge-m3 检索 · '
                     f'挑了三道真实题：s22 与 s16 是单页正文、c08 跨两页。绿杠是落在答案页上的块，'
                     f'黄底是命中的那一句（表格块则是那一行），红框是它在原文里的位置。</p>')
    for it in items:
        cards = []
        for c in it["top"]:
            cls = "card hit" if c["hit"] else "card"
            tag = f'　<span class="cov">覆盖 {c["covered"]}</span>' if c["covered"] else ""
            p = c.get("paint")
            if p and p["kind"] == "tablerow":
                inner = (f'<div class="thead">{escape(p["head"])}</div>'
                         f'<div class="rowline">{escape(p["row"])}</div>')
            elif p and p["kind"] == "text":
                inner = (f'{escape(p["pre"])}<span class="mark">{escape(p["mark"])}</span>'
                         f'{escape(p["post"])}')
            else:
                inner = escape(c["snippet"])
            cards.append(
                f'<div class="{cls}"><div class="rk">{c["rank"]}</div>'
                f'<div class="meta"><b>{c["chunk_id"]}</b>p{c["pages"]}　相似度 {c["sim"]:.3f}{tag}</div>'
                f'<div class="txt">{inner}</div></div>'
            )
        if cfg["kind"] == "text":
            if it.get("needle"):
                n = it["needle"]
                n = n if len(n) <= 46 else n[:46] + "…"
                cap = f"第 {it['hit_page']} 页原图，黄底就是「{n}」"
            else:
                cap = f"第 {it['hit_page']} 页原图，这句没定位到，退了整页框"
        else:
            cap = f"第 {it['hit_page']} 页原图，红框是这句话所在的位置"
        others = [p for p in it["page"].split("|") if p != str(it["hit_page"])]
        if others:
            cap += f"；另一页 p{others[0]} 也在前五里被指到"
        parts.append(
            f'<div class="q"><div class="qt">{it["qid"]}　{it["question"]}</div>'
            f'<div class="qa">标准答案：<b>{it["answer"]}</b>　·　答案页 {it["page"]}'
            f'　·　命中块 {it["hit_chunk"]}</div>'
            f'<div class="cards">{"".join(cards)}</div>'
            f'<div class="shot"><img src="file:///{it["img"]}">'
            f'<div class="cap">{cap}</div></div></div>'
        )
    parts.append("</div></body></html>")
    path.write_text("\n".join(parts), encoding="utf-8")


def main() -> None:
    from sentence_transformers import SentenceTransformer

    ap = argparse.ArgumentParser(description="端到端演示：检索 + 高亮 + 一页 HTML")
    ap.add_argument("--qid", nargs="+", default=["s22"])
    ap.add_argument("--pdf", default=None,
                    help="给一个 PDF，自动判扫描件/文字版并选线（需该文档已备料）")
    ap.add_argument("--doc", default="docB", choices=list(DOCS))
    args = ap.parse_args()
    name, cfg = pick_cfg(args)

    recs = [json.loads(line) for line in cfg["chunks"].open(encoding="utf-8")]
    vecs = np.load(cfg["emb"])
    content = json.load(cfg["content"].open(encoding="utf-8")) if cfg["content"] else None
    rows = list(csv.DictReader(GOLD.open(encoding="utf-8-sig")))
    by_id = {r["qid"]: r for r in rows}

    model = SentenceTransformer(MODEL, device="cpu")
    print(f"{name}：块 {len(recs)}，向量 {vecs.shape}")
    items = [run_one(by_id[q], recs, vecs, model, content, cfg) for q in args.qid]

    for it in items:
        single = RESULTS / f"demo-{cfg['slug']}{it['qid']}.html"
        build_html([it], single, cfg)
        print("单条展示页 →", single)
    if len(items) > 1:
        html = RESULTS / cfg["merge"]
        build_html(items, html, cfg)
        print("合并展示页 →", html)


if __name__ == "__main__":
    main()
