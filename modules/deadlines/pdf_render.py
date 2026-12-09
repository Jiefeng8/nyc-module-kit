"""Pure PDF rendering shared by the host and isolated worker."""

from itertools import groupby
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
    return _serialize(objects)


def _serialize(objects):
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


# The host extracts outlines from the reviewed fonts. The worker accepts only
# PDF drawing operators with integer coordinates. It never parses font files.
_OUTLINE = re.compile(r"(?:(?:-?\d{1,5} ){2}[ml]\n|(?:-?\d{1,5} ){6}c\n|h\n)*")


def build_localized_pdf(lines, glyphs, lang):
    if (lang not in ("es", "zh") or not isinstance(lines, list) or not 3 <= len(lines) <= 2000
        or any(not isinstance(line, str) or len(line) > 300 or any(not c.isprintable() for c in line)
               for line in lines)):
        raise ValueError("Invalid localized packet text.")
    alphabet = sorted(set("".join(lines) + "…"))
    if not isinstance(glyphs, dict) or len(alphabet) > 512 or set(alphabet) != glyphs.keys():
        raise ValueError("Invalid localized packet alphabet.")
    for width, outline in glyphs.values():
        if (type(width) is not int or not 1 <= width <= 2000 or not isinstance(outline, str)
            or len(outline) > 30000 or not _OUTLINE.fullmatch(outline)):
            raise ValueError("Invalid localized glyph.")

    def pdf_string(value):
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    def text_width(value):
        return sum(glyphs[c][0] for c in value)

    def layout(line):
        for pos, part in enumerate(re.split(r"(https://[^\s]+)", line)):
            if pos % 2:
                if not part.isascii() or not re.fullmatch(r"https://[A-Za-z0-9/._:?#=&%+~-]+", part):
                    raise ValueError("Invalid packet link.")
                label = part
                while text_width(label) > 53000:
                    label = label.rstrip("…")[:-1] + "…"
                yield label, part
                continue
            while text_width(part) > 53000:
                width, stop = 0, 0
                for stop, char in enumerate(part):
                    width += glyphs[char][0]
                    if width > 53000:
                        break
                space = part.rfind(" ", 0, stop)
                if space > stop // 2:
                    stop = space
                yield part[:stop].strip(), None
                part = part[stop:].lstrip()
            if part.strip():
                yield part.strip(), None
        if not line.strip():
            yield "", None

    locale = {"es": "es", "zh": "zh-Hans"}[lang]
    objects = [f"<< /Type /Catalog /Pages 2 0 R /Lang ({locale}) >>".encode("ascii"), b""]

    def add(body):
        objects.append(body)
        return len(objects)

    def stream(data):
        return f"<< /Length {len(data)} >>\nstream\n".encode("ascii") + data + b"\nendstream"

    font_refs, codes = [], {}
    for start in range(0, len(alphabet), 200):
        group = alphabet[start:start + 200]
        widths, entries, unicode_map = [], [], []
        for code, char in enumerate(group, 1):
            width, outline = glyphs[char]
            glyph = add(stream(f"{width} 0 d0\n{outline}f\n".encode("ascii")))
            entries.append(f"/g{code} {glyph} 0 R")
            widths.append(str(width))
            unicode_map.append(f"<{code:02X}> <{char.encode('utf-16-be').hex().upper()}>")
            codes[char] = (len(font_refs) + 1, code)
        cmap = ["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
                "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
                "/CMapName /TrackBUnicode def", "/CMapType 2 def", "1 begincodespacerange", "<01> <FF>",
                "endcodespacerange"]
        for offset in range(0, len(unicode_map), 100):
            batch = unicode_map[offset:offset+100]
            cmap.extend([f"{len(batch)} beginbfchar", *batch, "endbfchar"])
        cmap.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
        unicode_ref = add(stream("\n".join(cmap).encode("ascii")))
        names = " ".join(f"/g{i}" for i in range(1, len(group) + 1))
        font_refs.append(add(
            (f"<< /Type /Font /Subtype /Type3 /FontBBox [-300 -500 2000 1600] /FontMatrix [.001 0 0 .001 0 0] "
             f"/CharProcs << {' '.join(entries)} >> /Encoding << /Type /Encoding /Differences [1 {names}] >> "
             f"/FirstChar 1 /LastChar {len(group)} /Widths [{' '.join(widths)}] /Resources << >> "
             f"/ToUnicode {unicode_ref} 0 R >>").encode("ascii")))

    fonts = " ".join(f"/F{i} {ref} 0 R" for i, ref in enumerate(font_refs, 1))
    header = [item for line in lines[:3] for item in layout(line)]
    body = [item for line in lines[3:] for item in layout(line)]
    rows_per_page = 47 - len(header)
    page_refs = []
    for start in range(0, max(len(body), 1), rows_per_page):
        commands, annotations = ["BT", "38 750 Td", "15 TL"], []
        for index, (line, uri) in enumerate(header + body[start:start + rows_per_page]):
            for font, chars in groupby((codes[c] for c in line), key=lambda code: code[0]):
                encoded = "".join(f"{code:02X}" for _, code in chars)
                commands.append(f"/F{font} 10 Tf <{encoded}> Tj")
            commands.append("T*")
            if uri:
                y = 750 - index * 15
                right = 38 + text_width(line) / 100
                link = (f"<< /Type /Annot /Subtype /Link /Rect [38 {y - 2} {right:.2f} {y + 10}] "
                        f"/Border [0 0 0] /A << /S /URI /URI ({pdf_string(uri)}) >> >>")
                annotations.append(f"{add(link.encode('ascii'))} 0 R")
        contents = add(stream("\n".join([*commands, "ET"]).encode("ascii")))
        page = add((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << {fonts} >> >> "
                    f"/Contents {contents} 0 R /Annots [{' '.join(annotations)}] >>").encode("ascii"))
        page_refs.append(f"{page} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(page_refs)}] /Count {len(page_refs)} >>".encode("ascii")
    return _serialize(objects)
