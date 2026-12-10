"""把 PDF 的页面尺寸缩到目标长边（点），内容等比缩放。

为什么不是“降图片 DPI”：MinerU 压根不读 PDF 里的内嵌图，
它用 pypdfium2 按 `page.get_size() * (200/72)` 重新渲染整页
（见 mineru/utils/pdf_reader.py 的 page_to_image，默认 dpi=200、
长边上限 3500）。所以内嵌图压得再小，它渲染出来的像素数一点不少；
只有把**页面点数**改小，它渲染的像素才会真的变少。
"""
import sys
import time
from pathlib import Path

import pymupdf


def shrink_pages(src: Path, dst: Path, target_long_side: float = 842.0) -> tuple[float, float, float]:
    doc = pymupdf.open(src)
    out = pymupdf.open()
    t0 = time.time()
    for page in doc:
        w, h = page.rect.width, page.rect.height
        long_side = max(w, h)
        scale = min(1.0, target_long_side / long_side)
        newpage = out.new_page(width=w * scale, height=h * scale)
        newpage.show_pdf_page(newpage.rect, doc, page.number)
    out.save(str(dst), garbage=4, deflate=True)
    out.close()
    doc.close()
    return time.time() - t0, max(w * scale, h * scale), scale


if __name__ == "__main__":
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2])
    target = float(sys.argv[3]) if len(sys.argv) > 3 else 842.0
    sec, side, scale = shrink_pages(src, dst, target)
    print(f"页面缩放完成：{src.name} → {dst.name}")
    print(f"目标长边 {target} 点 | 实际 {side:.0f} 点 | 缩放系数 {scale:.2f} | 耗时 {sec:.1f} 秒")
