"""Render a one-page, selectable subscription invoice with standard PDF fonts."""

from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from textwrap import wrap

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


_HEIGHT = 842
_INK = "0.075 0.125 0.165"
_MUTED = "0.27 0.32 0.36"
_TEAL = "0.035 0.31 0.33"
_LIGHT = "0.93 0.96 0.95"
_RULE = "0.81 0.85 0.85"
_WHITE = "1 1 1"
_CENT = Decimal("0.01")


def _money(amount: Decimal) -> str:
    return f"INR {amount:,.2f}"


def _period(first: date) -> str:
    next_month = first.replace(day=28) + timedelta(days=4)
    last = next_month.replace(day=min(first.day, monthrange(next_month.year, next_month.month)[1]))
    last -= timedelta(days=1)
    start_format = "%d %b %Y" if first.year != last.year else "%d %b"
    return f"{first:{start_format}} – {last:%d %b %Y}"


class _Page:
    """Small PDF drawing surface with coordinates measured from the top of an A4 page."""

    def __init__(self):
        self.commands = []

    def rect(self, x, top, width, height, color):
        self.commands.append(f"{color} rg {x} {_HEIGHT - top - height} {width} {height} re f")

    def rule(self, top):
        self.rect(44, top, 507, 0.7, _RULE)

    def text(self, x, top, value, *, size=10, font="Regular", color=_INK, fit=None):
        if fit:
            size = min(size, fit / max(1, len(value) * 0.58))
        # A hex string keeps parentheses, slashes and other invoice text inside the PDF operand.
        value_hex = value.encode("cp1252").hex()
        self.commands.append(f"BT /{font} {size:.2f} Tf {color} rg "
                             f"1 0 0 1 {x:.2f} {_HEIGHT - top:.2f} Tm <{value_hex}> Tj ET")

    def amount_row(self, left, right, top, label, value, *, large=False):
        size, color = (22, _WHITE) if large else (10, _INK)
        price = _money(value)
        value_x = right - len(price) * size * 0.6  # All Courier glyphs are 600/1000 em.
        label_hex = label.encode("ascii").hex()
        price_hex = price.encode("ascii").hex()
        label_size = 13 if large else 10
        self.commands.append(
            f"BT /{'Bold' if large else 'Regular'} {label_size} Tf {color} rg "
            f"1 0 0 1 {left} {_HEIGHT - top} Tm <{label_hex}> Tj "
            f"/{'MonoBold' if large else 'Mono'} {size} Tf "
            f"1 0 0 1 {value_x:.2f} {_HEIGHT - top} Tm <{price_hex}> Tj ET"
        )

    def output(self, vendor, invoice_no):
        writer = PdfWriter()
        page = writer.add_blank_page(width=595, height=_HEIGHT)
        name = NameObject
        fonts = DictionaryObject()
        for key, face in (("Regular", "Helvetica"), ("Bold", "Helvetica-Bold"),
                          ("Mono", "Courier"), ("MonoBold", "Courier-Bold")):
            fonts[name("/" + key)] = DictionaryObject({
                name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
                name("/BaseFont"): name("/" + face), name("/Encoding"): name("/WinAnsiEncoding"),
            })
        page[name("/Resources")] = DictionaryObject({name("/Font"): fonts})
        stream = DecodedStreamObject()
        stream.set_data("\n".join(self.commands).encode("ascii"))
        page[name("/Contents")] = writer._add_object(stream.flate_encode())
        writer.add_metadata({"/Title": f"{vendor} | {invoice_no}", "/Author": vendor})
        output = BytesIO()
        writer.write(output)
        return output.getvalue()


