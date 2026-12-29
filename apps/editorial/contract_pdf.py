"""The uploaded contract PDF, made out to one author: form fields named like
the placeholders are filled in, and a details & signatures page carrying the
author's legal name (never the pen name) is added at the end."""

import base64
import io

from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

MAX_SIZE = 10 * 1024 * 1024
# PDF form field names (lower case) -> placeholder.
ALIASES = {'full_name': 'author_name', 'legal_name': 'author_name', 'real_name': 'author_name', 'name': 'author_name',
           'author': 'author_name', 'title': 'book_title', 'book': 'book_title'}
INK, MUTED, BRAND = (0.12, 0.12, 0.16), (0.45, 0.45, 0.5), (0.36, 0.2, 0.55)


def validate(upload):
    """An uploaded file must be a readable PDF of at most 10 MB."""
    if not upload.name.lower().endswith('.pdf'):
        raise ValidationError('Upload the contract as a PDF file.')
    if upload.size > MAX_SIZE:
        raise ValidationError('The PDF is larger than 10 MB.')
    head = upload.read(5)
    upload.seek(0)
    if head != b'%PDF-':
        raise ValidationError('That file is not a PDF.')
    try:
        if not PdfReader(upload).pages:
            raise ValidationError('The PDF has no pages.')
    except PdfReadError:
        raise ValidationError('The PDF could not be read. Is it password-protected?')
    finally:
        upload.seek(0)


def build(template, story, app=None):
    """The contract PDF for this book/application, as bytes."""
    values = template._values(story, app.get_contract_type_display() if app else 'Non-exclusive', app)
    with template.pdf.open('rb') as f:
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(f.read())))
    fields = {}
    for name in (writer.get_fields() or {}):
        key = ALIASES.get(name.strip().lower(), name.strip().lower())
        if key in values:
            fields[name] = values[key]
    if fields:
        for page in writer.pages:
            writer.update_page_form_field_values(page, fields, auto_regenerate=False)
        writer.set_need_appearances_writer(True)
    box = writer.pages[-1].mediabox
    writer.append(PdfReader(io.BytesIO(_details_page(values, app, float(box.width), float(box.height)))))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _details_page(values, app, width, height):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width, height))
    margin, y = 56, height - 56
    logo = finders.find('img/bonovela-logo.jpg')
    if logo:
        img = ImageReader(logo)
        w, h = img.getSize()
        lw = min(180, width - 2 * margin)
        c.drawImage(img, (width - lw) / 2, y - lw * h / w, lw, lw * h / w, mask='auto')
        y -= lw * h / w + 28

    def line(text, size=11, font='Helvetica', color=INK, gap=18):
        nonlocal y
        c.setFont(font, size)
        c.setFillColorRGB(*color)
        c.drawString(margin, y, text)
        y -= gap

    line('CONTRACT DETAILS', 14, 'Helvetica-Bold', BRAND, 26)
    for label, key in (('Book', 'book_title'), ('Author (legal name)', 'author_name'), ('Pen name', 'pen_name'),
                       ('Contract type', 'contract_type'), ('Date', 'date')):
        c.setFont('Helvetica', 9)
        c.setFillColorRGB(*MUTED)
        c.drawString(margin, y, label.upper())
        line(values[key].capitalize() if key == 'contract_type' else values[key], 12, 'Helvetica-Bold', gap=24)
        y -= 4
    y -= 16
    line('SIGNATURES', 14, 'Helvetica-Bold', BRAND, 30)

    def signature(title, name, signed_name, drawing, date):
        nonlocal y
        line(title, 10, 'Helvetica', MUTED, 8)
        top = y
        if drawing:
            try:
                data = base64.b64decode(drawing.split(',', 1)[1])
                img = ImageReader(io.BytesIO(data))
                w, h = img.getSize()
                c.drawImage(img, margin, top - 46, 46 * w / h if h else 160, 46, mask='auto', preserveAspectRatio=True)
            except Exception:  # an unreadable drawing falls back to the typed name
                drawing = ''
        if signed_name and not drawing:
            c.setFont('Times-Italic', 22)
            c.setFillColorRGB(0.12, 0.16, 0.47)
            c.drawString(margin, top - 34, signed_name)
        y = top - 52
        c.setStrokeColorRGB(*MUTED)
        c.line(margin, y, margin + 240, y)
        y -= 16
        line(f'Name: {name}', 11, gap=16)
        line(f'Date: {date}', 11, gap=34)

    signature('Signed by the Author', values['author_name'], app and app.author_signed_at and app.author_signature_name,
              app and app.author_signed_at and app.author_signature_image, values['author_signed_date'])
    signature('Signed for Bonovela', values['bonovela_signer'],
              app and app.platform_signed_at and app.platform_signature_name, '', values['bonovela_signed_date'])
    c.showPage()
    c.save()
    return buf.getvalue()
