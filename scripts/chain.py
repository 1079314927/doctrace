r"""一条命令吃一份 PDF：细节问答 → 五候选回框；或全文概览 → 章节抽样。

和 demo.py 的分工：
  demo.py   验收用。有标准答案（gold\qa.csv 给了答案页），能算「命中没命中」，能断言
            「前五必须有一个落在答案页」。
  chain.py  入口用。没有标准答案——用户随手传一份 PDF、问一句话，没人知道答案在第几页。
            所以它不做命中判定，只做三件事：找出最像的五块、每块定位回原文、出一页。

为什么要摊开五个候选：docA 30 题实测，纯向量第一名只有 63.3%，向量+BM25 混合到 80.0%，
但前五命中是 100%。第一名有八成把握，正确答案却一定在前五里——所以五个都标，让人自己核。

用法：
    cd D:\Code\doctrace-spike
    & .\.venv-doctrace\Scripts\python.exe .\scripts\chain.py --pdf .\docs\docA-text.pdf --q "十三五时期基本医疗保险覆盖了多少人？"
    & .\.venv-doctrace\Scripts\python.exe .\scripts\chain.py --pdf .\docs\docA-text.pdf --mode summary --focus "第三篇"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from html import escape
from importlib.metadata import PackageNotFoundError, version as pkg_version
from pathlib import Path

import numpy as np
import pymupdf

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bm25 as bm  # noqa: E402
import answer_core as ac  # noqa: E402
from chunk_window import ChunkWindow  # noqa: E402
from demo import (  # noqa: E402
    HTML_HEAD,
    MODEL,
    OUT,
    RESULTS,
    ROOT,
    body_of,
    detect_kind,
    find_box,
    locate_lines,
)
from chunk_text import build_chunks  # noqa: E402
from embed_chunks import embed  # noqa: E402
from split_question import split_question  # noqa: E402

CHUNK_DIR = OUT / "data" / "chunks"
EMB_DIR = OUT / "data" / "emb"
PARSE_CACHE = OUT / "parse" / "cache"
PARSE_CACHE_SCHEMA = 1
MINERU_BACKEND = "hybrid-auto-engine"
MINERU_LANG = "ch"

ALPHA = 0.5      # 向量权重，BM25 取 1-ALPHA。实测 0.3–0.5 都是 80%，取 0.5 最稳
TOP_K = 5
COARSE_K = 20    # 精排前先粗排取这么多。不对 top-5 直接重排——那样没有可换的余地

# 表格是否按列名铺开（结构化）。2026-12-10 定：开。
# 依据：结构化 + 精排 = 30/30，Top1 从 26/30 = 86.7% 升到 27/30 = 90.0%，平均名次同为 1.20。
# 注意：单开结构化、不接精排会掉一条（混合 29/30 → 28/30，c04 出前五），
# 是精排把它拉回来的——这个开关和 COARSE_K 精排是一体的，别只留一半。
TABLE_STRUCT = True

# 精排模型（ModelScope 的缓存结构与 HF 不同：models/<命名空间>--<模型名>/snapshots/master）
RERANK_MODEL = Path(r"D:\models\modelscope\models\BAAI--bge-reranker-v2-m3\snapshots\master")

# 多目标问句（「A 与 B 分别是多少」）是否拆成子问题检索。2026-12-10 定：开。
# 依据：docB 22/30 → 23/30（补齐上限，c05 的 29 页从第 7 名进入前五），docA 30 题逐题不变。
# 合并策略是「基线前 3 条不动，子问题轮流补 2 条」——纯拆句（rr）会让 docA 两题从第 1 掉到
# 第 2，基线优先就伤不到原本答对的题。拆不开的题原样走基线，行为与不拆完全一致。
SPLIT_SUBQ = True
PER_SUB_TOP_K = 3   # 每个子问题取几条进合并池
SPLIT_KEEP = 3      # 基线前几条不动

# 两份已经备过料的文档，直接沿用旧产物，不重切
KNOWN = {
    # 2026-12-10 换成结构化块（405 块）。旧的平铺版是 chunks_v2_256.jsonl（398 块），保留不动
    "docA": {"chunks": CHUNK_DIR / "chunks_v2new_256.jsonl", "emb": EMB_DIR / "emb_v2new.npy"},
    "docB": {"chunks": CHUNK_DIR / "chunks_docB.jsonl", "emb": EMB_DIR / "emb_docB.npy"},
    # 第三份验证文档：299 页文字版、没有 PDF 书签，走版式推断切出来的
    "handbook": {"chunks": CHUNK_DIR / "chunks_handbook_256.jsonl", "emb": EMB_DIR / "emb_handbook_256.npy"},
}
KNOWN_STEM = {"docA-text": "docA", "docB-scan": "docB", "本科生学生手册": "handbook"}


def slug_of(pdf: Path) -> str:
    """产物名。已知文档沿用旧名，新文档用文件名（去掉空格和特殊字符）。"""
    stem = pdf.stem
    if stem in KNOWN_STEM:
        return KNOWN_STEM[stem]
    clean = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)
    return clean or "doc"


def best_sentence(chunk_text: str, question: str) -> str:
    """没有标准答案时，挑一块文字里跟问题最贴的一小段。

    两级：先按句号分句，再按逗号顿号切分句，取重叠分最高、长度不过分的那一段。
    为什么不用整句：这块的最后一句从「人民生活水平显著提高」一路到「2300 万套」，
    整句涂下去是五行全黄，等于没说指在哪儿。分句能缩到「基本医疗保险覆盖超过13亿人」。
    """
    q = set(re.sub(r"[\s，。？、；：！？“”‘’（）]", "", question))

    def score(s: str) -> float:
        return len(q & set(s)) / (len(s) + 1)

    sents = [s for s in re.split(r"(?<=[。；！？])", chunk_text) if s.strip()]
    if not sents:
        return chunk_text
    subs = [x for s in sents for x in re.split(r"(?<=[，、：])", s) if x.strip()]

    best_sub = max(subs, key=score) if subs else sents[0]
    best_sent = max(sents, key=score)
    # 分句只要不明显更差、且不太长，就优先用它——越短越像「指在哪儿」
    if len(best_sub) <= 60 and score(best_sub) >= score(best_sent) * 0.85:
        return best_sub
    return best_sent


_EVIDENCE_END = re.compile(r"[。；！？\n]")


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按句末标点和换行切句，返回原文区间，保留标点。"""
    spans = []
    start = 0
    for match in _EVIDENCE_END.finditer(text):
        end = match.end()
        if text[start:end].strip():
            spans.append((start, end))
        start = end
    if start < len(text) and text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _find_all(text: str, needle: str) -> list[int]:
    hits = []
    start = 0
    while needle:
        pos = text.find(needle, start)
        if pos < 0:
            break
        hits.append(pos)
        start = pos + 1
    return hits


