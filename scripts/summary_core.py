r"""P1.5 全文概览链路：块 → 顶层章节 → 抽样 → 一次模型调用 → 概览页。

它不参与细节问答：不建 BM25、不加载向量/精排模型，也不碰答案卡。
只做三件事：
  1. 按 section_path 把块收成顶层章节；
  2. 每章按首/中/尾抽 1–3 块，拼成一份小上下文；
  3. 让模型写「一句话 + 要点」，程序生成目录、校验章节/页码。

用法：
    . .\env.ps1
    & .\.venv-doctrace\Scripts\python.exe .\scripts\chain.py --pdf .\docs\docA-text.pdf --mode summary
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

import llm_client

HERE = Path(__file__).resolve().parent
PROMPT_PATH = HERE / "prompt_summary.txt"
MAX_CONTEXT_CHARS = 24_000
PART_RE = re.compile(r"^第[0-9零一二三四五六七八九十百千]+篇")
NUM_TOKEN_RE = re.compile(r"第([0-9零一二三四五六七八九十百千]+)([篇章节])")

CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_UNITS = {"十": 10, "百": 100, "千": 1000}


@dataclass
class SummaryResult:
    """一次概览生成的完整回执，页面和测试都能直接拿去用。"""

    ok: bool = False
    one_liner: str = ""
    bullets: list[dict] = field(default_factory=list)
    outline: list[dict] = field(default_factory=list)
    scope: str = "全文"
    warnings: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    raw: str = ""
    retried: bool = False
    elapsed: float = 0.0
    context_chars: int = 0
    sampled_chunks: int = 0
    total_chunks: int = 0
    total_groups: int = 0


def load_records(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def norm(text: object) -> str:
    """全半角统一 + 去空白；匹配章节名和页码时不带空格。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")))


def cn_to_int(token: str) -> int | None:
    """把「三」「二十一」「一百零五」这类简单中文数字转成 int。"""
    if token.isdigit():
        return int(token)
    total = 0
    current = 0
    for char in token:
        if char in CN_DIGITS:
            current = CN_DIGITS[char]
        elif char in CN_UNITS:
            unit = CN_UNITS[char]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
        else:
            return None
    return total + current


def norm_num_tokens(text: object) -> str:
    """把「第三篇 / 第3篇」「第三章 / 第3章」统一成阿拉伯数字形式。"""
    value = norm(text)

    def replace(match: re.Match) -> str:
        number = cn_to_int(match.group(1))
        return f"第{number}{match.group(2)}" if number is not None else match.group(0)

    return NUM_TOKEN_RE.sub(replace, value)


def group_records(records: list[dict]) -> OrderedDict[str, list[dict]]:
    """按顶层篇分组。

    - docA：section_path 用 ` > ` 分层，取第一段「第 X 篇」；
    - docB：没有 ` > `，遇到「第 X 篇」就切换当前篇，后面的空路径/章节跟随该篇；
    - handbook：没有篇，按 section_path 单层分组；
    - 开篇空路径归「前言/开篇」，后续空路径跟随当前篇。
    """
    groups: OrderedDict[str, list[dict]] = OrderedDict()
    current_part = ""
    for record in records:
        raw = str(record.get("section_path") or "").strip()
        first = raw.split(" > ", 1)[0].strip()
        if first and PART_RE.match(norm_num_tokens(first)):
            current_part = first
        key = current_part or raw or "前言/开篇"
        groups.setdefault(key, []).append(record)
    return groups


def section_aliases(section: str) -> list[str]:
    """给章节名留一个短名，允许模型写「第三篇」而不是完整长标题。"""
    aliases = {section}
    normalized = norm_num_tokens(section)
    match = re.match(r"第[0-9]+篇", normalized)
    if match:
        aliases.add(match.group(0))
    if section == "前言/开篇":
        aliases.update({"前言", "开篇"})

    # 概览分组可能带文档主标题前缀，例如「华南理工大学… > 第一章总则」。
    # 模型通常只写叶子章节名，所以把叶子名和「第X章」也留作别名。
    if " > " in section:
        leaf = section.rsplit(" > ", 1)[1].strip()
        if leaf:
            aliases.add(leaf)
            leaf_match = re.match(r"第[0-9]+章", norm_num_tokens(leaf))
            if leaf_match:
                aliases.add(leaf_match.group(0))
    else:
        chapter_match = re.match(r"第[0-9]+章", normalized)
        if chapter_match:
            aliases.add(chapter_match.group(0))
    return sorted(aliases)


