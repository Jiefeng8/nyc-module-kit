"""Reviewed font inputs and draft translations for approval-gated packets."""

from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path


LANGUAGES = ("en", "es", "zh")
REVIEW = {
    "es": "Traducción preliminar. Revise el texto legal con una persona cualificada y consulte la fuente oficial.",
    "zh": "本译文为草稿。法律措辞须经人工审核，请查阅官方来源。",
}

# Each key is also the English text. Dates, source IDs and URLs are supplied
# independently by the same projection used for English packets.
_COPY = {
    "Hearing checklist": ("Lista de preparación para la audiencia", "听证准备清单"),
    "Heat log": ("Registro de calefacción", "供暖记录"),
    "Unofficial summary of public records": ("Resumen no oficial de registros públicos", "公共记录的非官方摘要"),
    "Confirm the hearing date and how to respond with OATH.": ("Confirme con OATH la fecha de la audiencia y cómo responder.", "请向 OATH 确认听证日期和答复方式。"),
    "Gather your summons and supporting records. Use OATH's official instructions.": ("Reúna la citación y los documentos de respaldo. Siga las instrucciones oficiales de OATH.", "请准备传票和佐证材料，并遵循 OATH 的官方指引。"),
    "Official hearing guidance": ("Orientación oficial sobre audiencias", "官方听证指引"),
    "Rescheduling": ("Cambio de fecha", "改期"),
    "Missed hearings": ("Audiencias a las que no asistió", "缺席听证"),
    "OATH decides whether to grant a new hearing. This checklist is not legal advice.": ("OATH decide si concede una nueva audiencia. Esta lista no constituye asesoramiento legal.", "OATH 决定是否准许重新听证。本清单不构成法律建议。"),
    "Readings are recorded observations. HPD determines whether heat requirements were met.": ("Las lecturas son observaciones registradas. HPD determina si se cumplieron los requisitos de calefacción.", "读数是记录的观察结果。HPD 判定是否符合供暖要求。"),
    "Use the official agency instructions to seek help. This log is not a legal finding.": ("Consulte las instrucciones oficiales para solicitar ayuda. Este registro no constituye una determinación legal.", "请按机构的官方指引寻求帮助。本记录不构成法律认定。"),
    "Official heat and hot water guidance": ("Orientación oficial sobre calefacción y agua caliente", "官方供暖和热水指引"),
    "Independently sourced": ("Fuente independiente", "独立来源"),
    "Source snapshot or retrieval time": ("Fecha y hora de la fuente o de la consulta", "来源快照或获取时间"),
    "Replayed data.": ("Datos de reproducción.", "回放数据。"),
    "The prepare-by date is a planning recommendation.": ("La fecha de preparación es una recomendación de planificación.", "建议准备日期仅供计划参考。"),
    "This date applies only if this is your first request.": ("Esta fecha solo se aplica si es su primera solicitud.", "此日期仅适用于首次申请。"),
    "First-request rule": ("Regla de la primera solicitud", "首次申请规则"),
    "Time computation rule": ("Regla de cómputo de plazos", "期限计算规则"),
    "Hearing date": ("Fecha de la audiencia", "听证日期"),
    "Prepare by": ("Preparar antes de", "建议准备日期"),
    "Default notice mailed or hand-delivered": ("Aviso de decisión en rebeldía enviado por correo o entregado en mano", "缺席决定通知邮寄或当面送达日期"),
    "First-request deadline": ("Plazo para la primera solicitud", "首次申请截止日期"),
    "Summons": ("Citación", "传票"),
    "Observed at": ("Fecha y hora de observación", "观察时间"),
    "Indoor reading (F)": ("Temperatura interior (°F)", "室内读数（华氏度）"),
    "Outdoor reading (F)": ("Temperatura exterior (°F)", "室外读数（华氏度）"),
    "HPD heat complaints": ("Quejas de calefacción ante HPD", "HPD 供暖投诉数"),
    "User-reported temperature log (unverified measurements)": ("Registro de temperaturas aportado por el usuario (mediciones sin verificar)", "用户报告的温度记录（测量结果未经核实）"),
    "User-provided OATH default notice": ("Aviso de decisión en rebeldía de OATH aportado por el usuario", "用户提供的 OATH 缺席决定通知"),
    "UNKNOWN": ("DESCONOCIDO", "未知"),
}


def translate(text, lang):
    if lang == "en" or text not in _COPY:
        return text
    return _COPY[text][0 if lang == "es" else 1]


_FONTS = {
    "es": ("truetype/dejavu/DejaVuSans.ttf", "abdc775b21b1bc470d50c97e790d276f2054b7504e56e5bd3e64f48d68582322", -1),
    "zh": ("opentype/noto/NotoSansCJK-Regular.ttc", "b76b0433203017ca80401b2ee0dd69350349871c4b19d504c34dbdd80541690a", 2),
}


class PDFSetupError(ValueError):
    """A local dependency or reviewed font file is missing or invalid."""


def _font_path(relative):
    configured = os.environ.get("NYC_DEADLINES_PDF_FONT_DIR")
    if configured:
        return Path(configured) / Path(relative).name
    if os.name == "nt":
        local = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else Path.home() / "AppData" / "Local"
        return local / "nyc-module-kit" / "deadlines" / "pdf-fonts" / Path(relative).name
    return Path("/usr/share/fonts") / relative


def glyphs_for(lines, lang):
    """Extract just the required glyph outlines from the pinned host font."""
    try:
        from fontTools.pens.basePen import BasePen
        from fontTools.ttLib import TTFont
    except ImportError:
        raise PDFSetupError("Install the local PDF dependencies with python -m pip install -r modules/deadlines/pdf-requirements.txt.") from None

    relative, digest, face = _FONTS[lang]
    path = _font_path(relative)
    try:
        with path.open("rb") as source:
            data = source.read(24 * 1024 * 1024 + 1)
    except OSError:
        raise PDFSetupError("Install the reviewed PDF fonts using the instructions in modules/deadlines/TRACK_B_VALIDATION.md.") from None
    if sha256(data).hexdigest() != digest:
        raise PDFSetupError("The installed PDF font does not match the reviewed file.")

    class Outline(BasePen):
        def __init__(self, font, scale):
            super().__init__(font)
            self.scale = scale
            self.lines = []

        def command(self, verb, *points):
            values = [str(round(value * self.scale)) for point in points for value in point]
            self.lines.append(" ".join([*values, verb]) + "\n")

        def _moveTo(self, point):
            self.command("m", point)

        def _lineTo(self, point):
            self.command("l", point)

        def _curveToOne(self, a, b, end):
            self.command("c", a, b, end)

        def _closePath(self):
            self.command("h")

        def _endPath(self):
            pass

    result = {}
    with TTFont(BytesIO(data), fontNumber=face) as font:
        if lang == "zh" and font["name"].getDebugName(6) != "NotoSansCJKsc-Regular":
            raise ValueError("The reviewed Simplified Chinese font face was not found.")
        cmap, font_glyphs = font.getBestCmap(), font.getGlyphSet()
        scale = 1000 / font["head"].unitsPerEm
        for char in sorted(set("".join(lines) + "…")):
            name = cmap.get(ord(char))
            if name in (None, ".notdef"):
                raise ValueError("The reviewed PDF font lacks a required glyph.")
            glyph = font_glyphs[name]
            pen = Outline(font_glyphs, scale)
            glyph.draw(pen)
            result[char] = [round(glyph.width * scale), "".join(pen.lines)]
    return result