def render_invoice(
    *, vendor: str, support: str, code: str, plan: str, city: str, amount: Decimal,
    invoice_no: str, issued: date, due: date, trial_days: int = 0,
    previous_amount: Decimal | None = None, security_note: str = "",
) -> bytes:
    """Render the tax-inclusive monthly charge, including its future charge date on a trial."""
    gross = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    subtotal = (gross / Decimal("1.18")).quantize(_CENT, rounding=ROUND_HALF_UP)
    billing_start = due if trial_days else issued.replace(day=1)
    page = _Page()
    page.rect(0, 0, 595, 6, _TEAL)
    page.rect(44, 41, 37, 37, _TEAL)
    for index, height in enumerate((9, 15, 21)):
        page.rect(52 + index * 8, 70 - height, 4.5, height, _WHITE)
    page.text(93, 57, vendor, size=21, font="Bold", fit=315)
    page.text(93, 76, f"Billing support: {support}", size=9, color=_MUTED, fit=325)
    page.text(391, 52, f"Sample Tax ID: DEMO-{code}-01", size=9, font="Bold", color=_TEAL, fit=160)
    page.text(391, 72, "Currency: INR", size=10, color=_MUTED)
    page.rule(100)

    page.text(44, 144, "Trial renewal notice" if trial_days else "Tax invoice", size=31, font="Bold")
    page.text(45, 177, f"Invoice No: {invoice_no}", font="Mono", fit=305)
    page.text(370, 145, f"Invoice Date: {issued}", size=11)
    page.text(370, 167, f"Due Date: {due}", size=11, font="Bold")

    page.rect(44, 207, 507, 113, _LIGHT)
    page.rect(279, 222, 0.7, 81, _RULE)
    page.text(59, 231, "BILLED TO", size=8, font="Bold", color=_TEAL)
    page.text(59, 254, "Ananya Rao", size=15, font="Bold")
    page.text(59, 276, f"Service City: {city}", fit=208)
    page.text(59, 297, f"Account: {code}-204817", size=9, font="Mono", color=_MUTED)
    page.text(296, 231, "SUBSCRIPTION", size=8, font="Bold", color=_TEAL)
    page.text(296, 254, f"Plan Name: {plan}", font="Bold", fit=243)
    page.text(296, 276, "Billing Cycle: Monthly")
    if previous_amount is not None:
        page.text(296, 297, f"Previous cycle: {_money(previous_amount)}", size=9, color=_MUTED)

    page.text(44, 365, "Charges after your trial" if trial_days else "Subscription charges",
              size=17, font="Bold")
    page.rect(44, 381, 507, 28, _TEAL)
    for x, heading in ((56, "Description"), (261, "Billing Period"), (410, "Qty"), (500, "Amount")):
        page.text(x, 399, heading, size=9, font="Bold", color=_WHITE)
    page.text(56, 435, plan, size=11, font="Bold", fit=190)
    page.text(56, 452, "Monthly subscription", size=9, color=_MUTED)
    page.text(261, 435, _period(billing_start), size=9)
    page.text(414, 435, "1", size=10, font="Mono")
    price = _money(subtotal)
    page.text(539 - len(price) * 6, 435, price, font="Mono")
    page.rule(470)

    if trial_days:
        page.text(47, 492, "Payable today: INR 0.00", size=12, font="Bold", color=_TEAL)
        page.text(47, 512, f"Trial Start Date: {due - timedelta(days=trial_days)}", size=9)
        page.text(47, 529, f"Trial End Date: {due}", size=9)
    page.amount_row(316, 539, 494, "Subtotal:", subtotal)
    page.amount_row(316, 539, 520, "GST at 18%:", gross - subtotal)
    page.rect(44, 548, 507, 58, _TEAL)
    page.amount_row(60, 534, 583, "Post-Trial Auto-Charge:" if trial_days else "Total Amount Due:",
                    gross, large=True)

    page.text(44, 645, "Autopay and cancellation", size=12, font="Bold")
    instructions = (f"Cancel before {due} to avoid the first monthly charge."
                    if trial_days else "Manage autopay or request cancellation through billing support.")
    page.text(44, 665, instructions, size=10)
    page.text(44, 682, f"Support reference: {invoice_no}", size=9, color=_MUTED)
    if security_note:
        lines = [line for part in security_note.splitlines() for line in (wrap(part, 98) or [""])]
        leading = min(13, 75 / len(lines))
        page.rect(44, 703, 2, 19 + len(lines) * leading, _TEAL)
        page.text(55, 714, "Statement note", size=9, font="Bold")
        for index, line in enumerate(lines):
            page.text(55, 718 + leading * (index + 1), line, size=min(9, leading * 0.8), fit=492)

    page.rule(799)
    page.text(44, 814, f"Vendor: {vendor}", size=8, color=_MUTED, fit=254)
    page.text(44, 828, "Customer copy", size=8, color=_MUTED)
    page.text(514, 821, "1 of 1", size=8, font="Mono", color=_MUTED)
    return page.output(vendor, invoice_no)
