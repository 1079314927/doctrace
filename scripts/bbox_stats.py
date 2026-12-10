import json
import sys
from collections import Counter


def has_bbox(obj):
    b = obj.get("bbox")
    return isinstance(b, (list, tuple)) and len(b) == 4 and all(isinstance(x, (int, float)) for x in b)


def main(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    pages = data.get("pdf_info", [])
    block_types = Counter()
    blocks_total = 0
    blocks_with_bbox = 0
    missing_by_type = Counter()
    lines_total = 0
    lines_with_bbox = 0
    spans_total = 0
    spans_with_bbox = 0

    for page in pages:
        for block in page.get("para_blocks", []):
            blocks_total += 1
            btype = block.get("type", "unknown")
            block_types[btype] += 1
            if has_bbox(block):
                blocks_with_bbox += 1
            else:
                missing_by_type[btype] += 1

            for line in block.get("lines", []):
                lines_total += 1
                if has_bbox(line):
                    lines_with_bbox += 1
                for span in line.get("spans", []):
                    spans_total += 1
                    if has_bbox(span):
                        spans_with_bbox += 1

    def pct(a, b):
        return f"{a / b * 100:.1f}%" if b else "0.0%"

    print(f"文件：{path}")
    print(f"页数：{len(pages)}")
    print(f"总块数：{blocks_total}")
    print(f"带 bbox：{blocks_with_bbox}（{pct(blocks_with_bbox, blocks_total)}）")
    print(f"缺 bbox：{blocks_total - blocks_with_bbox}")
    print(f"缺 bbox 的块类型：{dict(missing_by_type) if missing_by_type else '无'}")
    print(f"块类型分布：{dict(block_types)}")
    print(f"行：{lines_total}，带 bbox {lines_with_bbox}（{pct(lines_with_bbox, lines_total)}）")
    print(f"span：{spans_total}，带 bbox {spans_with_bbox}（{pct(spans_with_bbox, spans_total)}）")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else r"out\parse\r1-docB\docB-scan\auto\docB-scan_middle.json"
    main(path)
