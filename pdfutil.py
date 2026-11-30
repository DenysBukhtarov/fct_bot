# -*- coding: utf-8 -*-
"""PDF і QR: спільні помічники (шрифт DejaVu з кирилицею лежить у папці fonts/)."""

import io
import logging
import os

logging.getLogger("fontTools").setLevel(logging.WARNING)

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


def new_pdf(orientation: str = "P"):
    from fpdf import FPDF

    pdf = FPDF(orientation=orientation, unit="mm", format="A4")
    pdf.add_font("DV", "", os.path.join(FONT_DIR, "DejaVuSans.ttf"))
    pdf.add_font("DV", "B", os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf"))
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.set_title("Fight Club Tornado")
    return pdf


def pdf_bytes(pdf) -> bytes:
    return bytes(pdf.output())


def qr_png(data: str, scale: int = 12) -> bytes:
    import segno

    buf = io.BytesIO()
    segno.make(data, error="m").save(buf, kind="png", scale=scale, border=2)
    return buf.getvalue()
