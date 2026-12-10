r"""把「A 与 B 分别是多少」这类多目标问句拆成子问题。

为什么需要：跨页题的答案天然分在两张表/两页上（c05 的 45 页与 29 页）。整句检索时，
问题向量是「两个目标」的混合，精排又只认「和整句最像」的那几块，结果是其中一页被
另一页的同页块挤出前五。拆开之后，每个子问题各自只盯一个目标，第二个目标的块才有机
会自己浮上来。

只做规则、不叫模型：一期不把大模型引进检索链路（慢、不可复现、要花钱）。规则能不能
覆盖，用 30 道题实跑检验，覆盖不了的题原样退回整句——退回后的行为与不拆完全一致。

拆句规则（与实验时验证过的一致）：
  1. 找切分点：分别 / 各是 / 各为，取第一个。
  2. 切分点之前是实体列表，按 、与和 切（**不认「及」**——「5G用户普及率」的「及」
     会把词切成「5G用户普 / 率目标」）。
  3. 切分点之后是共用谓语（是多少？/ 包括哪些？），每个子问题都接这一句。
  4. 自检（任一不过整题退回）：
     - 实体 2–3 个；
     - 每个实体 3–30 字；
     - 实体里不含疑问词（什么 / 哪些 / 多少 / 哪 / 怎么 / 如何 / 何时 / 是否）。
       这条只查实体、不查谓语——谓语本身就带「多少/哪些」，查它等于全废。

第 4 条最后一项是防「切错」的：c06「A、B 与什么挂钩，分别是什么」从「分别」切，会把
谓语的一截「什么挂钩」当成第三个实体，于是多出一条「什么挂钩是什么？」的垃圾检索，
还会把真正的谓语（与什么挂钩）换成「是什么」。这种情况退回整句反而正确。

用法：
    & .\.venv-doctrace\Scripts\python.exe .\scripts\split_question.py --gold .\gold\qa.csv
"""

from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SEPARATORS = ("分别", "各是", "各为")
ENTITY_SPLIT = re.compile(r"[、与和]")
BAD_IN_ENTITY = re.compile(r"什么|哪些|多少|哪|怎么|如何|何时|是否")
MIN_ENTITY, MAX_ENTITY = 3, 30
MAX_ENTITIES = 3


def split_question(question: str) -> list[str] | None:
    """拆得开返回子问题列表，拆不开或切得可疑返回 None（调用方退回整句）。"""
    text = question.strip()
    cut = -1
    sep = ""
    for candidate in SEPARATORS:
        pos = text.find(candidate)
        if pos != -1 and (cut == -1 or pos < cut):
            cut, sep = pos, candidate
    if cut == -1:
        return None

    head = text[:cut].strip().strip("，,。；;：:")
    tail = text[cut + len(sep):].strip()
    if not head or not tail:
        return None

    # 「各为多少」切完剩下「多少」，补回系动词，子问题才成句
    if tail.startswith("为"):
        tail = "是" + tail[1:]
    if tail[-1] not in "？?。":
        tail += "？"

    entities = [part.strip().strip("，,。；;：:") for part in ENTITY_SPLIT.split(head)]
    entities = [part[:-1] if part.endswith("的") else part for part in entities if part]
    if not 2 <= len(entities) <= MAX_ENTITIES:
        return None
    for entity in entities:
        if not MIN_ENTITY <= len(entity) <= MAX_ENTITY:
            return None
        if BAD_IN_ENTITY.search(entity):
            return None

    return [entity + tail for entity in entities]


def main() -> None:
    ap = argparse.ArgumentParser(description="检查拆句规则在题集上的覆盖情况")
    ap.add_argument("--gold", type=Path, default=ROOT / "gold" / "qa.csv")
    args = ap.parse_args()

    rows = [row for row in csv.DictReader(args.gold.open(encoding="utf-8-sig"))
            if row["type"] != "refuse"]
    split_rows, keep_rows = [], []
    for row in rows:
        sub = split_question(row["question"])
        (split_rows if sub else keep_rows).append((row["qid"], row["question"], sub))

    print(f"共 {len(rows)} 题：拆开 {len(split_rows)} 道，整句退回 {len(keep_rows)} 道\n")
    for qid, question, sub in split_rows:
        print(f"{qid}  {question}")
        for item in sub:
            print(f"      → {item}")
    print("\n整句退回：")
    for qid, question, _ in keep_rows:
        print(f"{qid}  {question}")


if __name__ == "__main__":
    main()
