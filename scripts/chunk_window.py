"""块窗口：给「表格行被重叠区切断」这件事兜底。

切块时相邻两块留了约 50 字的重叠（为了不让一句话正好断在边界上）。但表格是
一行一行铺开的，重叠窗口经常从一行的**中间**开始，于是下一块开头就是
`2.9｜2025年=3.2｜…`，指标名留在上一块——模型拿到这两个数，不知道是谁的。

这个模块只做文本层的事，不动索引、不动向量、不重算任何东西：
  1. 用「上一块的后缀 == 本块的前缀」量出重叠长度；
  2. 回到上一块，取重叠起点所在那一行的行首（如 `10.每千人口…（人）｜2020年=`），
     作为补丁；本块开头缺的就是它；
  3. 给校验脚本拼「补丁 + 本块正文」的窗口，用来比对跨重叠区的引用。

用法：
    from chunk_window import ChunkWindow
    win = ChunkWindow(Path("out/data/chunks/chunks_v2new_256.jsonl"))
    win.row_prefix("c0031")     # -> "10.每千人口拥有执业（助理）医师数（人）｜2020年="
"""

from __future__ import annotations

import json
from pathlib import Path

MAX_OVERLAP = 200
MIN_OVERLAP = 8
MAX_PREFIX = 120


class ChunkWindow:
    """按文件顺序排列的块，附带「重叠区」与「行首补丁」的计算。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.records: list[dict] = []
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    self.records.append(json.loads(line))
        self.by_id = {rec["chunk_id"]: rec for rec in self.records}
        self.pos = {rec["chunk_id"]: i for i, rec in enumerate(self.records)}

    def prev_id(self, cid: str) -> str | None:
        """同一文档里的上一块；跨文档不接。"""
        i = self.pos.get(cid)
        if i is None or i == 0:
            return None
        cur, prev = self.records[i], self.records[i - 1]
        return prev["chunk_id"] if prev.get("doc") == cur.get("doc") else None

    @staticmethod
    def body(text: str) -> str:
        """去掉首行的章节路径，只留正文。"""
        parts = text.split("\n", 1)
        return parts[1] if len(parts) > 1 else text

    def overlap_len(self, cid: str) -> int:
        """上一块后缀与本块前缀的最长重合长度。0 表示没有重叠或接不上。"""
        pid = self.prev_id(cid)
        if pid is None:
            return 0
        prev_body = self.body(self.by_id[pid]["text"])
        body = self.body(self.by_id[cid]["text"])
        limit = min(MAX_OVERLAP, len(prev_body), len(body))
        for k in range(limit, MIN_OVERLAP - 1, -1):
            if prev_body[-k:] == body[:k]:
                return k
        return 0

    def row_prefix(self, cid: str) -> str:
        """本块开头缺的那截「行名 + 前几格」。不是表格行、或没有重叠，返回空串。"""
        k = self.overlap_len(cid)
        if not k:
            return ""
        body = self.body(self.by_id[cid]["text"])
        head = body[:k]
        # 只处理表格行：重叠段里得有列分隔符，且开头是数字/单位而不是标题文字
        if "｜" not in head:
            return ""
        first_cell = head.split("｜", 1)[0]
        if any("\u4e00" <= ch <= "\u9fff" for ch in first_cell[:4]):
            return ""
        pid = self.prev_id(cid)
        cut = self.body(self.by_id[pid]["text"])[: -k]
        line = cut.rsplit("\n", 1)[-1]
        # 表格行之间没有换行（切块时被压平了），只能用「指标=」当行界；
        # 从最后一个「指标=」切，留下的正好是这一行的行名 + 前几格
        if "指标=" in line:
            line = line.rsplit("指标=", 1)[1]
        line = line.strip()
        if "｜" not in line:                     # 上一块这一行的行首不是表格行
            return ""
        return line[-MAX_PREFIX:]

    def window_text(self, cid: str) -> str:
        """校验用窗口：行首补丁 + 本块正文。引用可能横跨重叠区。"""
        chunk = self.by_id.get(cid)
        if chunk is None:
            return ""
        return self.row_prefix(cid) + self.body(chunk["text"])

    def context_text(self, cid: str) -> str:
        """给模型的块文字：缺行首的，把行首补在章节路径下面。"""
        chunk = self.by_id.get(cid)
        if chunk is None:
            return ""
        frag = self.row_prefix(cid)
        if not frag:
            return chunk["text"]
        head, _, body = chunk["text"].partition("\n")
        if not body:
            return frag + chunk["text"]
        return f"{head}\n{frag}{body}"