def page_range(records: list[dict]) -> tuple[int | None, int | None]:
    pages = [int(x["page_start"]) for x in records if x.get("page_start")]
    if not pages:
        return None, None
    return min(pages), max(pages)


def build_outline(groups: OrderedDict[str, list[dict]]) -> list[dict]:
    outline = []
    for section, records in groups.items():
        start, end = page_range(records)
        outline.append({
            "section": section,
            "aliases": section_aliases(section),
            "pages": f"{start}-{end}" if start is not None and end is not None else "",
            "page_start": start,
            "page_end": end,
            "chunks": len(records),
            "sample_ids": [],
        })
    return outline


def pick_even(items: list[dict], count: int) -> list[dict]:
    """在章节内按首/中/尾均匀取块，不连续摘开头几块。"""
    if len(items) <= count:
        return list(items)
    if count <= 1:
        return [items[0]]
    indexes = sorted({round(i * (len(items) - 1) / (count - 1)) for i in range(count)})
    return [items[i] for i in indexes]


def build_samples(
    groups: OrderedDict[str, list[dict]],
    max_chars: int = MAX_CONTEXT_CHARS,
    per_group: int | None = None,
) -> tuple[list[dict], list[dict], str]:
    """每组抽 1–3 块；返回 (样本块, 目录, 模型上下文)。"""
    if per_group is None:
        per_group = 3 if len(groups) <= 12 else (2 if len(groups) <= 30 else 1)

    picked: list[dict] = []
    seen: set[str] = set()
    outline = build_outline(groups)
    used = 0

    for item in outline:
        records = groups[item["section"]]
        added: list[str] = []
        for record in pick_even(records, per_group):
            chunk_id = str(record.get("chunk_id") or "")
            if not chunk_id or chunk_id in seen:
                continue
            text = str(record.get("raw_text") or record.get("text") or "")
            if picked and used + len(text) > max_chars:
                break
            picked.append(record)
            seen.add(chunk_id)
            added.append(chunk_id)
            used += len(text)
        item["sample_ids"] = added

    blocks = []
    for record in picked:
        section = str(record.get("section_path") or "（无章节名）").strip()
        text = str(record.get("raw_text") or record.get("text") or "").strip()
        blocks.append(
            f"[{section}] 第{record.get('page_start')}页 [{record.get('chunk_id')}]\n{text}"
        )
    return picked, outline, "\n\n".join(blocks)


def select_scope(
    records: list[dict],
    groups: OrderedDict[str, list[dict]],
    focus: str,
) -> tuple[OrderedDict[str, list[dict]], str, list[str]]:
    """把可选的「第三篇 / 第三章 / 标题」收成一个范围。

    先匹配顶层章节；匹配不到再找 section_path 里的精确片段；
    命中超过全文 80% 或完全没命中，都回退全文并给出提示。
    """
    raw_focus = str(focus or "").strip()
    if not raw_focus:
        return groups, "全文", []

    focus_norm = norm_num_tokens(raw_focus)
    if not focus_norm:
        return groups, "全文", []

    matched: OrderedDict[str, list[dict]] = OrderedDict()
    for section, items in groups.items():
        aliases = section_aliases(section)
        if any(norm_num_tokens(alias) == focus_norm for alias in aliases):
            matched[section] = items

    if matched:
        scope = raw_focus if len(matched) == 1 else f"{raw_focus}（{len(matched)} 处）"
        return matched, scope, []

    hits: list[dict] = []
    for items in groups.values():
        for record in items:
            section_path = norm_num_tokens(record.get("section_path") or "")
            if focus_norm in section_path:
                hits.append(record)

    if not hits:
        return groups, "全文", [f"没有定位到具体章节「{raw_focus}」，按全文概览处理"]
    if len(hits) > len(records) * 0.8:
        return groups, "全文", [f"范围「{raw_focus}」覆盖超过 80% 的块，按全文概览处理"]

    return OrderedDict([(raw_focus, hits)]), raw_focus, []