def _evidence_sentence_score(piece: str, needle: str) -> tuple[float, int, int]:
    """选证据句：优先完整短句/列表句，排除目录、交叉引用和标题行。"""
    score = 0.0
    if "｜" in piece or " > " in piece:
        score -= 5
    if re.match(r"^\s*(?:\d{2}[=｜]|第[一二三四五六七八九十百\d]+[篇章节])", piece):
        score -= 3
    if "、" in piece:
        score += 1
    if len(piece) <= 100:
        score += 1
    if piece.rstrip().endswith(("。", "；", "！", "？")):
        score += 1
    if piece.count(needle) == 1:
        score += 1
    return score, -abs(len(piece) - 48), -len(piece)


def _evidence_bounds(body: str, sent_start: int, sent_end: int, pos: int,
                     needle_len: int, before: int, after: int) -> tuple[int, int]:
    """把证据窗收到命中点所在的完整分句；分句太短才退回句子。"""
    left = sent_start
    for char in "，：；\n":
        found = body.rfind(char, sent_start, pos)
        if found >= left:
            left = found + 1
    right = sent_end
    for char in "，。；！？\n":
        found = body.find(char, pos + needle_len, sent_end)
        if found >= 0:
            right = min(right, found + (1 if char in "。！？" else 0))
            break
    if right - left < 48 and sent_end - sent_start <= 160 and "｜" not in body[sent_start:sent_end]:
        left, right = sent_start, sent_end
    if right - left > 140:
        left = max(sent_start, pos - before)
        right = min(sent_end, pos + needle_len + after)
    return left, right


def evidence_html(body: str, needle: str, *, before: int = 48,
                  after: int = 70) -> tuple[str, bool]:
    """只展示命中证据所在的一句/一窗，不把整块摊开，也不点亮所有重复词。

    返回 (html, truncated)。truncated 为真时，调用方可提供“展开完整块”入口。
    """
    needle = (needle or "").strip()
    spans = _sentence_spans(body)
    if not needle or not spans:
        text = body[:260].strip()
        return escape(text), len(body.strip()) > len(text)

    hits = _find_all(body, needle)
    if not hits:
        text = body[:260].strip()
        return escape(text), len(body.strip()) > len(text)

    # 短词在块里重复时，选“完整短句 + 列表句”，并跳过 01=03｜ 这类目录行。
    choices = []
    for pos in hits:
        span = next((s for s in spans if s[0] <= pos < s[1]), (pos, pos + len(needle)))
        piece = body[span[0]:span[1]].strip()
        choices.append((_evidence_sentence_score(piece, needle), pos, span))
    _, pos, (sent_start, sent_end) = max(choices)

    left, right = _evidence_bounds(body, sent_start, sent_end, pos, len(needle),
                                   before, after)
    pre = body[left:pos]
    mark = body[pos:pos + len(needle)]
    post = body[pos + len(needle):right]
    if right < sent_end:
        post = post + "…"
    shown = f'{escape(pre)}<span class="mark">{escape(mark)}</span>{escape(post)}'
    return shown, (left > 0 or right < len(body.rstrip()))


def crop_img(pdf_path: Path, page_no: int, rects, out_path: Path, kind: str,
             pad: float = 8, zoom: float = 2.6, max_h: float = 190) -> Path:
    """只裁命中那一行，放大，把标注画在图上。

    不出整页、也不带上下文：整页缩到手机屏看不清字，带上下文又显得冗长。
    命中句通常一两行，只包住它，上下各留 8pt，图就矮、排版就松。
    """
    doc = pymupdf.open(pdf_path)
    page = doc[page_no - 1]
    boxes = [pymupdf.Rect(r) for r in rects]
    box = boxes[0]
    for r in boxes[1:]:
        box |= r
    if box.height > max_h:
        cut = box.y0 + max_h * 0.55
        boxes = [r for r in boxes if r.y0 <= cut] or [boxes[0]]
        box = boxes[0]
        for r in boxes[1:]:
            box |= r

    if kind == "text":
        for r in boxes:
            page.add_highlight_annot(r)
    else:
        for r in boxes:
            page.draw_rect(r, color=(0.86, 0.2, 0.2), width=2)

    clip = pymupdf.Rect(0, max(box.y0 - pad, 0), page.rect.x1, min(box.y1 + pad, page.rect.y1))
    pix = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom))
    pix.save(str(out_path))
    doc.close()
    return out_path


