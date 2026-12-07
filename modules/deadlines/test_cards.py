"""Tests for MCP App cards, card rendering/fallback helpers, and Track A service wiring."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

try:
    from . import cards_render, ledger, service
except ImportError:
    import cards_render
    import ledger
    import service

CARDS_DIR = Path(__file__).resolve().parent / "cards"
STRICT_CSP_TAG = (
    '<meta http-equiv="Content-Security-Policy" '
    'content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'unsafe-inline\';">'
)


class HtmlCardsStaticSafetyTests(unittest.TestCase):
    def test_cards_exist_have_strict_csp_and_zero_external_network(self):
        for filename in ("approval.html", "hearing.html"):
            path = CARDS_DIR / filename
            self.assertTrue(path.exists(), f"Missing {path}")
            content = path.read_text(encoding="utf-8")
            lower = content.lower()
            self.assertIn(STRICT_CSP_TAG.lower(), lower, filename)
            self.assertIn("unofficial summary of public records", lower, filename)
            self.assertNotIn("http://", lower, filename)
            self.assertNotIn("https://", lower, filename)
            self.assertNotIn("fetch(", lower, filename)
            self.assertNotIn("@import", lower, filename)
            self.assertNotIn("<link", lower, filename)
            self.assertNotIn("<img", lower, filename)
            self.assertNotIn("innerhtml", lower, filename)

    def test_approval_html_contains_required_controls_and_level1_guard(self):
        content = (CARDS_DIR / "approval.html").read_text(encoding="utf-8")
        self.assertIn("card_decide", content)
        self.assertIn("ui/open-link", content)
        self.assertIn("Allow this kind from now on", content)
        self.assertIn("Done for you", content)
        self.assertIn("Undo", content)
        self.assertIn("Pause these", content)

    def test_hearing_html_contains_required_notices_and_buttons(self):
        content = (CARDS_DIR / "hearing.html").read_text(encoding="utf-8")
        self.assertIn(
            cards_render.MISSED_HEARING_NOTICE,
            content,
        )
        self.assertIn("mailing or hand delivery of the default decision", content)
        self.assertIn("Add reminder", content)
        self.assertIn("Get checklist", content)
        self.assertIn("replayed", content)


class CardRenderAndFallbackTests(unittest.TestCase):
    def test_mask_summons_number_and_redact_names(self):
        self.assertEqual(cards_render.mask_summons_number("012345678X"), "******678X")
        self.assertEqual(cards_render.mask_summons_number("1234"), "****")
        self.assertEqual(cards_render.mask_summons_number("12"), "**")
        self.assertEqual(cards_render.mask_summons_number(""), "UNKNOWN")
        self.assertEqual(cards_render.mask_summons_number(None), "UNKNOWN")

        cleaned = cards_render.redact_third_party_names(
            {
                "ticket_number": "012345678X",
                "respondent_last_name": "SHOULD_BE_DROPPED",
                "nested": [
                    {
                        "respondent_name": "ALICE",
                        "applicant_name": "BOB",
                        "legalname": "ACME",
                        "keep": "yes",
                    }
                ],
            }
        )
        self.assertNotIn("respondent_last_name", cleaned)
        self.assertEqual(cleaned["nested"], [{"keep": "yes"}])

    def test_lint_card_text_catches_banned_phrases(self):
        self.assertEqual(
            cards_render.lint_card_text("Unofficial summary of public records; OATH decides."),
            [],
        )
        for phrase in cards_render.BANNED_PHRASES:
            violations = cards_render.lint_card_text(f"Notice: {phrase.upper()} today")
            self.assertTrue(violations, f"Expected violation for {phrase}")

    def test_xss_escaping_in_render_approval_and_hearing_html(self):
        xss_actions = [
            {
                "action_id": "act_1",
                "tier": "A",
                "status": "proposed",
                "preview": '<script>alert(1)</script> <b>x</b>',
                "payload": {"summons_number": "012345678X"},
            }
        ]
        approval_html = cards_render.render_approval_html(xss_actions, as_of="2026-12-06T12:00:00Z")
        self.assertIn(STRICT_CSP_TAG, approval_html)
        self.assertNotIn("<script>alert(1)</script>", approval_html)
        self.assertNotIn("<b>x</b>", approval_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", approval_html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", approval_html)
        self.assertNotIn("http://", approval_html.lower())
        self.assertNotIn("https://", approval_html.lower())

        xss_deadlines = [
            {
                "summons_number": "012345678X",
                "hearing_on": "<script>alert(1)</script>",
                "prep_by": "<b>x</b>",
                "respondent_last_name": "SECRET_NAME",
            }
        ]
        hearing_html = cards_render.render_hearing_html(
            xss_deadlines,
            as_of="2026-12-06T12:00:00Z",
            now=datetime(2026, 12, 6, 13, 0, tzinfo=timezone.utc),
        )
        self.assertIn(STRICT_CSP_TAG, hearing_html)
        self.assertNotIn("<script>alert(1)</script>", hearing_html)
        self.assertNotIn("<b>x</b>", hearing_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", hearing_html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", hearing_html)
        self.assertIn("******678X", hearing_html)
        self.assertNotIn("012345678X", hearing_html)
        self.assertNotIn("SECRET_NAME", hearing_html)

    def test_approval_text_fallback_never_leaks_nonces_and_gates_grant_button(self):
        local_ledger = ledger.InMemoryLedger()
        a_act = local_ledger.propose_action(
            "u1",
            type="calendar.create_event",
            tier="A",
            payload={"summons_number": "012345678X", "respondent_last_name": "HIDDEN"},
            preview="Add hearing reminder",
        )
        d_act = local_ledger.propose_action(
            "u1",
            type="gmail.create_draft",
            tier="D",
            payload={"to": "landlord@example.com"},
            preview="Draft email to landlord",
        )
        h_act = local_ledger.propose_action(
            "u1",
            type="handoff.open_url",
            tier="H",
            payload={"url_key": "oath_reschedule"},
            preview="Open OATH reschedule form",
        )
        pending_with_meta = local_ledger.list_pending_approvals("u1", include_card_meta=True)
        nonces = list(pending_with_meta["_meta"]["card_nonces"].values())
        self.assertEqual(len(nonces), 3)

        text_all = cards_render.approval_text_fallback(
            pending_with_meta, as_of="2026-12-06T12:00:00Z"
        )
        self.assertIn("Unofficial summary of public records", text_all)
        self.assertIn("******678X", text_all)
        self.assertNotIn("012345678X", text_all)
        self.assertNotIn("HIDDEN", text_all)
        for nonce in nonces:
            self.assertNotIn(nonce, text_all)
        self.assertEqual(cards_render.lint_card_text(text_all), [])

        # Level 1 (tier A) gets the grant hint
        text_a = cards_render.approval_text_fallback([a_act], as_of="2026-12-06T12:00:00Z")
        self.assertIn("Allow this kind from now on", text_a)

        # Level 2 (tier D and tier H) NEVER gets the grant hint
        text_d = cards_render.approval_text_fallback([d_act], as_of="2026-12-06T12:00:00Z")
        text_h = cards_render.approval_text_fallback([h_act], as_of="2026-12-06T12:00:00Z")
        self.assertNotIn("Allow this kind from now on", text_d)
        self.assertNotIn("Allow this kind from now on", text_h)

        html_d = cards_render.render_approval_html([d_act], as_of="2026-12-06T12:00:00Z")
        self.assertNotIn("Allow this kind from now on", html_d)

        # Tier S only gets it when existing_group is True
        s_new = {"action_id": "act_s1", "tier": "S", "status": "proposed", "preview": "Invite", "payload": {}}
        s_existing = {
            "action_id": "act_s2",
            "tier": "S",
            "status": "proposed",
            "preview": "Group update",
            "payload": {"existing_group": True},
        }
        self.assertNotIn("Allow this kind from now on", cards_render.approval_text_fallback([s_new]))
        self.assertIn("Allow this kind from now on", cards_render.approval_text_fallback([s_existing]))

    def test_hearing_text_fallback_and_html_rules(self):
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        fresh_as_of = (now - timedelta(hours=6)).isoformat().replace("+00:00", "Z")
        stale_as_of = (now - timedelta(hours=72)).isoformat().replace("+00:00", "Z")

        deadlines = [
            {
                "summons_number": "012345678X",
                "hearing_on": "2027-01-19",
                "prep_by": "2027-01-12",
                "respondent_last_name": "SHOULD_BE_DROPPED",
            }
        ]

        fresh_text = cards_render.hearing_text_fallback(
            deadlines, as_of=fresh_as_of, now=now, replayed=True
        )
        self.assertIn("******678X", fresh_text)
        self.assertNotIn("012345678X", fresh_text)
        self.assertNotIn("SHOULD_BE_DROPPED", fresh_text)
        self.assertIn("replayed", fresh_text.lower())
        self.assertIn("2027-01-19", fresh_text)
        self.assertIn("2027-01-12", fresh_text)
        self.assertIn("Unofficial summary of public records", fresh_text)
        self.assertIn(cards_render.MISSED_HEARING_NOTICE, fresh_text)
        self.assertNotIn("stale", fresh_text.lower())
        self.assertEqual(cards_render.lint_card_text(fresh_text), [])

        stale_text = cards_render.hearing_text_fallback(
            [{"summons_number": "012345678X"}], as_of=stale_as_of, now=now, replayed=False
        )
        self.assertIn("stale", stale_text.lower())
        self.assertIn("UNKNOWN", stale_text)
        self.assertNotIn("replayed", stale_text.lower())
        self.assertEqual(cards_render.lint_card_text(stale_text), [])

        stale_html = cards_render.render_hearing_html(
            [{"summons_number": "012345678X"}], as_of=stale_as_of, now=now, replayed=True
        )
        self.assertIn("stale", stale_html.lower())
        self.assertIn("replayed", stale_html.lower())
        self.assertIn("UNKNOWN", stale_html)
        self.assertIn("******678X", stale_html)
        self.assertIn(cards_render.MISSED_HEARING_NOTICE, stale_html)


class ServiceWiringTests(unittest.TestCase):
    def test_service_cards_registry_and_lazy_router(self):
        self.assertIn("approval", service.cards)
        self.assertIn("hearing", service.cards)
        self.assertEqual(service.cards["approval"]["html"], "cards/approval.html")
        self.assertEqual(service.cards["approval"]["tool"], "list_pending_approvals")
        self.assertTrue(callable(service.cards["approval"]["fallback"]))
        self.assertEqual(service.cards["hearing"]["html"], "cards/hearing.html")
        self.assertEqual(service.cards["hearing"]["tool"], "deadlines_for")
        self.assertTrue(callable(service.cards["hearing"]["fallback"]))

        # Runs cleanly when FastAPI is absent (or returns an APIRouter if installed).
        built = service.build_router()
        if "fastapi" not in sys.modules:
            self.assertIsNone(built)

    def test_build_router_with_mock_fastapi_uses_authenticated_session(self):
        routes: dict[tuple[str, str], object] = {}
        auth_deps: list[object] = []

        class FakeHTTPException(Exception):
            def __init__(self, status_code: int, detail: str = ""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        def fake_depends(dep):
            auth_deps.append(dep)
            return dep

        class FakeRequest:
            def __init__(self, user_id=None):
                self.state = types.SimpleNamespace(user_id=user_id)

        class FakeAPIRouter:
            def get(self, path: str):
                def deco(fn):
                    routes[("GET", path)] = fn
                    return fn
                return deco

            def post(self, path: str):
                def deco(fn):
                    routes[("POST", path)] = fn
                    return fn
                return deco

        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.APIRouter = FakeAPIRouter  # type: ignore[attr-defined]
        fake_fastapi.Depends = fake_depends  # type: ignore[attr-defined]
        fake_fastapi.HTTPException = FakeHTTPException  # type: ignore[attr-defined]
        fake_fastapi.Request = FakeRequest  # type: ignore[attr-defined]

        local_ledger = ledger.InMemoryLedger()
        with patch.dict(sys.modules, {"fastapi": fake_fastapi}):
            router = service.build_router(ledger_instance=local_ledger)

        self.assertIsNotNone(router)
        expected_routes = {
            ("GET", "/approvals"),
            ("POST", "/approvals/{action_id}/decide"),
            ("POST", "/approvals/{action_id}/undo"),
            ("GET", "/grants"),
            ("POST", "/grants"),
            ("POST", "/grants/{grant_id}/revoke"),
            ("POST", "/autonomy/pause"),
            ("GET", "/deadlines"),
            ("POST", "/playbooks/{playbook_id}/run"),
            ("POST", "/packets/render"),
        }
        self.assertEqual(set(routes.keys()), expected_routes)

        # Default auth dependency rejects unauthenticated requests with 401 and reads request.state.user_id
        self.assertTrue(auth_deps)
        default_auth = auth_deps[0]
        with self.assertRaises(FakeHTTPException) as unauth_ctx:
            default_auth(FakeRequest(user_id=None))
        self.assertEqual(unauth_ctx.exception.status_code, 401)
        self.assertEqual(default_auth(FakeRequest(user_id="u_route")), "u_route")

        # Exercise routes using authenticated session_user_id (no caller-supplied user_id needed)
        grant = routes[("POST", "/grants")](
            {
                "action_type": "calendar.create_event",
                "scope": {"kind": "calendar", "id": "hearings"},
            },
            session_user_id="u_route",
        )
        self.assertEqual(grant["user_id"], "u_route")
        self.assertEqual(len(routes[("GET", "/grants")](session_user_id="u_route")), 1)

        # Spoofed body user_id on POST /grants, /decide, /autonomy/pause -> 403
        with self.assertRaises(FakeHTTPException) as spoof_grant:
            routes[("POST", "/grants")](
                {"user_id": "victim", "action_type": "calendar.create_event", "scope": {}},
                session_user_id="u_route",
            )
        self.assertEqual(spoof_grant.exception.status_code, 403)

        # Revoking another user's grant -> 403; owner -> succeeds
        with self.assertRaises(FakeHTTPException) as other_revoke:
            routes[("POST", "/grants/{grant_id}/revoke")](grant["grant_id"], session_user_id="attacker")
        self.assertEqual(other_revoke.exception.status_code, 403)
        routes[("POST", "/grants/{grant_id}/revoke")](grant["grant_id"], session_user_id="u_route")

        act = local_ledger.propose_action(
            "u_route",
            type="calendar.create_event",
            tier="A",
            payload={"hearing_on": "2027-01-19"},
            preview="Reminder",
        )
        pending = routes[("GET", "/approvals")](include_card_meta=False, session_user_id="u_route")
        self.assertEqual(len(pending), 1)
        self.assertEqual(routes[("GET", "/approvals")](include_card_meta=False, session_user_id="attacker"), [])

        with self.assertRaises(FakeHTTPException) as spoof_decide:
            routes[("POST", "/approvals/{action_id}/decide")](
                act["action_id"],
                {"choice": "approve", "plan_hash": act["plan_hash"], "user_id": "victim"},
                session_user_id="u_route",
            )
        self.assertEqual(spoof_decide.exception.status_code, 403)

        decided = routes[("POST", "/approvals/{action_id}/decide")](
            act["action_id"],
            {"choice": "approve", "plan_hash": act["plan_hash"]},
            session_user_id="u_route",
        )
        self.assertEqual(decided["status"], "executed")

        # Another user cannot undo u_route's action -> 403; owner succeeds
        with self.assertRaises(FakeHTTPException) as other_undo:
            routes[("POST", "/approvals/{action_id}/undo")](act["action_id"], session_user_id="attacker")
        self.assertEqual(other_undo.exception.status_code, 403)

        undone = routes[("POST", "/approvals/{action_id}/undo")](act["action_id"], session_user_id="u_route")
        self.assertEqual(undone["status"], "undone")

        with self.assertRaises(FakeHTTPException) as spoof_pause:
            routes[("POST", "/autonomy/pause")]({"user_id": "victim", "paused": True}, session_user_id="u_route")
        self.assertEqual(spoof_pause.exception.status_code, 403)

        paused = routes[("POST", "/autonomy/pause")]({"paused": True}, session_user_id="u_route")
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["user_id"], "u_route")

    def test_pdf_approval_card_displays_material_facts_in_text_and_html(self):
        pdf_action = {
            "action_id": "act_pdf_1",
            "tier": "L",
            "type": "packet.heat_log",
            "status": "proposed",
            "preview": "Build Heat log PDF (2 cited facts). Unofficial summary of public records.",
            "payload": {
                "kind": "heat_log",
                "lang": "en",
                "fact_count": 2,
                "pdf_sha256": "0123456789abcdef9999",
                "facts": [
                    {
                        "source": "user_reading",
                        "fetched_at": "2026-12-06T23:00:00Z",
                        "respondent_last_name": "PRIVATE_NAME",
                        "value": {"indoor_f": 58.5, "observed_at": "2026-12-06T23:00:00Z"},
                    },
                    {
                        "source": "KNYC",
                        "fetched_at": "2026-12-06T23:00:00Z",
                        "value": {"outdoor_f": 41, "summons_number": "012345678X", "note": "<script>x</script>"},
                    },
                ],
            },
        }
        text = cards_render.approval_text_fallback([pdf_action], as_of="2026-12-06T23:05:00Z")
        self.assertIn("Material facts:", text)
        self.assertIn("user_reading", text)
        self.assertIn("58.5", text)
        self.assertIn("KNYC", text)
        self.assertIn("41", text)
        self.assertIn("******678X", text)
        self.assertIn("0123456789abcdef", text)
        self.assertNotIn("012345678X", text)
        self.assertNotIn("PRIVATE_NAME", text)
        self.assertEqual(cards_render.lint_card_text(text), [])

        html_out = cards_render.render_approval_html([pdf_action], as_of="2026-12-06T23:05:00Z")
        self.assertIn("Material facts:", html_out)
        self.assertIn("58.5", html_out)
        self.assertIn("******678X", html_out)
        self.assertNotIn("PRIVATE_NAME", html_out)
        self.assertNotIn("<script>x</script>", html_out)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", html_out)

        approval_card_src = (CARDS_DIR / "approval.html").read_text(encoding="utf-8")
        self.assertIn("Material facts:", approval_card_src)

    def test_on_report_verified_proposes_and_auto_executes_under_grant(self):
        local_ledger = ledger.InMemoryLedger()

        # Ignores non-summons, missing user_id, or junk/missing dates
        self.assertIsNone(service.on_report_verified({"kind": "no_heat", "user_id": "u1"}, ledger_instance=local_ledger))
        self.assertIsNone(service.on_report_verified({"kind": "summons", "hearing_date": "2027-01-19"}, ledger_instance=local_ledger))
        self.assertIsNone(
            service.on_report_verified(
                {"kind": "summons", "user_id": "u1", "hearing_date": "5201-05-12"},
                ledger_instance=local_ledger,
            )
        )

        # Without a grant -> proposed Tier A calendar.create_event with masked summons
        proposed = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": "u1",
                "report_id": "rep_1",
                "verification_id": "ver_1",
                "claim": {
                    "summons_number": "012345678X",
                    "hearing_date": "2027-01-19",
                },
                "respondent_last_name": "SHOULD_NOT_APPEAR",
            },
            ledger_instance=local_ledger,
        )
        self.assertIsNotNone(proposed)
        self.assertEqual(proposed["tier"], "A")
        self.assertEqual(proposed["type"], "calendar.create_event")
        self.assertEqual(proposed["status"], "proposed")
        self.assertIn("******678X", proposed["preview"])
        self.assertNotIn("012345678X", proposed["preview"])
        self.assertNotIn("SHOULD_NOT_APPEAR", str(proposed))

        # With a standing grant -> auto-executes and supports Undo
        grant = local_ledger.create_grant(
            "u2",
            "calendar.create_event",
            {"kind": "calendar", "id": "hearings"},
            tier="A",
        )
        executed = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": "u2",
                "report_id": "rep_2",
                "summons_number": "9988776655",
                "hearing_date": "2027-02-10",
            },
            ledger_instance=local_ledger,
        )
        self.assertIsNotNone(executed)
        self.assertEqual(executed["status"], "executed")
        self.assertEqual(executed["decided_by"], f"grant:{grant['grant_id']}")
        self.assertIsNotNone(executed["undo_until"])
        undone = local_ledger.undo(executed["action_id"], user_id="u2")
        self.assertEqual(undone["status"], "undone")

    def test_on_report_contradicted_emits_card_ready_without_actions(self):
        local_ledger = ledger.InMemoryLedger()
        evt = service.on_report_contradicted(
            {
                "kind": "summons",
                "user_id": "u_contra",
                "report_id": "rep_99",
                "verification_id": "ver_99",
                "summons_number": "012345678X",
                "respondent_last_name": "SHOULD_BE_REDACTED",
                "sources": [{"dataset_id": "jz4z-kudi", "respondent_name": "SECRET"}],
            },
            ledger_instance=local_ledger,
        )
        self.assertEqual(local_ledger.actions, {})
        self.assertEqual(evt["topic"], "card.ready")
        card = evt["payload"]
        self.assertEqual(card["kind"], "report")
        self.assertEqual(card["action_ids"], [])
        self.assertIn("OATH disagreed", card["title"])
        self.assertIn("unofficial summary of public records", card["title"].lower())
        self.assertIn("******678X", card["title"])
        self.assertNotIn("012345678X", str(card))
        self.assertNotIn("SHOULD_BE_REDACTED", str(card))
        self.assertNotIn("SECRET", str(card))

        events = local_ledger.list_events("card.ready")
        self.assertEqual(len(events), 1)


if __name__ == "__main__":
    unittest.main()