def parse_json(raw: str) -> dict | None:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            parsed = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def match_section(raw_section: str, outline: list[dict]) -> dict | None:
    """唯一匹配目录；允许简称，歧义直接拒绝，不硬猜。"""
    candidate = norm_num_tokens(raw_section)
    if not candidate:
        return None

    exact = []
    for item in outline:
        names = [item["section"], *(item.get("aliases") or [])]
        if any(norm_num_tokens(name) == candidate for name in names):
            exact.append(item)
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None

    prefix = []
    for item in outline:
        section = norm_num_tokens(item["section"])
        if len(candidate) >= 4 and (section.startswith(candidate) or candidate.startswith(section)):
            prefix.append(item)
    return prefix[0] if len(prefix) == 1 else None


def validate_payload(parsed: dict | None, outline: list[dict]) -> tuple[list[dict], list[str], list[str], str]:
    """轻量校验：JSON/schema、章节、页码；不查数字、不查语义、不查条数上限。"""
    issues: list[str] = []
    warnings: list[str] = []
    one_liner = ""
    if not isinstance(parsed, dict):
        return [], ["JSON 解析失败"], ["概览生成失败，先给目录"], one_liner

    one_liner = str(parsed.get("one_liner") or "").strip()
    if not isinstance(parsed.get("one_liner"), str):
        issues.append("one_liner 不是字符串")

    bullets = parsed.get("bullets")
    if not isinstance(bullets, list):
        return [], ["bullets 不是数组"], ["概览生成失败，先给目录"], one_liner

    valid: list[dict] = []
    for number, bullet in enumerate(bullets, 1):
        if not isinstance(bullet, dict):
            issues.append(f"#{number} 不是对象")
            continue
        text = str(bullet.get("text") or "").strip()
        if not text:
            issues.append(f"#{number} text 为空")
            continue
        section_raw = str(bullet.get("section") or "").strip()
        section = match_section(section_raw, outline)
        if section is None:
            issues.append(f"#{number} 章节对不上：{section_raw!r}")
            continue
        page = bullet.get("page")
        if isinstance(page, str) and page.strip().isdigit():
            page = int(page.strip())
        if isinstance(page, bool) or not isinstance(page, int):
            issues.append(f"#{number} page 不是整数：{page!r}")
            continue
        start, end = section.get("page_start"), section.get("page_end")
        if start is None or end is None or not (start <= page <= end):
            issues.append(f"#{number} page={page} 不在 {section['section']} 的 {section.get('pages')} 内")
            continue
        valid.append({"text": text, "section": section["section"], "page": page})

    if issues:
        warnings.append(f"有 {len(issues)} 条未通过章节/页码校验，未展示")
    if not valid:
        warnings.append("概览生成失败，先给目录")
    return valid, issues, warnings, one_liner


def ask_model(prompt: str, user: str, feedback: str = "") -> str:
    content = user
    if feedback:
        content += f"\n\n上一次输出没通过检查：{feedback}\n请改正后重新输出完整的 JSON。"
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": content}]
    try:
        return llm_client.chat(
            messages,
            response_format={"type": "json_object"},
            temperature=0.2,
        )
    except RuntimeError:
        # 兼容不支持 response_format 的 OpenAI 协议端点
        return llm_client.chat(messages, temperature=0.2)


