# ABOUTME: Builds small valid PDFs with real text pages for remote-server tests
# ABOUTME: Lets tests control page count, page text and the Info Title/Author fields
# SPDX-License-Identifier: MIT


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _text_stream(text: str, word_gap: int | None) -> bytes:
    if word_gap is None:
        return f"BT /F1 12 Tf 72 720 Td ({_escape(text)}) Tj ET".encode()
    # Words with no space characters between them, moved apart by a kerning
    # gap in thousandths of the font size, as LaTeX sets justified text.
    words = f" -{word_gap} ".join(f"({_escape(word)})" for word in text.split())
    return f"BT /F1 10 Tf 72 720 Td [{words}] TJ ET".encode()


def build_pdf(
    pages: list[str],
    *,
    title: str | None = None,
    author: str | None = None,
    word_gap: int | None = None,
) -> bytes:
    """Return a PDF with one line of Helvetica text per page.

    An empty page string gives a page with no text layer. With word_gap,
    words are separated by that kerning gap instead of space characters.
    """
    objects: list[bytes] = []
    page_count = len(pages)
    font_id = 3
    first_page_id = 4
    kids = " ".join(f"{first_page_id + 2 * i} 0 R" for i in range(page_count))

    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for index, text in enumerate(pages):
        content_id = first_page_id + 2 * index + 1
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode()
        )
        stream = _text_stream(text, word_gap) if text else b""
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        )
    info_fields = []
    if title is not None:
        info_fields.append(f"/Title ({_escape(title)})")
    if author is not None:
        info_fields.append(f"/Author ({_escape(author)})")
    info_id = None
    if info_fields:
        objects.append(f"<< {' '.join(info_fields)} >>".encode())
        info_id = len(objects)

    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref_offset = len(output)
    output += b"xref\n0 %d\n" % (len(objects) + 1)
    output += b"0000000000 65535 f \n"
    for offset in offsets:
        output += b"%010d 00000 n \n" % offset
    trailer = f"<< /Size {len(objects) + 1} /Root 1 0 R"
    if info_id is not None:
        trailer += f" /Info {info_id} 0 R"
    trailer += " >>"
    output += f"trailer\n{trailer}\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    return bytes(output)
