"""Pure PDF rendering shared by the host and isolated worker."""

import re
from textwrap import wrap


def build_pdf(title: str, lines: list[str], notice: str) -> bytes:
    """Build a PDF 1.4 document with standard Courier and a byte-offset xref."""
    width = 90
    wrapped = []
    for line in lines:
        # Give destinations their own physical lines. Keep the complete URI
        # in a link annotation even when its visible label has to be shortened.
        parts = re.split(r"(https://[^\s]+)", line)
        for index, part in enumerate(parts):
            if index % 2:
                label = part if len(part) <= width else part[:width - 15] + "... (open link)"
                wrapped.append((label, part))
            else:
                wrapped.extend((text, None) for text in wrap(part, width=width))
        if not line.strip():
            wrapped.append(("", None))

    def pdf_string(value):
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"]
    page_refs = []
    for start in range(0, len(wrapped), 46):
        page_number = len(objects) + 1
        page_refs.append(f"{page_number} 0 R")
        text_lines = [(title, None), (notice, None), ("", None), *wrapped[start:start + 46]]
        commands = ["BT", "/F1 9 Tf", "38 750 Td", "14 TL"]
        annotations = []
        for index, (line, uri) in enumerate(text_lines):
            commands.append(f"({pdf_string(line)}) Tj T*")
            if uri is not None:
                y = 750 - 14 * index
                right = 38 + len(line) * 5.4  # Courier glyph width at 9 pt.
                annotations.append((f"<< /Type /Annot /Subtype /Link /Rect [38 {y - 2} {right:.1f} {y + 9}] "
                                    f"/Border [0 0 0] /A << /S /URI /URI ({pdf_string(uri)}) >> >>").encode("ascii"))
        commands.append("ET")
        refs = " ".join(f"{page_number + 2 + i} 0 R" for i in range(len(annotations)))
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_number + 1} 0 R /Annots [{refs}] >>".encode("ascii")
        )
        stream = "\n".join(commands).encode("ascii") + b"\n"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream")
        objects.extend(annotations)
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(page_refs)}] /Count {len(page_refs)} >>".encode("ascii")

    document = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(document)
    document.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        document.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    document.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(document)