class Bar:
    """总进度条。各段把局部进度折算成全局百分比交给它，外部看到的是一根连续的 0–100。

    分段依据是实测耗时占比（docB 前 10 页：版面理解 161 秒、逐块生成 104 秒，
    docC 每页字数更多、逐块生成占比更高，所以解析整体给到 88%）。

    sink 是给二期网页预留的"旁路通道"：设了就每次刷新额外写一份 JSON，
    不设就只有屏幕这一路。它不参与任何计算，删掉不影响主流程，但删了网页就没得读——
    上线网页之前别删。用途说明见 main() 里 --progress 的注释和记录 15.18。
    """

    def __init__(self, sink: Path | None = None) -> None:
        self.last = 0.0
        self.pct = 0.0
        self.sink = sink

    def _emit(self, text: str, finished: bool = False) -> None:
        if not self.sink:
            return
        try:
            self.sink.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"pct": round(self.pct, 1), "text": text, "finished": finished},
                ensure_ascii=False,
            )
            # 先写临时文件再替换，避免网页轮询刚好读到半截 JSON。
            tmp = self.sink.with_name(self.sink.name + ".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.sink)
        except Exception:
            pass

    def at(self, pct: float, text: str, force: bool = False) -> None:
        self.pct = pct
        if not force and time.time() - self.last < 0.8:
            return
        self.last = time.time()
        print(f"\r  总进度 {pct:5.1f}% ｜ {text}   ", end="", flush=True)
        self._emit(text)

    def done(self, pct: float, text: str) -> None:
        self.pct = pct
        print(f"\r  总进度 {pct:5.1f}% ｜ {text}", flush=True)
        self._emit(text, finished=pct >= 100)


def _display_path(path: Path) -> str:
    """日志里尽量显示相对 out 的路径；缓存目录被改到别处时退回绝对路径。"""
    try:
        return str(path.relative_to(OUT))
    except ValueError:
        return str(path)


def pdf_sha256(pdf: Path) -> str:
    """按内容算指纹；同一份 PDF 改文件名也不会重复跑 MinerU。"""
    digest = hashlib.sha256()
    with pdf.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def material_tag(pdf: Path, max_chars: int, page_fallback: bool) -> str:
    """块/向量的内容缓存标签；把会影响切块和编码的开关都带上。"""
    digest = pdf_sha256(pdf)
    suffix = "_struct" if TABLE_STRUCT else ""
    fallback = "_pf" if page_fallback else ""
    model = Path(MODEL).name or "emb"
    return f"sha{digest[:16]}_{max_chars}{suffix}{fallback}_{model}"


def _mineru_version() -> str:
    try:
        return pkg_version("mineru")
    except PackageNotFoundError:
        return "unknown"


def find_cached_content_list(pdf: Path) -> Path | None:
    """命中同内容、同 MinerU 版本/参数的 content_list 才复用。"""
    digest = pdf_sha256(pdf)
    cache_dir = PARSE_CACHE / digest
    content = cache_dir / "content_list.json"
    meta_path = cache_dir / "meta.json"
    if not content.is_file() or not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    expected = {
        "schema": PARSE_CACHE_SCHEMA,
        "sha256": digest,
        "mineru_version": _mineru_version(),
        "backend": MINERU_BACKEND,
        "lang": MINERU_LANG,
    }
    if any(meta.get(key) != value for key, value in expected.items()):
        return None
    return content


def store_parse_cache(pdf: Path, content: Path, n_pages: int) -> Path:
    """把 MinerU 的 content_list 存到按 PDF 内容寻址的缓存目录。

    只缓存 content_list，不复制图片；`chunk_content.py` 会丢弃 image 类型，
    表格正文在 table_body 里，不依赖图片文件。
    """
    digest = pdf_sha256(pdf)
    cache_dir = PARSE_CACHE / digest
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "content_list.json"
    tmp = cache_dir / f"content_list.json.tmp.{time.time_ns()}"
    shutil.copyfile(content, tmp)
    tmp.replace(target)

    meta = {
        "schema": PARSE_CACHE_SCHEMA,
        "sha256": digest,
        "mineru_version": _mineru_version(),
        "backend": MINERU_BACKEND,
        "lang": MINERU_LANG,
        "pages": n_pages,
        "source": content.name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    meta_tmp = cache_dir / f"meta.json.tmp.{time.time_ns()}"
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_tmp.replace(cache_dir / "meta.json")
    return target


def _parse_batch_pages() -> int:
    """扫描件一次 MinerU 进程处理多少页。

    `0` 表示关闭分批，退回原来的一整份解析。默认 12 页：
    - 一小段失败只重跑这一小段，不用从第 1 页重来；
    - 8GB 显存下仍然只开 1 个 MinerU 进程，避免两个模型同时把显存撑爆。
    """
    raw = os.environ.get("DOCTRACE_PARSE_BATCH_PAGES", "12")
    try:
        return max(0, int(raw))
    except ValueError:
        return 12


def _run_mineru_page_range(pdf: Path, batch_dir: Path, start: int, end: int,
                           bar: Bar, p0: float, p1: float) -> Path:
    """跑 MinerU 的一个页范围，返回已把 page_idx 改回全局页码的 content_list。

    MinerU 的 `-s/-e` 是 0 基、包含 end；单跑一段时它输出的 page_idx 会从 0 重新数，
    所以这里统一加上 start，后面各段才能直接拼接。
    """
    exe = ROOT / ".venv-doctrace" / "Scripts" / "mineru.exe"
    if not exe.exists():
        raise SystemExit(f"找不到 MinerU：{exe}")

    pages = end - start + 1
    batch_dir.mkdir(parents=True, exist_ok=True)
    print(f"  [batch] 第 {start + 1}-{end + 1} 页（{pages} 页）", flush=True)
    bar.at(p0, f"加载解析模型（第 {start + 1}-{end + 1} 页）", force=True)
    t0 = time.time()

    proc = subprocess.Popen(
        [str(exe), "-p", str(pdf), "-o", str(batch_dir),
         "-b", MINERU_BACKEND, "-l", MINERU_LANG,
         "-s", str(start), "-e", str(end)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, encoding="utf-8", errors="replace",
    )
    assert proc.stdout is not None
    state = {"stage": 1}

    def report(line: str) -> None:
        if "Predict:" not in line:
            if "Traceback" in line or line.startswith(("Error", "ERROR", "RuntimeError")):
                print(f"\n  [MinerU] {line}", flush=True)
            return
        found = re.search(r"(\d+)\s*/\s*(\d+)\s*\[([\d:]+)\s*<\s*([\d:]+)", line)
        if not found:
            return
        done, total = int(found.group(1)), int(found.group(2))
        if not total:
            return
        if total == pages and state["stage"] == 1:
            local, word = 0.60 * done / total, "版面理解"
        else:
            state["stage"] = 2
            local, word = 0.60 + 0.40 * done / total, "逐块生成"
        bar.at(p0 + (p1 - p0) * local,
               f"第 {start + 1}-{end + 1} 页 {word} {done}/{total}")

    buf = ""
    while True:
        block = proc.stdout.read(512)
        if not block:
            break
        buf += block
        while True:
            cuts = [i for i in (buf.find("\r"), buf.find("\n")) if i >= 0]
            if not cuts:
                break
            cut = min(cuts)
            line, buf = buf[:cut].strip(), buf[cut + 1:]
            if line:
                report(line)
    proc.wait()
    if proc.returncode != 0:
        raise SystemExit(
            f"MinerU 第 {start + 1}-{end + 1} 页失败，返回码 {proc.returncode}；"
            f"已完成的分段会保留，重跑会从这里继续"
        )

    lists = sorted(batch_dir.rglob("*_content_list.json"))
    if not lists:
        raise SystemExit(f"MinerU 第 {start + 1}-{end + 1} 页跑完但没找到 content_list.json，去 {batch_dir} 看看")

    raw = json.loads(lists[0].read_text(encoding="utf-8"))
    for item in raw:
        if isinstance(item, dict):
            item["page_idx"] = int(item.get("page_idx") or 0) + start

    merged = batch_dir / "content_list.json"
    tmp = merged.with_name(merged.name + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(merged)
    bar.at(p1, f"第 {start + 1}-{end + 1} 页完成，{time.time() - t0:.0f} 秒", force=True)
    return merged


def _run_mineru_batched(pdf: Path, slug: str, n_pages: int, bar: Bar,
                        batch_pages: int) -> Path:
    """把扫描件拆成页段，逐段跑并落 checkpoint；中断后从已完成段继续。"""
    outdir = OUT / "parse" / f"r1-{slug}-hybrid"
    outdir.mkdir(parents=True, exist_ok=True)
    checkpoint = outdir / "checkpoint.json"
    digest = pdf_sha256(pdf)
    ranges = [(s, min(s + batch_pages - 1, n_pages - 1))
              for s in range(0, n_pages, batch_pages)]
    completed: list[str] = []

    if checkpoint.exists():
        try:
            old = json.loads(checkpoint.read_text(encoding="utf-8"))
            if (old.get("pdf_sha256") == digest and old.get("n_pages") == n_pages
                    and old.get("batch_pages") == batch_pages):
                completed = [str(x) for x in old.get("completed", [])]
            else:
                # 同一 slug 换了 PDF 或批次参数：旧分段不可信，整段重来。
                shutil.rmtree(outdir, ignore_errors=True)
                outdir.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError, TypeError):
            completed = []

    def save_checkpoint() -> None:
        payload = {
            "schema": 1,
            "pdf_sha256": digest,
            "n_pages": n_pages,
            "batch_pages": batch_pages,
            "completed": completed,
        }
        tmp = checkpoint.with_name(checkpoint.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(checkpoint)

    total = len(ranges)
    for idx, (start, end) in enumerate(ranges):
        key = f"{start}-{end}"
        base = 88.0 * idx / total
        span = 88.0 / total
        batch_dir = outdir / f"pages-{start:04d}-{end:04d}"
        content = batch_dir / "content_list.json"
        if key in completed and content.exists():
            bar.at(base + span, f"复用第 {idx + 1}/{total} 段（第 {start + 1}-{end + 1} 页）", force=True)
            print(f"  [batch] 复用第 {start + 1}-{end + 1} 页", flush=True)
            continue
        if key in completed:
            completed.remove(key)
            save_checkpoint()
        if batch_dir.exists():
            shutil.rmtree(batch_dir, ignore_errors=True)
        _run_mineru_page_range(pdf, batch_dir, start, end, bar, base, base + span)
        completed.append(key)
        save_checkpoint()

    entries: list[dict] = []
    for start, end in ranges:
        content = outdir / f"pages-{start:04d}-{end:04d}" / "content_list.json"
        if not content.exists():
            raise SystemExit(f"缺少第 {start + 1}-{end + 1} 页的分段结果：{content}")
        entries.extend(json.loads(content.read_text(encoding="utf-8")))

    final = outdir / f"{pdf.stem}_content_list.json"
    tmp = final.with_name(final.name + ".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(final)
    try:
        cached = store_parse_cache(pdf, final, n_pages)
        print(f"  解析缓存已写入 → {_display_path(cached)}", flush=True)
    except OSError as exc:
        print(f"  [cache] 解析缓存写入失败（不影响本次解析）：{exc}", flush=True)
    bar.done(88.0, f"解析完成（{total} 段，{n_pages} 页）")
    return final


def run_mineru(pdf: Path, slug: str, n_pages: int, bar: Bar) -> Path:
    """扫描件调 MinerU 解析。回来找 content_list.json。

    MinerU 的进度是**两段**，不是一段：
      第一段 `Predict: 4/10`  —— 按页跑版面理解，M 恰好等于 PDF 页数；
      第二段 `Predict: 88/124` —— 按块逐块生成文字，M 是总块数（页数的十几倍）。
    以前被 capture_output 全吞进内存，外面干等一个多小时看不到任何动静。
    这里流式读，两段分别折算到全局 0–52% 和 52–88%，剩余时间也一并透出来。
    """
    exe = ROOT / ".venv-doctrace" / "Scripts" / "mineru.exe"
    if not exe.exists():
        raise SystemExit(f"找不到 MinerU：{exe}")
    batch_pages = _parse_batch_pages()
    if batch_pages and n_pages > batch_pages:
        return _run_mineru_batched(pdf, slug, n_pages, bar, batch_pages)
    outdir = OUT / "parse" / f"r1-{slug}-hybrid"
    print("  扫描件要走 MinerU：先加载模型（约 15 秒），随后按页理解版面、再逐块生成文字…", flush=True)
    bar.at(0.0, f"加载解析模型（{n_pages} 页待处理）", force=True)
    t0 = time.time()

    proc = subprocess.Popen(
        [str(exe), "-p", str(pdf), "-o", str(outdir),
         "-b", MINERU_BACKEND, "-l", MINERU_LANG],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, encoding="utf-8", errors="replace",
    )
    assert proc.stdout is not None

    state = {"last": 0.0, "stage": 1, "total": 0}

    def report(line: str) -> None:
        # 只认 MinerU 的 `Predict:` 行。`Fetching 14 files: 14/14` 这种下载行
        # 的 M 不是页数，会抢先把 state 推进到第二段，必须挡掉。
        if "Predict:" not in line:
            if "Traceback" in line or line.startswith(("Error", "ERROR", "RuntimeError")):
                print(f"\n  [MinerU] {line}", flush=True)
            return
        found = re.search(r"(\d+)\s*/\s*(\d+)\s*\[([\d:]+)\s*<\s*([\d:]+)", line)
        if not found:
            return
        done, total = int(found.group(1)), int(found.group(2))
        if not total:
            return
        # 第一段的总数等于页数；一旦见过第二段（块级），就不再回认第一段
        if total == n_pages and state["stage"] == 1:
            base, span, word, unit = 0.0, 52.0, "版面理解", "页"
        else:
            state["stage"] = 2
            base, span, word, unit = 52.0, 36.0, "逐块生成", "块"
        state["total"] = total
        pct = base + span * (done / total)
        bar.at(pct, f"{word} 第 {done}/{total} {unit}　剩余 {found.group(4)}")

    buf = ""
    while True:
        block = proc.stdout.read(512)  # 块小一点，tqdm 的每一刷能尽快到达，不至于攒到最后才吐
        if not block:
            break
        buf += block
        while True:
            cuts = [i for i in (buf.find("\r"), buf.find("\n")) if i >= 0]
            if not cuts:
                break
            cut = min(cuts)
            line, buf = buf[:cut].strip(), buf[cut + 1:]
            if line:
                report(line)
    proc.wait()
    if proc.returncode != 0:
        raise SystemExit(f"MinerU 失败，返回码 {proc.returncode}")
    lists = sorted(outdir.rglob("*_content_list.json"))
    if not lists:
        raise SystemExit(f"MinerU 跑完但没找到 content_list.json，去 {outdir} 看看")
    content = lists[0]
    try:
        cached = store_parse_cache(pdf, content, n_pages)
        print(f"  解析缓存已写入 → {_display_path(cached)}", flush=True)
    except OSError as exc:
        print(f"  [cache] 解析缓存写入失败（不影响本次解析）：{exc}", flush=True)
    bar.done(88.0, f"解析完成，{time.time() - t0:.0f} 秒 → {content.name}")
    return content


def find_content_list(slug: str, pdf: Path, *, announce: bool = False) -> Path | None:
    """找这份文档的 MinerU content_list.json。

    先按 PDF 内容 hash 查缓存；再按本次解析目录找，最后按 PDF 文件名兜底。
    网页上传时 slug 是 job_id，MinerU 的输出文件名却取自 PDF 文件名，
    不能用 `*<slug>*` 去搜。
    """
    cached = find_cached_content_list(pdf)
    if cached:
        if announce:
            print(f"  复用解析缓存（同内容 sha256）→ {_display_path(cached)}", flush=True)
        return cached

    parse_dir = OUT / "parse" / f"r1-{slug}-hybrid"
    found = sorted(parse_dir.rglob("*_content_list.json")) if parse_dir.exists() else []
    if not found and slug in KNOWN and (OUT / "parse").exists():
        found = sorted((OUT / "parse").rglob(f"*{pdf.stem}*_content_list.json"))
    return found[0] if found else None


def ensure_material(pdf: Path, kind: str, slug: str, max_chars: int,
                    n_pages: int, bar: Bar, page_fallback: bool = False,
                    need_emb: bool = True) -> tuple[Path, Path]:
    """保证这份文档有块和向量。已有就跳过，没有就现做。返回 (chunks, emb)。"""
    if slug in KNOWN:
        bar.done(100.0, f"已有备料 → {KNOWN[slug]['chunks'].name}（无活可干，直达完成）")
        return KNOWN[slug]["chunks"], KNOWN[slug]["emb"]

    # 文件名带上内容指纹和切块模式：同一 PDF 换 job_id / 文件名也能复用块和向量；
    # 改了 max_chars、表格结构化或按页兜底则换 key，不会悄悄跑到旧产物上。
    tag = material_tag(pdf, max_chars, page_fallback)
    chunk_path = CHUNK_DIR / f"chunks_{tag}.jsonl"
    emb_path = EMB_DIR / f"emb_{tag}.npy"
    CHUNK_DIR.mkdir(parents=True, exist_ok=True)
    EMB_DIR.mkdir(parents=True, exist_ok=True)

    # 文字版没有解析这一步，把 88% 的解析区间省下来，切块从 0 起、编码吃掉剩下的
    c0, c1 = (0.0, 5.0) if kind == "text" else (88.0, 89.0)
    e0, e1 = (5.0, 100.0) if kind == "text" else (89.0, 100.0)

    if not chunk_path.exists():
        t0 = time.time()
        t_chunk = t0
        if kind == "text":
            bar.at(c0, f"逐页切块（{n_pages} 页）", force=True)
            records = build_chunks(pdf, slug, max_chars, table_struct=TABLE_STRUCT,
                                   page_fallback=page_fallback)
            CHUNK_DIR.mkdir(parents=True, exist_ok=True)
            with chunk_path.open("w", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            bar.done(c1, f"切块完成，{len(records)} 块，{time.time() - t_chunk:.0f} 秒")
        else:
            content = find_content_list(slug, pdf, announce=True) or run_mineru(
                pdf, slug, n_pages, bar
            )
            cmd = [sys.executable, str(HERE / "chunk_content.py"),
                   "--content", str(content), "--out", str(chunk_path),
                   "--max-chars", str(max_chars)]
            t_chunk = time.time()
            bar.at(c0, f"按版面块拼回正文再切块（{content.name}）", force=True)
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                print(res.stdout[-800:])
                print(res.stderr[-800:])
                raise SystemExit("扫描件切块失败")
            for line in res.stdout.strip().splitlines():
                if line.startswith(("切出", "字数", "表结构")):
                    print("  " + line)
            bar.done(c1, f"切块完成，{time.time() - t_chunk:.0f} 秒")
    else:
        bar.at(c0, f"复用内容缓存块 → {chunk_path.name}", force=True)

    if not need_emb:
        bar.done(100.0, "切块完成（概览模式不建向量）")
        return chunk_path, emb_path

    if not emb_path.exists():
        bar.at(e0, "加载向量模型（约 15 秒）", force=True)

        def tick(done: int, total: int) -> None:
            bar.at(e0 + (e1 - e0) * (done / max(total, 1)), f"编码 {done}/{total} 块")

        embed(chunk_path, tag=chunk_path.stem.removeprefix("chunks_"), on_progress=tick)
        bar.done(100.0, "备料完成")
    else:
        bar.done(100.0, f"复用已有向量 → {emb_path.name}（无活可干，直达完成）")
    return chunk_path, emb_path


_RERANKER = None


def reranker():
    """懒加载精排模型：第一次提问时才载入，载入约 1.6 秒，单题 20 候选约 0.12 秒。"""
    global _RERANKER
    if _RERANKER is None:
        from sentence_transformers import CrossEncoder
        import torch
        _RERANKER = CrossEncoder(str(RERANK_MODEL), device="cuda", max_length=512,
                                 automodel_args={"torch_dtype": torch.float16})
    return _RERANKER


def _rank_one(question: str, recs: list[dict], vecs: np.ndarray,
              model: SentenceTransformer, index: dict, take: int):
    """一条问句的完整链路：混合粗排 COARSE_K 条 → 精排 → 取前 take。

    返回 (下标列表, 向量原始分, BM25 原始分, 精排分表)。
    为什么先粗排再精排：不对 top-5 直接重排——那样没有可换的余地（COARSE_K=20 留了腾挪空间）。
    原始分用来展示（余弦 0~1、BM25 0~几十）；排序用两套分各自 min-max 之后加权，
    因为量纲不同，不归一化直接加，BM25 会碾压向量。
    """
    qv = model.encode([question], normalize_embeddings=True, show_progress_bar=False)[0]
    v_raw = vecs @ qv
    b_raw = bm.scores(index, bm.tokenize(question))
    combined = ALPHA * bm.minmax(v_raw) + (1 - ALPHA) * bm.minmax(b_raw)
    coarse = np.argsort(-combined)[:COARSE_K]

    pairs = [(question, recs[int(i)]["text"]) for i in coarse]
    r_scores = np.asarray(reranker().predict(pairs, batch_size=8), dtype=np.float32)
    order = [int(i) for i in coarse[np.argsort(-r_scores)][:take]]
    # 精排分按块下标存成字典，方便和最终候选对上号
    score_map = {int(i): float(s) for i, s in zip(coarse, r_scores)}
    return order, v_raw, b_raw, score_map


def _merge_subq(baseline: list[int], per_sub: list[list[int]], limit: int, keep: int) -> list[int]:
    """基线前 keep 条不动，子问题轮流补（子1第1、子2第1、子1第2…），不足用基线补齐。

    轮流取是为了防止一个子问题的分高，把另一个子问题的席位全挤掉；基线优先是为了让
    原本就答对的题不受影响。
    """
    picked = list(baseline[:keep])
    seen = set(picked)
    depth = 0
    while len(picked) < limit and any(depth < len(items) for items in per_sub):
        for items in per_sub:
            if depth < len(items) and items[depth] not in seen:
                seen.add(items[depth])
                picked.append(items[depth])
                if len(picked) == limit:
                    break
        depth += 1
    for index in baseline:
        if len(picked) == limit:
            break
        if index not in seen:
            seen.add(index)
            picked.append(index)
    return picked[:limit]


def rank_chunks(question: str, recs: list[dict], vecs: np.ndarray,
                model: SentenceTransformer, index: dict):
    """混合检索 + 精排（多目标问句先拆子问题）。返回 (前五下标, 向量分, BM25 分, 精排分表, 子问题)。

    精排为什么要：向量看语义、BM25 看字面，两者都读不出「同一个名字出现在不同列」的
    区别（例如表格里「人均预期寿命 77.3」是现状值、正文里「提高 1 岁」才是目标值）。
    精排把问题和候选拼在一起逐条对比，能读出这层区别。

    拆子问题为什么要：跨页题两页答案分处两张表，整句检索时一页的同页块会把另一页挤出
    前五（docB c05：45 页占 3 席，29 页掉到第 7）。拆开后各盯一个目标，第二页才浮得上来。
    """
    base_order, v_raw, b_raw, r_map = _rank_one(question, recs, vecs, model, index, TOP_K)
    subs = split_question(question) if SPLIT_SUBQ else None
    if not subs:
        return base_order, v_raw, b_raw, r_map, []

    per_sub: list[list[int]] = []
    for sub in subs:
        order, _, _, sub_map = _rank_one(sub, recs, vecs, model, index, PER_SUB_TOP_K)
        per_sub.append(order)
        # 子问题带来的块，精排分用子问题的（基线里没有它，展示不能空着）
        for idx, score in sub_map.items():
            r_map.setdefault(idx, score)

    merged = _merge_subq(base_order, per_sub, TOP_K, SPLIT_KEEP)
    return merged, v_raw, b_raw, r_map, subs


def answer_one(question: str, recs: list[dict], vecs: np.ndarray,
               model: SentenceTransformer, pdf_path: Path, kind: str,
               content, slug: str, index: dict, with_img: bool = False,
               result_dir: Path = RESULTS) -> dict:
    """五个候选，每个都定位回原文。默认不出裁切图——卡片里的字已经够看。"""
    order, v_raw, b_raw, r_map, subs = rank_chunks(question, recs, vecs, model, index)
    if subs:
        print(f"  ↳ 多目标问句，拆成 {len(subs)} 个子问题各检一遍：")
        for sub in subs:
            print(f"      · {sub}")
    pdf = pymupdf.open(pdf_path)

    candidates = []
    for rank, idx in enumerate(order, 1):
        c = recs[idx]
        body = body_of(c)
        cand = {
            "rank": rank,
            "chunk_id": c["chunk_id"],
            "pages": f"{c['page_start']}-{c['page_end']}",
            "sim_vector": float(v_raw[idx]),
            "sim_bm25": float(b_raw[idx]),
            "sim_rerank": r_map.get(int(idx), 0.0),
            "page": None,
            "rects": [],
            "needle": "",
            "body": body,
        }

        if kind == "text":
            picked = best_sentence(body, question)
            for page_no in range(c["page_start"], c["page_end"] + 1):
                rs = locate_lines(pdf[page_no - 1], picked)
                if rs:
                    cand.update(page=page_no, rects=rs, needle=picked)
                    break
        else:
            probe = best_sentence(body, question)[:40]
            best_page, best_box, best_hits = None, None, -1
            for page_no in range(c["page_start"], c["page_end"] + 1):
                box, _, hit_words = find_box(c, content, page_no - 1, probe)
                if hit_words > best_hits:
                    best_page, best_box, best_hits = page_no, box, hit_words
            if best_box:
                cand.update(page=best_page, rects=[pymupdf.Rect(best_box)], needle=probe)

        if cand["page"] is None:  # 一个字都没定位到，退整页
            cand.update(page=c["page_start"], rects=[pdf[c["page_start"] - 1].rect])
        candidates.append(cand)

    pdf.close()

    for cand in candidates:
        print(f"  {cand['rank']}. {cand['chunk_id']} p{cand['pages']} → 第 {cand['page']} 页")
        if with_img:
            img = result_dir / f"chain-{slug}-r{cand['rank']}.png"
            crop_img(pdf_path, cand["page"], cand["rects"], img, kind)
            cand["img"] = str(img).replace("\\", "/")

    return {
        "question": question,
        "sub_questions": subs,
        "candidates": candidates,
        "order": order,
        "top_page": candidates[0]["page"],
        "top_chunk": candidates[0]["chunk_id"],
        "needle": candidates[0]["needle"],
    }


EXTRA_CSS = """ .cands{display:flex;flex-direction:column;gap:14px}
 .c{background:#fff;border-radius:14px;padding:16px 22px;box-shadow:0 2px 10px rgba(20,30,50,.07);
   border-left:6px solid #dde3ea;scroll-margin-top:24px}
 .c.first{border-left-color:#2e7d32}
 .c:target{outline:3px solid #2e7d32;outline-offset:3px}
 .ch{display:flex;align-items:baseline;gap:14px}
 .rk{font-size:22px;font-weight:700;color:#8894a2;min-width:34px}
 .c.first .rk{color:#2e7d32}
 .meta{font-size:14.5px;color:#63707c}
 .meta b{color:#1f2329;font-size:15.5px}
 .sc{margin-left:auto;font-size:13px;color:#8894a2}
 .txt{margin-top:10px;font-size:15px;line-height:1.75;color:#3a434d}
 .more{margin-top:8px;font-size:12.5px;color:#7a8590}
 .more summary{cursor:pointer;color:#2e7d32;font-weight:600}
 .more .full{margin-top:6px;white-space:pre-wrap;line-height:1.6;color:#3a434d}
 .shot{margin-top:10px}
 .shot img{width:1200px;max-width:100%;height:auto;border:1px solid #e3e7ec;border-radius:8px}
 .cap{margin-top:5px;font-size:12.5px;color:#98a2ac}
 .ans{margin-top:22px;background:#fff;border:1px solid #cfe6d6;border-left:6px solid #2e7d32;
   border-radius:14px;padding:20px 26px 18px;box-shadow:0 2px 10px rgba(20,30,50,.07)}
 .ans-h{font-size:13px;font-weight:700;color:#2e7d32;letter-spacing:.12em}
 .ans-t{margin-top:10px;font-size:22px;line-height:1.9;font-weight:600;color:#1f2329}
 .aline{margin-top:3px}
 .aline:first-child{margin-top:0}
 .sup{font-size:12.5px;font-weight:700;color:#2e7d32;background:#e8f3ea;border-radius:9px;
   padding:1px 6px;margin-left:3px;text-decoration:none;vertical-align:super;line-height:1}
 .sup:hover{background:#cfe8d5}
 .basis{margin-top:12px;font-size:13.5px;color:#5b6773;line-height:1.7}
 .basis summary{cursor:pointer;color:#2e7d32;font-weight:600}
 .basis ol{margin:8px 0 0 22px}
 .basis li{margin:7px 0}
 .basis a{color:#2e7d32;text-decoration:none}
 .ans.warn{border-left-color:#c98a2e;border-color:#f0dfc0;background:#fffaf1}
 .ans.warn .ans-h{color:#a86b12}
 .ans.warn .ans-t{font-size:19px;font-weight:600;color:#4a3a22}
 .extra{margin-top:14px;background:#fbfcfd;border:1px dashed #c9d3dd;border-radius:12px;
   padding:14px 20px;scroll-margin-top:24px}
 .extra:target{outline:3px solid #2e7d32;outline-offset:3px}
 .extra .eh{font-size:13px;color:#63707c}
 .extra .eh b{color:#1f2329}
 .extra .et{margin-top:6px;font-size:14px;line-height:1.7;color:#3a434d}
 """


def pack_answer(res: ac.AnswerResult, item: dict, recs: list[dict], win: ChunkWindow) -> dict:
    """把 AnswerResult 压成页面要的形状：答案句、引文、补充块（引到五候选之外的块）。"""
    by_id = {r["chunk_id"]: r for r in recs}
    cands = {c["chunk_id"]: c for c in item["candidates"]}
    parsed = res.parsed or {}
    answers = parsed.get("answer") or []
    if isinstance(answers, str):
        answers = [{"text": answers, "citation": None}]
    answers = [{"text": str(a.get("text", "")), "citation": a.get("citation")}
               for a in answers if isinstance(a, dict)]

    citations = []
    for n, c in enumerate([x for x in (parsed.get("citations") or []) if isinstance(x, dict)], 1):
        cid = str(c.get("chunk_id"))
        rec = by_id.get(cid)
        citations.append({
            "n": n, "chunk_id": cid, "quote": str(c.get("quote") or ""),
            "page": rec["page_start"] if rec else None,
            "rank": cands[cid]["rank"] if cid in cands else None,
        })

    extras, seen = [], set()
    used = {a.get("citation") for a in answers if isinstance(a.get("citation"), int)}
    for c in citations:
        if c["n"] not in used or c["chunk_id"] in cands or c["chunk_id"] in seen:
            continue
        seen.add(c["chunk_id"])
        text = win.context_text(c["chunk_id"])
        head, _, body = text.partition("\n")
        if body and " > " in head:          # 章节路径不重复占篇幅，只留正文
            text = body
        extras.append({"chunk_id": c["chunk_id"], "page": c["page"], "text": text[:700]})

    return {"ok": res.ok, "refused": res.refused, "retried": res.retried,
            "issues": res.issues, "answers": answers, "citations": citations,
            "extras": extras}


def render_answer_card(item: dict) -> str:
    """结果页顶部的答案卡。没答案、拒答、校验没过，各给各的话。"""
    a = item.get("answer")
    if not a:
        return ""
    if a.get("refused"):
        return ('<div class="ans warn"><div class="ans-h">答案</div>'
                '<div class="ans-t">文档中未提及相关内容</div>'
                '<div class="basis">给定原文里找不到这题的依据；下面五个候选仍摊开，供您核对。</div></div>')
    if not a.get("ok"):
        if a.get("error"):
            head, note = "只指位置", "答案服务这次没连上，先把检索到的五个位置指给您。"
        else:
            head = "只指位置"
            why = "；".join(a.get("issues", [])[:2]) or "逐字校验没过"
            note = f"这题没能给出通过校验的答案，不展示答案文本（{escape(why)}）。"
        return (f'<div class="ans warn"><div class="ans-h">{head}</div>'
                f'<div class="ans-t">这题先只指位置，不硬答。</div>'
                f'<div class="basis">{note}下面五个候选是检索到的原文位置。</div></div>')

    cites = {c["n"]: c for c in a.get("citations", [])}
    pieces = []
    for ans in a.get("answers", []):
        text = escape(ans.get("text", ""))
        n = ans.get("citation")
        sup = ""
        if isinstance(n, int) and n in cites:
            c = cites[n]
            target = f'#cand-{c["rank"]}' if c.get("rank") else f'#extra-{c["chunk_id"]}'
            sup = f'<a class="sup" href="{target}">〔{n}〕</a>'
        pieces.append(f'<div class="aline">{text}{sup}</div>')

    basis = []
    used = {ans.get("citation") for ans in a.get("answers", []) if isinstance(ans.get("citation"), int)}
    for c in a.get("citations", []):
        if c["n"] not in used:
            continue
        target = f'#cand-{c["rank"]}' if c.get("rank") else f'#extra-{c["chunk_id"]}'
        where = f'第{c["page"]}页 · {c["chunk_id"]}' if c.get("page") else c["chunk_id"]
        quote = escape(c.get("quote", ""))
        if len(quote) > 80:
            quote = quote[:80] + "…"
        basis.append(f'<li><a href="{target}">〔{c["n"]}〕{where}</a>　“{quote}”</li>')
    basis_html = ""
    if basis:
        basis_html = ('<details class="basis"><summary>答案依据 · '
                      f'{len(basis)} 条逐字引文（点角标可跳到候选）</summary>'
                      f'<ol>{"".join(basis)}</ol></details>')

    return (f'<div class="ans"><div class="ans-h">答案</div>'
            f'<div class="ans-t">{"".join(pieces)}</div>{basis_html}</div>')


def render_extras(item: dict) -> str:
    """答案引到五候选之外的块时，补一小块原文；只给依据，不占候选席位。"""
    a = item.get("answer") or {}
    blocks = []
    for e in a.get("extras", []):
        page = f'第{e["page"]}页' if e.get("page") else ""
        blocks.append(
            f'<div class="extra" id="extra-{e["chunk_id"]}">'
            f'<div class="eh">答案补充依据 · <b>{e["chunk_id"]}</b>　{page}</div>'
            f'<div class="et">{escape(e["text"])}</div></div>')
    return "".join(blocks)


def build_free_html(item: dict, path: Path, *, kind: str, pages: int,
                    n_chunks: int, pdf_name: str) -> None:
    """无标准答案的结果页：五个候选各带一块裁切图。"""
    kind_word = "黄底压在原文那句话上" if kind == "text" else "红框标出原文位置"
    cards = []
    for c in item["candidates"]:
        shown, truncated = evidence_html(c["body"], c.get("needle", ""))
        more = ""
        if truncated:
            more = (f'<details class="more"><summary>展开完整块原文</summary>'
                    f'<div class="full">{escape(c["body"])}</div></details>')
        head = "最可能" if c["rank"] == 1 else f"第 {c['rank']} 候选"
        cards.append(
            f'<div class="c{" first" if c["rank"] == 1 else ""}" id="cand-{c["rank"]}">'
            f'<div class="ch"><div class="rk">{c["rank"]}</div>'
            f'<div class="meta"><b>{escape(head)}</b>　{c["chunk_id"]}　原页 {c["pages"]}'
            f'　→ 标在第 {c["page"]} 页</div>'
            f'<div class="sc">向量 {c["sim_vector"]:.2f}　BM25 {c["sim_bm25"]:.1f}'
            f'　精排 {c["sim_rerank"]:.3f}</div></div>'
            f'<div class="txt">{shown}</div>{more}</div>'
        )

    answer_card = render_answer_card(item)
    if item.get("answer"):
        qa = ("答案卡在题目下方；五个候选原样保留，既是退路，也是核对入口。"
              if item["answer"].get("ok") and not item["answer"].get("refused")
              else "答案卡在题目下方；五个候选原样保留，可自行核对。")
    else:
        qa = ("五个候选都给了原页和命中的那一句（黄底）。"
              "<b>第 1 名只有八成把握，但正确答案一定在这五个里</b>——所以五个都摊开，您自己核。")

    parts = [
        HTML_HEAD.replace("</style>", EXTRA_CSS + "</style>"),
        "<h1>问一句，先给答案，再指到那一页</h1>" if answer_card else "<h1>问一句，五个候选都指给你看</h1>",
        f'<p class="sub">{escape(pdf_name)} · {pages} 页 · {n_chunks} 块 · '
        f'向量（0.5）+ BM25（0.5）混合检索，再精排取前五 · {kind_word}。</p>',
        f'<div class="q"><div class="qt">{escape(item["question"])}</div>'
        f'<div class="qa">{qa}</div></div>',
        answer_card,
        f'<div class="cands">{"".join(cards)}</div>',
        render_extras(item),
        "</div></body></html>",
    ]
    path.write_text("\n".join(parts), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="一份 PDF → 细节问答五候选，或全文概览")
    ap.add_argument("--pdf", type=Path, required=True)
    ap.add_argument("--q", default=None, help="要问的问题；--mode detail 时必填")
    ap.add_argument("--mode", choices=("detail", "summary"), default="detail",
                    help="detail=五个候选（默认）；summary=全文概览")
    ap.add_argument("--focus", default="", help="概览范围，如「第三篇」「第三章」；留空=全文")
    ap.add_argument("--max-chars", type=int, default=256, help="新建块时的字数上限，默认 256")
    ap.add_argument("--img", action="store_true", help="额外裁一张命中行的小图（默认不出图，卡片里的字已经够看）")
    ap.add_argument("--answer", action="store_true",
                    help="额外调模型生成答案卡（默认关；开了才有顶部答案，失败自动退回只指位置）")
    # ↓ 给 P1 网页上传用的进度旁路，别当死代码删掉。
    #   不传它：程序行为与以前一模一样，一行都不多走。
    #   传了它：每次刷新额外把 {"pct": 62.4, "text": "逐块生成 第 88/124 块", "finished": false}
    #   覆盖写进这个文件；网页端每 500ms 读一次，就能画出会动的进度条。
    ap.add_argument("--progress", type=Path, default=None,
                    help="把进度实时写成这个 JSON 供网页轮询（P1 网页用）")
    ap.add_argument("--slug", default=None,
                    help="产物名；不传时按 PDF 文件名推导（网页传 job_id）")
    ap.add_argument("--result-dir", type=Path, default=None,
                    help="结果页输出目录；不传时用 results/")
    ap.add_argument("--page-fallback", action="store_true",
                    help="没有书签且版式认不出标题时，按页切块兜底（默认关；网页固定开）")
    args = ap.parse_args()

    q = (args.q or "").strip()
    focus = (args.focus or "").strip()
    if args.mode == "detail":
        if not q:
            raise SystemExit("--mode detail 时必须给 --q")
        if len(q) > 500:
            raise SystemExit("问题最多 500 字")
    else:
        if len(focus) > 100:
            raise SystemExit("概览范围最多 100 字")

    pdf = args.pdf.resolve()
    if not pdf.exists():
        raise SystemExit(f"找不到 {pdf}")

    t_all = time.time()
    kind, ev = detect_kind(pdf)
    label = "文字版" if kind == "text" else "扫描件"
    n_pages = len(pymupdf.open(pdf))
    slug = args.slug or slug_of(pdf)
    result_dir = (args.result_dir.resolve() if args.result_dir else RESULTS)
    result_dir.mkdir(parents=True, exist_ok=True)
    print(f"[1/4] {pdf.name} → {label}（页均字 {ev['chars']}，页均图 {ev['imgs']}），{n_pages} 页")
    bar = Bar(args.progress)

    print(f"[2/4] 备料", flush=True)
    chunk_path, emb_path = ensure_material(
        pdf, kind, slug, args.max_chars, n_pages, bar,
        page_fallback=args.page_fallback,
        need_emb=(args.mode != "summary"),
    )

    if args.mode == "summary":
        print("[3/4] 生成全文概览（章节抽样）", flush=True)
        import summary_core

        recs = [json.loads(line) for line in chunk_path.open(encoding="utf-8")]
        summary = summary_core.generate(recs, focus=focus, pdf_name=pdf.name)
        html = result_dir / f"chain-{slug}.html"
        summary_core.render_html(
            summary, html, pdf_name=pdf.name, pages=n_pages,
            n_chunks=len(recs), kind=kind,
        )
        print(f"[4/4] 概览页 → {html}")
        print(f"\n完成，{time.time() - t_all:.0f} 秒 → {html}")
        return

    print(f"[3/4] 混合检索（向量 0.5 + BM25 0.5）", flush=True)
    recs = [json.loads(line) for line in chunk_path.open(encoding="utf-8")]
    vecs = np.load(emb_path)
    index = bm.build_index([bm.tokenize(r["text"]) for r in recs])
    content = None
    if kind == "scan":
        found = find_content_list(slug, pdf)
        if found:
            content = json.loads(found.read_text(encoding="utf-8"))
    model = None
    if args.mode != "summary":
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer(MODEL, device="cpu")

    print(f"[4/4] 五个候选逐一回框并裁图", flush=True)
    item = answer_one(q, recs, vecs, model, pdf, kind, content, slug, index,
                      args.img, result_dir)

    if args.answer:
        print(f"[答案] 生成并逐字校验", flush=True)
        try:
            win = ChunkWindow(chunk_path)
            prompt = (HERE / "prompt_answer.txt").read_text(encoding="utf-8")
            res = ac.generate(q, item["order"], recs, win, prompt)
            item["answer"] = pack_answer(res, item, recs, win)
            if res.refused:
                print("  拒答：文档中未提及相关内容")
            elif res.ok:
                print(f"  通过：{len(res.scores)} 条引文，最低 {min(res.scores) if res.scores else '-'}")
            else:
                print(f"  只指位置：{'；'.join(res.issues[:2])}")
        except Exception as exc:  # 答案层失败不能拖垮结果页，五候选照出
            item["answer"] = {"ok": False, "refused": False, "issues": [], "answers": [],
                              "citations": [], "extras": [], "error": str(exc)}
            print(f"  答案层失败，退回只指位置：{exc}")
    html = result_dir / f"chain-{slug}.html"
    build_free_html(item, html, kind=kind, pages=n_pages, n_chunks=len(recs), pdf_name=pdf.name)
    print(f"\n完成，{time.time() - t_all:.0f} 秒 → {html}")


if __name__ == "__main__":
    main()
