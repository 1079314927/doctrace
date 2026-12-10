r"""二期答案链路的核心：拼上下文 → 调模型 → 逐条验引文 → 失败回喂一次。

评测脚本（p8）和结果页（chain）共用这一份，避免"评测一套口径、页面另一套口径"。
这一层不碰金标、不判对错，只回答一件事：给定问题和前几块原文，模型给的答案能不能
每一句都点回原文里的逐字引文。

用法：
    import answer_core as ac
    res = ac.generate(question, order, recs, win, prompt)
    res.ok / res.refused / res.parsed / res.issues
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

import verify_cite as vc
from chunk_window import ChunkWindow
from llm_client import chat

THRESHOLD = 90
CELL_FRAG = re.compile(r"\d{2}=\d{2}｜")
NUM_ROW = re.compile(r"(?<!\d)0[1-9](?!\d)[\u4e00-\u9fa5]")
LIST_Q = re.compile(r"哪几类|哪些|有哪些|包括什么")


@dataclass
class AnswerResult:
    """一次答案生成的完整回执：页面和评测都能直接拿去用。"""

    parsed: dict | None = None
    ok: bool = False
    refused: bool = False
    issues: list[str] = field(default_factory=list)
    scores: list[float] = field(default_factory=list)
    missing_numbers: list[str] = field(default_factory=list)
    cross: int = 0
    retried: bool = False
    order: list[int] = field(default_factory=list)
    raw: str = ""


def keep_text(text: str) -> str:
    """只做全半角统一和去空白，保留标点与小数点——判数字要用。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text)))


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


def expand_table_blocks(question: str, order: list[int], recs: list[dict]) -> list[int]:
    """列表题命中表格残片时，把同一小节、相邻页的兄弟块补进上下文（最多 4 块）。

    为什么要补：切块器按字数硬切，一张专栏表会被切成三四块，表题还落在表外。模型只拿到
    半张表时，会退而用正文里一句「培育壮大……等新兴数字产业」来顶替，答的不是问的那张表。
    只在题目问「哪几类/哪些」且命中块出现「01=02｜」这类残片时触发，避免给数字题加噪。
    """
    if not LIST_Q.search(question):
        return list(order)
    anchors = [i for i in order
               if CELL_FRAG.search(recs[i]["text"])
               or len(NUM_ROW.findall(recs[i]["text"])) >= 2]
    if not anchors:
        return list(order)
    picked, seen = list(order), set(order)
    for a in anchors:
        head = recs[a]["text"].splitlines()[0]
        p0, p1 = recs[a]["page_start"], recs[a]["page_end"]
        for j, rec in enumerate(recs):
            if j in seen or rec["text"].splitlines()[0] != head:
                continue
            if p0 - 1 <= rec["page_start"] <= p1 + 1:
                picked.append(j)
                seen.add(j)
                if len(picked) >= len(order) + 4:
                    return picked
    return picked


def build_context(order: list[int], recs: list[dict], win: ChunkWindow) -> str:
    blocks = []
    for i in order:
        cid = recs[i]["chunk_id"]
        blocks.append(f"[{cid}] 第{recs[i]['page_start']}页\n{win.context_text(cid)}")
    return "\n\n".join(blocks)


def gate(parsed: dict, order: list[int], recs: list[dict], win: ChunkWindow):
    """返回 (是否过闸, 是否拒答, 明细)。拒答不需要引文，但也不证明答对。"""
    answers = parsed.get("answer") or []
    if isinstance(answers, str):
        answers = [{"text": answers, "citation": None}]
    texts = [str(item.get("text", "")) for item in answers if isinstance(item, dict)]
    citations = [c for c in (parsed.get("citations") or []) if isinstance(c, dict)]
    issues: list[str] = []

    if (not citations) and any("未提及" in text for text in texts):
        return True, True, {"issues": [], "scores": [], "cross": 0, "missing_numbers": []}

    top_ids = [recs[i]["chunk_id"] for i in order]
    for item in answers:
        if not isinstance(item, dict):
            issues.append("answer 项不是对象")
            continue
        idx = item.get("citation")
        if not isinstance(idx, int) or not 1 <= idx <= len(citations):
            issues.append(f"citation 序号越界或缺失：{idx}")

    scores, cross = [], 0
    for i, cite in enumerate(citations, 1):
        cid, quote = cite.get("chunk_id"), str(cite.get("quote") or "")
        if cid not in top_ids:
            issues.append(f"#{i} chunk_id 不在给定的块里：{cid}")
            continue
        if not quote.strip():
            issues.append(f"#{i} quote 为空")
            continue
        record = win.by_id.get(cid)
        score, _, window_score, single_score = vc.score_pair(quote, record, win, cid)
        scores.append(score)
        if window_score >= THRESHOLD > single_score:
            cross = 1
        if score < THRESHOLD:
            issues.append(f"#{i} 引文与 {cid} 对不上（{score:.0f} 分）")

    quote_text = keep_text("".join(str(c.get("quote") or "") for c in citations))
    numbers = re.findall(r"\d+(?:\.\d+)?", keep_text("".join(texts)))
    missing = [n for n in dict.fromkeys(numbers) if n not in quote_text]
    if missing and citations:
        issues.append(f"答案里有引文找不到的数字：{missing}")

    return (not issues), False, {
        "issues": issues, "scores": scores, "cross": cross, "missing_numbers": missing,
    }


def ask(question: str, context: str, prompt: str, feedback: str = "") -> tuple[str, dict | None]:
    user = f"问题:{question}\n\n原文:\n{context}"
    if feedback:
        user += f"\n\n你上一次的输出没通过校验：{feedback}\n请改正后重新输出完整的 JSON。"
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": user}]
    try:
        raw = chat(messages, response_format={"type": "json_object"})
    except RuntimeError:
        raw = chat(messages)  # 端点不支持 response_format 时退回纯文本
    return raw, parse_json(raw)


def generate(question: str, order: list[int], recs: list[dict], win: ChunkWindow,
             prompt: str, retry: bool = True) -> AnswerResult:
    """检索结果 → 答案。order 是 recs 的下标；返回的 order 是补齐表格后的实际块序。"""
    order = expand_table_blocks(question, order, recs)
    context = build_context(order, recs, win)
    raw, parsed = ask(question, context, prompt)

    if parsed is None:
        return AnswerResult(parsed=None, ok=False, issues=["JSON 解析失败"], order=order, raw=raw)

    ok, refused, detail = gate(parsed, order, recs, win)
    retried = False
    if retry and not ok and not refused and detail["issues"]:
        raw2, parsed2 = ask(question, context, prompt, feedback="；".join(detail["issues"][:3]))
        retried = True
        if parsed2 is not None:
            raw, parsed = raw2, parsed2
            ok, refused, detail = gate(parsed, order, recs, win)
        else:
            raw = raw2

    return AnswerResult(
        parsed=parsed,
        ok=ok,
        refused=refused,
        issues=detail["issues"],
        scores=detail["scores"],
        missing_numbers=detail["missing_numbers"],
        cross=detail["cross"],
        retried=retried,
        order=order,
        raw=raw,
    )