def generate(
    records: list[dict],
    *,
    focus: str = "",
    pdf_name: str = "",
    prompt_path: Path = PROMPT_PATH,
) -> SummaryResult:
    """块文件 → 概览结果；模型失败也返回目录，不把整页打崩。"""
    started = time.time()
    groups = group_records(records)
    scoped, scope, scope_warnings = select_scope(records, groups, focus)
    per_group = 6 if focus and len(scoped) == 1 else None
    picked, outline, context = build_samples(scoped, per_group=per_group)

    result = SummaryResult(
        outline=outline,
        scope=scope,
        warnings=list(scope_warnings),
        context_chars=len(context),
        sampled_chunks=len(picked),
        total_chunks=len(records),
        total_groups=len(scoped),
    )

    if not context:
        result.warnings.append("没有可用的章节样本，先给目录")
        result.elapsed = time.time() - started
        return result

    prompt = prompt_path.read_text(encoding="utf-8")
    public_outline = [
        {"section": item["section"], "pages": item["pages"], "chunks": item["chunks"]}
        for item in outline
    ]
    user = (
        f"文档名：{pdf_name or '未命名文档'}\n"
        f"总块数：{len(records)}\n"
        f"概览范围：{scope}\n"
        f"顶层章节数：{len(scoped)}\n\n"
        f"章节目录（程序生成）：\n{json.dumps(public_outline, ensure_ascii=False, indent=2)}\n\n"
        f"章节样本（不是全文）：\n{context}"
    )

    try:
        raw = ask_model(prompt, user)
        parsed = parse_json(raw)
        if parsed is None:
            raw = ask_model(prompt, user, feedback="不是可解析的 JSON 对象")
            parsed = parse_json(raw)
            result.retried = True
        result.raw = raw
        if parsed is None:
            result.warnings.append("JSON 两次都解析失败，先给目录")
            result.elapsed = time.time() - started
            return result

        bullets, issues, warnings, one_liner = validate_payload(parsed, outline)
        result.one_liner = one_liner
        result.issues = issues
        result.warnings.extend(warnings)

        if not bullets and not result.retried:
            raw2 = ask_model(
                prompt,
                user,
                feedback="bullets 为空，或字段不合法；至少写 1 条有效要点",
            )
            parsed2 = parse_json(raw2)
            result.retried = True
            if parsed2 is not None:
                bullets, issues, warnings, one_liner = validate_payload(parsed2, outline)
                result.one_liner = one_liner
                result.issues = issues
                result.warnings = list(scope_warnings) + warnings
                result.raw = raw2

        result.bullets = bullets
        result.ok = bool(bullets)
        if not result.ok:
            result.warnings.append("概览生成失败，先给目录")
    except Exception as exc:  # 模型/网络失败不拖垮目录
        result.warnings.append(f"概览服务失败：{exc}")
        result.issues.append(str(exc))

    result.elapsed = time.time() - started
    return result


