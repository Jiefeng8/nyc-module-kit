"""Localized packet approval, PDF structure and optional real-font rendering."""

from contextlib import closing
from importlib.util import find_spec
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import ledger
import packets
from pdf_render import build_localized_pdf
import sandbox_worker


NOW = "2026-12-07T12:00:00Z"
HEARING = [{"source": packets.OATH_SOURCE, "fetched_at": NOW, "value": {"hearing_on": "2026-12-19"}, "replayed": True}]
HEAT = [{"source": "NWS", "fetched_at": NOW, "value": {"outdoor_f": 34}, "replayed": True}]


class LocalizedPacketTests(unittest.TestCase):
    def test_withdrawal_during_render_denies_pdf_delivery(self):
        with closing(ledger.SQLiteLedger()) as actions:
            authorized = True

            def resolve(*_):
                return HEAT if authorized else None

            def render(kind, facts):
                nonlocal authorized
                authorized = False
                return packets._packet_pdf(kind, facts, "en")

            options = {"ledger": actions, "user_id": "owner", "resolve_heat_evidence": resolve}
            action = packets.render_packet("heat_log", HEAT, **options)
            actions.decide(action["action_id"], "approve", plan_hash=action["plan_hash"], user_id="owner")
            with self.assertRaises(PermissionError):
                packets.approved_packet_pdf(action["action_id"], render_in_sandbox=render, **options)

    def test_approval_binds_language_and_revalidates_before_sandbox_delivery(self):
        def synthetic_outlines(lines, _lang):
            return {char: [600, "0 0 m\n500 0 l\n250 500 l\nh\n"] for char in set("".join(lines) + "…")}

        with closing(ledger.SQLiteLedger()) as actions, patch.object(packets.pdf_locale, "glyphs_for", synthetic_outlines):
            allowed = {"value": HEARING}
            def resolve(*_):
                return allowed["value"], None

            options = {"ledger": actions, "user_id": "owner", "resolve_hearing_evidence": resolve}
            action = packets.render_packet("hearing_checklist", HEARING, lang="zh", **options)
            proposal = action["action_id"]
            with self.assertRaises(PermissionError):
                packets.approved_packet_pdf(proposal, **options, now=NOW)
            self.assertIn("legal wording requires review", action["preview"])
            actions.decide(proposal, "approve", plan_hash=action["plan_hash"], user_id="owner")

            def render(kind, facts, *, lang):
                self.assertEqual(lang, "zh")
                return sandbox_worker.run_job({"operation": "pdf", **packets._localized_recipe(kind, facts, lang)})

            data = packets.approved_packet_pdf(proposal, **options, now=NOW, render_in_sandbox=render)
            for token in (b"/Subtype /Type3", b"/ToUnicode", b"/Lang (zh-Hans)", b"<542C>",
                          packets.OATH_HEARINGS.encode("ascii")):
                self.assertIn(token, data)
            allowed["value"] = None
            with self.assertRaises(PermissionError):
                packets.approved_packet_pdf(proposal, **options, now=NOW, render_in_sandbox=render)

    def test_renderer_rejects_executable_pdf_tokens_in_outline(self):
        glyphs = {"x": [600, "0 0 m\nendstream\n"], "…": [600, ""]}
        with self.assertRaisesRegex(ValueError, "Invalid localized glyph"):
            build_localized_pdf(["x"] * 3, glyphs, "es")

    @unittest.skipUnless(os.environ.get("NYC_DEADLINES_PDF_FONT_DIR") and find_spec("pymupdf") and find_spec("fontTools"),
                         "Optional pinned fonts and PDF reader are unavailable")
    def test_actual_fonts_render_extractable_spanish_and_chinese_with_working_links(self):
        import pymupdf

        for lang in ("es", "zh"):
            for kind, source, phrase, url in (
                ("hearing_checklist", HEARING, "audiencia" if lang == "es" else "听证", packets.OATH_HEARINGS),
                ("heat_log", HEAT, "calefacción" if lang == "es" else "供暖", packets.HPD_GUIDANCE),
            ):
                with self.subTest(lang=lang, kind=kind):
                    row, = source
                    rows = [{**row, "fetched_at": f"2026-12-07T12:00:{i:02d}Z"} for i in range(25)]
                    facts = packets._project_facts(kind, rows, "owner")
                    data = packets._packet_pdf(kind, facts, lang)
                    with pymupdf.open(stream=data, filetype="pdf") as document:
                        self.assertGreater(len(document), 1)
                        for page in document:
                            self.assertIn(phrase, page.get_text())
                            self.assertTrue(all(page.rect.contains(pymupdf.Rect(block[:4])) for block in page.get_text("blocks")))
                        first = document[0]
                        self.assertIn(url, {link["uri"] for link in first.get_links()})
                        self.assertLess(min(first.get_pixmap().samples), 30)
