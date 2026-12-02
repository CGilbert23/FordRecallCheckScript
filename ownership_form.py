"""Fill Ford's Vehicle Ownership Verification Form for a dealership-owned key.

Ford wants this form on file before it releases a key code. Every key we cut
is on a dealership-owned used car, so only the header and items 10-13 are
filled; 1-9 (customer/business owned) are left blank.

The template (`OwnershipForm/Vehicle_Ownership_Verification_Form.pdf`) has no
form fields, so the values are drawn onto an overlay with reportlab and merged
onto the page with pypdf. Coordinates were measured off the template (PDF
points, origin top-left as measured, converted to reportlab's bottom-left in
`_y`). The signature uses Great Vibes (OFL, licence alongside the font).

Pure module, runnable from the shell:
    python ownership_form.py 2019 Ford Escape 1FMCU9GD5KUA12345 > out.pdf
"""
import io
import os
from datetime import date

from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'OwnershipForm')
TEMPLATE_PATH = os.path.join(_DIR, 'Vehicle_Ownership_Verification_Form.pdf')
SIGNATURE_FONT_PATH = os.path.join(_DIR, 'GreatVibes-Regular.ttf')

DEALERSHIP_NAME = 'Lincoln of Doylestown'
PA_CODE = '11524'
VERIFIED_BY = 'Christopher Gilbert'

PAGE_H = 792
FONT = 'Helvetica'
FONT_SIZE = 11
LIFT = 2                  # sit the text just above the underscores
SIG_FONT = 'GreatVibes'

# Baselines (top-down) of the lines we write on.
HEADER_Y = 133.7          # Dealership Name / PA Code / Date
VERIFIED_Y = 161.3        # Ownership Verified by
ITEM10_Y = 632.4          # Year / Make / Model / Color
ITEM13_Y = 729.9          # Signature / Date

# Left edges of the underscore blanks.
DEALER_X = 124
PA_X = 360
VERIFIED_X = 318
HEADER_DATE_X = (455, 492, 529)     # MM - DD - YYYY blanks
ITEM10_YEAR_X = 118
ITEM10_MAKE_X = 216
ITEM10_MODEL_X = 349
ITEM13_SIG_X = 60
ITEM13_DATE_X = (482, 513, 543)

# Item 11: 17 VIN boxes, x edges of each column, box top/bottom.
VIN_BOX_X = (39.6, 67.9, 96.2, 124.7, 153.0, 181.4, 209.8, 238.1, 266.5,
             294.8, 323.3, 351.6, 379.9, 408.4, 436.7, 465.1, 493.4, 521.8)
VIN_BOX_TOP, VIN_BOX_BOTTOM = 664.8, 691.7

# Item 12 "Title" checkbox glyph box.
TITLE_BOX = (241.1, 697.0, 253.1, 709.0)


def _y(top_down):
    return PAGE_H - top_down


def _fit(c, text, x, y, max_w, font=FONT, size=FONT_SIZE):
    """Draw text, shrinking it so it stays inside its blank."""
    while size > 6 and c.stringWidth(text, font, size) > max_w:
        size -= 0.5
    c.setFont(font, size)
    c.drawString(x, _y(y) + LIFT, text)


def _date_parts(c, d, xs, y):
    c.setFont(FONT, FONT_SIZE)
    for x, part in zip(xs, (f'{d.month:02d}', f'{d.day:02d}', str(d.year))):
        c.drawString(x + 2, _y(y) + LIFT, part)


def _overlay(year, make, model, vin, on):
    if SIG_FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(SIG_FONT, SIGNATURE_FONT_PATH))

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, PAGE_H))
    c.setFillColorRGB(0.05, 0.1, 0.45)   # pen blue, so it reads as filled in

    # Header
    _fit(c, DEALERSHIP_NAME, DEALER_X, HEADER_Y, 168)
    _fit(c, PA_CODE, PA_X, HEADER_Y, 60)
    _date_parts(c, on, HEADER_DATE_X, HEADER_Y)
    _fit(c, VERIFIED_BY, VERIFIED_X, VERIFIED_Y, 240)

    # 10. Year / Make / Model (Color left blank)
    _fit(c, str(year or ''), ITEM10_YEAR_X, ITEM10_Y, 54)
    _fit(c, make or '', ITEM10_MAKE_X, ITEM10_Y, 90)
    _fit(c, model or '', ITEM10_MODEL_X, ITEM10_Y, 84)

    # 11. VIN, one character per box
    vin = (vin or '').strip().upper()
    c.setFont(FONT, 14)
    mid = _y((VIN_BOX_TOP + VIN_BOX_BOTTOM) / 2) - 5
    for i, ch in enumerate(vin[:17]):
        cx = (VIN_BOX_X[i] + VIN_BOX_X[i + 1]) / 2
        c.drawCentredString(cx, mid, ch)

    # 12. Title
    x0, t, x1, b = TITLE_BOX
    c.setStrokeColorRGB(0.05, 0.1, 0.45)
    c.setLineWidth(1.6)
    c.setLineCap(1)
    c.lines([(x0 + 2.5, _y(t) - 6.5, x0 + 5, _y(b) + 2.5),
             (x0 + 5, _y(b) + 2.5, x1 - 1, _y(t) - 1)])

    # 13. Signature + date
    c.setFont(SIG_FONT, 22)
    c.drawString(ITEM13_SIG_X, _y(ITEM13_Y) + 3, VERIFIED_BY)
    _date_parts(c, on, ITEM13_DATE_X, ITEM13_Y)

    c.save()
    buf.seek(0)
    return buf


def build_form(year, make, model, vin, on=None):
    """Return the filled form as PDF bytes. `on` is the form date (default today)."""
    on = on or date.today()
    # Merge on the writer's copy of the page: pypdf 7 refuses to merge onto a
    # page that isn't attached to a writer.
    out = PdfWriter(clone_from=TEMPLATE_PATH)
    out.pages[0].merge_page(PdfReader(_overlay(year, make, model, vin, on)).pages[0])
    buf = io.BytesIO()
    out.write(buf)
    return buf.getvalue()


if __name__ == '__main__':
    import sys
    y, mk, md, v = sys.argv[1:5]
    sys.stdout.buffer.write(build_form(y, mk, md, v))
