import io

import pymupdf
from PIL import Image

SRC = r"D:\Code\doctrace-spike\docs\docA-text.pdf"
OUT = r"D:\Code\doctrace-spike\docs\docB-scan.pdf"
FONT = r"C:\Windows\Fonts\msyh.ttc"
PAGES = 60
DPI = 150

src = pymupdf.open(SRC)
out = pymupdf.open()
zoom = DPI / 72.0
mat = pymupdf.Matrix(zoom, zoom)

for i in range(min(PAGES, len(src))):
    page = src[i]
    pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csRGB, alpha=False)
    img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
    # 轻微倾斜，模拟扫描时的摆放偏差
    img = img.rotate(-0.6, resample=Image.BICUBIC, expand=False, fillcolor=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    newpage = out.new_page(width=page.rect.width, height=page.rect.height)
    newpage.insert_image(newpage.rect, stream=buf.getvalue())

    # 第 1、15、30、45、60 页盖红章
    if (i + 1) in (1, 15, 30, 45, 60):
        cx, cy = page.rect.width - 130, page.rect.height - 110
        newpage.draw_circle((cx, cy), 52, color=(0.85, 0.1, 0.1), width=2.5)
        newpage.insert_text((cx - 40, cy - 8), "某某科技有限公司", fontname="msyh", fontfile=FONT,
                            fontsize=11, color=(0.85, 0.1, 0.1))
        newpage.insert_text((cx - 26, cy + 14), "合同专用章", fontname="msyh", fontfile=FONT,
                            fontsize=11, color=(0.85, 0.1, 0.1))

out.save(OUT, garbage=3, deflate=True)
out.close()
src.close()
print("saved", OUT)