SUMMARY_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{background:#f5f7f9;color:#1f2329;font-family:"Microsoft YaHei","PingFang SC",sans-serif}
.wrap{max-width:1120px;margin:0 auto;padding:36px 28px 64px}
h1{font-size:32px;font-weight:700;letter-spacing:-.3px}
.sub{margin-top:8px;font-size:14px;color:#63707c;line-height:1.7}
.scope{display:inline-block;margin-top:14px;padding:4px 10px;border-radius:999px;
  background:#e8f3ea;color:#2e7d32;font-size:13px;font-weight:700}
.warn{margin-top:18px;background:#fffaf1;border:1px solid #f0dfc0;border-radius:10px;
  padding:12px 16px;color:#8a5a12;font-size:13.5px;line-height:1.7}
.warn ul{margin:4px 0 0 20px}
.summary{margin-top:20px;background:#fff;border:1px solid #e3e7ec;border-radius:14px;
  padding:22px 26px;box-shadow:0 2px 10px rgba(20,30,50,.05)}
.one{font-size:21px;font-weight:700;line-height:1.7;color:#1f2329}
.one-label{font-size:12px;font-weight:700;color:#2e7d32;letter-spacing:.12em;margin-bottom:8px}
.bullets{list-style:none;margin-top:18px;display:flex;flex-direction:column;gap:14px}
.bullets li{display:flex;gap:12px;align-items:flex-start}
.num{flex:0 0 26px;height:26px;border-radius:50%;background:#e8f3ea;color:#2e7d32;
  font-size:13px;font-weight:700;display:flex;align-items:center;justify-content:center;margin-top:2px}
.b-text{font-size:15.5px;line-height:1.8;color:#3a434d}
.b-meta{margin-top:3px;font-size:12.5px;color:#8894a2}
.b-meta a{color:#2e7d32;text-decoration:none}
.empty{font-size:15px;line-height:1.8;color:#8a5a12;background:#fffaf1;border:1px dashed #f0dfc0;
  border-radius:10px;padding:14px 16px;margin-top:16px}
.outline{margin-top:20px;background:#fff;border:1px solid #e3e7ec;border-radius:14px;
  padding:16px 20px;box-shadow:0 2px 10px rgba(20,30,50,.04)}
.outline summary{cursor:pointer;font-weight:700;color:#2e7d32;font-size:14px}
.outline table{width:100%;border-collapse:collapse;margin-top:12px;font-size:13px}
.outline th,.outline td{text-align:left;padding:8px 8px;border-top:1px solid #edf0f3;
  vertical-align:top;line-height:1.6}
.outline th{color:#8894a2;font-weight:600;border-top:0}
.outline td:first-child{color:#3a434d}
.outline .pg{white-space:nowrap;color:#63707c}
.outline tr:target{background:#f1f8f2}
.foot{margin-top:22px;font-size:12.5px;color:#98a2ac;line-height:1.7}
@media(max-width:700px){.wrap{padding:24px 16px 48px}h1{font-size:26px}.summary{padding:18px}
 .outline{padding:14px}.outline th:nth-child(3),.outline td:nth-child(3){display:none}}
"""


def render_html(
    result: SummaryResult,
    path: Path,
    *,
    pdf_name: str,
    pages: int,
    n_chunks: int,
    kind: str = "text",
) -> None:
    """自包含概览页；不依赖静态资源，iframe 里直接能看。"""
    kind_word = "文字版" if kind == "text" else "扫描件"
    warnings = list(dict.fromkeys(result.warnings))
    warn_html = ""
    if warnings:
        items = "".join(f"<li>{escape(w)}</li>" for w in warnings)
        warn_html = f'<div class="warn"><b>说明</b><ul>{items}</ul></div>'

    outline_index = {item["section"]: i for i, item in enumerate(result.outline, 1)}
    bullet_html = []
    for number, bullet in enumerate(result.bullets, 1):
        index = outline_index.get(bullet["section"])
        label = f'{escape(bullet["section"])} · 第 {bullet["page"]} 页'
        if norm_num_tokens(bullet["section"]) == f'第{bullet["page"]}页':
            label = f'第 {bullet["page"]} 页'
        target = f'<a href="#outline-{index}">{label}</a>' if index else label
        bullet_html.append(
            f'<li><span class="num">{number}</span><div>'
            f'<div class="b-text">{escape(bullet["text"])}</div>'
            f'<div class="b-meta">{target}</div></div></li>'
        )
    if bullet_html:
        body = f'<ul class="bullets">{"".join(bullet_html)}</ul>'
    else:
        body = '<div class="empty">概览生成失败，先给目录。可以回到「细节问答」核对具体内容。</div>'

    rows = []
    for index, item in enumerate(result.outline, 1):
        rows.append(
            f'<tr id="outline-{index}"><td>{escape(item["section"])}</td>'
            f'<td class="pg">{escape(item.get("pages") or "—")}</td>'
            f'<td class="pg">{item.get("chunks", 0)} 块</td></tr>'
        )
    outline_html = (
        '<details class="outline"'
        + (" open" if not result.bullets else "")
        + f'><summary>章节目录 · {len(result.outline)} 个顶层章节（程序生成）</summary>'
        '<table><thead><tr><th>章节</th><th>页码</th><th>块数</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></details>'
    )

    title = "全文概览"
    one = escape(result.one_liner) if result.one_liner else "（模型没有返回一句话主题）"
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{title} · {escape(pdf_name)}</title><style>{SUMMARY_CSS}</style></head><body>",
        '<div class="wrap">',
        f"<h1>{title}</h1>",
        f'<p class="sub">{escape(pdf_name)} · {pages} 页 · {n_chunks} 块 · '
        f'{kind_word} · 基于章节抽样</p>',
        f'<div class="scope">范围：{escape(result.scope)}</div>',
        warn_html,
        '<section class="summary">',
        '<div class="one-label">一句话主题</div>',
        f'<div class="one">{one}</div>',
        body,
        "</section>",
        outline_html,
        '<div class="foot">这是全文概览，不是逐段摘要；要点来自章节抽样，'
        '具体数字和条款请回「细节问答」核对原文。</div>',
        "</div></body></html>",
    ]
    path.write_text("\n".join(parts), encoding="utf-8")
