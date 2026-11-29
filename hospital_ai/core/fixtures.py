from io import BytesIO
from pathlib import Path

import pymupdf
from PIL import Image, ImageDraw, ImageFont


FONT = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "NotoSansCJKjp-Regular.otf"
SAMPLE_LINES = ("架空の院内窓口案内", "窓口は午前9時に開きます。", "窓口は午後5時に閉まります。", "土曜・日曜はお休みです。")
MIXED_TEXT = "受付番号は見本42です。"


def sample_image(lines=SAMPLE_LINES, size=(1100, 800), margin=(80, 110)):
    image = Image.new("RGB", size, "white")
    drawing = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, 42)
    for number, line in enumerate(lines):
        drawing.text((margin[0], margin[1] + number * 88), line, font=font, fill="#15232b")
    return image


def _png(image):
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def sample_pdf():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=560, height=420)
        page.insert_font(fontname="NotoJP", fontfile=str(FONT))
        for index, line in enumerate(SAMPLE_LINES):
            page.insert_text((40, 70 + index * 43), line, fontsize=22, fontname="NotoJP")
        scan = pdf.new_page(width=560, height=420)
        scan.insert_image(scan.rect, stream=_png(sample_image()))
        mixed = pdf.new_page(width=560, height=420)
        mixed.insert_font(fontname="NotoJP", fontfile=str(FONT))
        mixed.insert_text((40, 70), "架空の順番待ち案内", fontsize=22, fontname="NotoJP")
        mixed.insert_image(pymupdf.Rect(40, 120, 370, 215), stream=_png(sample_image((MIXED_TEXT,), (660, 190), (16, 60))))
        pdf.subset_fonts()
        return pdf.tobytes(garbage=4, deflate=True)


def write_reading_samples(directory):
    directory.mkdir(parents=True, exist_ok=True)
    pdf = directory / "reading-sample.pdf"
    pdf.write_bytes(sample_pdf())
    sample_image().save(directory / "reading-document.png")
    small = Image.new("RGB", (1000, 620), "#416371")
    draw = ImageDraw.Draw(small)
    draw.rounded_rectangle((240, 405, 600, 480), radius=12, fill="white")
    draw.text((270, 418), "受付 42", fill="#15232b", font=ImageFont.truetype(FONT, 34))
    small.save(directory / "reading-sign.png")
    Image.new("RGB", (800, 600), "#557b64").save(directory / "reading-no-text.png")
    return (pdf, directory / "reading-document.png", directory / "reading-sign.png", directory / "reading-no-text.png")
