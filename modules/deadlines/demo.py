"""Serve the local Deadlines demo with only Python's standard library."""

from contextlib import closing
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
from urllib.parse import parse_qs

import cards_render
from ledger import SQLiteLedger
import packets
import playbooks
import service


DEMO_USER = "local-demo"
SOURCE_URL = "https://data.cityofnewyork.us/d/jz4z-kudi"


def card_content(document):
    main = document.split('<main class="card">', 1)[1].split("</main>", 1)[0]
    # The existing fallback buttons are visual previews. The shell supplies
    # the forms that bind user decisions to the actual ledger.
    return main.split('<div class="actions">', 1)[0]


class Demo:
    def __init__(self, ledger):
        self.ledger = ledger
        fixture = Path(__file__).with_name("fixtures") / "oath_sample.json"
        self.fixture = json.loads(fixture.read_text(encoding="utf-8"))
        self.report = next(case["report"] for case in self.fixture["cases"] if case["fixture_id"] == "sample_verified_1")
        self.token = secrets.token_urlsafe(32)
        self.verification = None
        self.hearing = None
        self.actions = {}

    def submit(self, day, scenario="recorded"):
        report = {**self.report, "claim": {**self.report["claim"], "hearing_date": day}}
        inputs = dict(self.fixture)
        if scenario == "missing":
            # Deliberately use an empty saved selection for the same claim.
            inputs["oath_rows"] = []
        elif scenario == "stale":
            inputs["now"] = (datetime.fromisoformat(inputs["now"]) + timedelta(days=3)).isoformat()
        elif scenario != "recorded":
            raise ValueError("Unknown replay scenario.")
        self.verification = service.verify_summons(report, inputs)
        if self.verification["result"] == "verified":
            self.hearing = playbooks.hearing_plan(day, today=datetime.fromisoformat(self.fixture["now"]).date())
            self.hearing["summons_masked"] = cards_render.mask_summons_number(report["claim"]["summons_number"])
        else:
            self.hearing = None
        self.actions.clear()

    def propose(self, kind):
        if not self.hearing or kind in self.actions:
            raise ValueError("Submit a verified report before proposing an action.")
        if kind == "reminder":
            action = service.on_report_verified({
                **self.report, "user_id": DEMO_USER, "hearing_date": self.hearing["hearing_on"],
                "verification_id": self.verification["verification_id"],
            }, ledger_instance=self.ledger)
        else:
            evidence, _ = self.resolve_hearing_evidence(DEMO_USER, [])
            action = packets.render_packet("hearing_checklist", evidence, user_id=DEMO_USER, ledger=self.ledger,
                                           resolve_hearing_evidence=self.resolve_hearing_evidence)
        if not action:
            raise ValueError("The module could not propose that action.")
        self.actions[kind] = action["action_id"]

    def resolve_hearing_evidence(self, owner, _requested):
        if owner != DEMO_USER or not self.hearing or self.verification["result"] != "verified":
            return None, None
        return [{"source": self.verification["sources"][0]["dataset_id"], "fetched_at": self.fixture["as_of"],
                 "value": self.hearing, "replayed": True}], None

    def action(self, kind):
        action_id = self.actions.get(kind)
        return self.ledger.get_action(action_id) if action_id else None

    def form(self, command, label, fields=""):
        return (f'<form method="post" class="actions"><input type="hidden" name="csrf" value="{self.token}">'
                f'<input type="hidden" name="command" value="{command}">{fields}'
                f'<button class="btn btn-primary">{label}</button></form>')

    def page(self):
        day = escape(self.report["claim"]["hearing_date"])
        parts = ['<h1>Deadlines &amp; Licences</h1><p>Synthetic replay · local calendar and PDF</p>',
                 '<h2>Summons report</h2>', self.form("submit", "Submit synthetic report", (
                     f'<label>Claimed hearing date <input name="day" type="date" value="{day}" required></label>'
                     '<label>Replay evidence <select name="scenario"><option value="recorded">Recorded fixture</option>'
                     '<option value="missing">No matching row</option><option value="stale">Stale fixture</option>'
                     '</select></label>'))]
        if self.verification:
            parts += [f'<h2>Verification · {escape(self.verification["result"])}</h2>',
                      f'<p>{escape(self.verification["explanation"])}</p>']
            for source in self.verification["sources"]:
                parts.append(f'<p>Fixture citation: {escape(source["name"])} · {escape(source["row_ref"])} · '
                             f'{escape(source["as_of"])}. <a href="{SOURCE_URL}">NYC Open Data reference</a></p>')
        if self.hearing:
            hearing_card = card_content(cards_render.render_hearing_html(
                [self.hearing], replayed=True, as_of=self.fixture["as_of"],
                now=datetime.fromisoformat(self.fixture["now"])))
            # Keep the simulation aligned with the reviewed rule while Track A
            # coordinates the wording in the shared hearing card.
            parts.append(hearing_card.replace(
                escape(cards_render.MISSED_HEARING_NOTICE),
                'A first request uses the mailing or hand-delivery date of the default decision. '
                f'<a href="{playbooks.FIRST_REQUEST_CITE["url"]}">OATH rules for reopening a hearing</a>.',
            ))
            for kind, label in (("reminder", "hearing reminder"), ("checklist", "checklist PDF")):
                action = self.action(kind)
                if action is None:
                    parts.append(self.form(kind, f"Propose {label}"))
                elif action["status"] == "proposed":
                    parts.append(card_content(cards_render.render_approval_html([action])))
                    parts.append(self.form(f"approve-{kind}", f"Approve {label}",
                                           f'<input type="hidden" name="action" value="{escape(action["action_id"])}">'
                                           f'<input type="hidden" name="hash" value="{escape(action["plan_hash"])}">'))
                else:
                    parts.append(f'<p>{label.capitalize()}: {escape(action["status"])}.</p>')
                    receipt = action["receipt"] or {}
                    if (kind == "reminder" and action["status"] == "executed"
                        and receipt.get("ok") and receipt.get("executor") == "local_calendar"):
                        parts.append('<p>Reminder created in the local app calendar.</p>')
                        parts.append(self.form("undo-reminder", "Undo reminder",
                                               f'<input type="hidden" name="action" value="{escape(action["action_id"])}">'))
                    if kind == "checklist" and action["status"] == "executed":
                        parts.append('<p><a href="/checklist.pdf">Open approved checklist PDF</a></p>')
        return ('<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Deadlines demo</title>'
                f'<style>{cards_render._CARD_BASE_CSS}</style><main class="card">{"".join(parts)}</main></html>')


def handler_for(demo):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, mime="text/html; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def local_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.local_host():
                return self.reply(403, b"Use the printed loopback URL.")
            if self.path == "/":
                return self.reply(200, demo.page().encode())
            if self.path == "/checklist.pdf" and demo.action("checklist"):
                try:
                    pdf = packets.approved_packet_pdf(
                        demo.actions["checklist"], user_id=DEMO_USER, ledger=demo.ledger,
                        resolve_hearing_evidence=demo.resolve_hearing_evidence, now=demo.fixture["now"],
                    )
                except (PermissionError, ValueError):
                    return self.reply(403, b"Approve the checklist before opening it.")
                return self.reply(200, pdf, "application/pdf")
            self.reply(404, b"Demo page not found.")

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not self.local_host() or self.path != "/" or not 0 < size <= 2048:
                    return self.reply(403, b"Invalid demo request.")
                fields = parse_qs(self.rfile.read(size).decode(), max_num_fields=6)
                if not secrets.compare_digest(fields.get("csrf", [""])[0].encode(), demo.token.encode()):
                    return self.reply(403, b"Invalid demo form token.")
                command = fields.get("command", [""])[0]
                if command == "submit":
                    demo.submit(fields.get("day", [""])[0], fields.get("scenario", ["recorded"])[0])
                elif command in ("reminder", "checklist"):
                    demo.propose(command)
                elif command in ("approve-reminder", "approve-checklist"):
                    action_id = demo.actions[command.removeprefix("approve-")]
                    if fields["action"][0] != action_id:
                        return self.reply(409, b"The preview changed. Return to the demo and review the new action.")
                    demo.ledger.decide(action_id, "approve", plan_hash=fields["hash"][0], user_id=DEMO_USER)
                elif command == "undo-reminder":
                    if fields["action"][0] != demo.actions["reminder"]:
                        return self.reply(409, b"The reminder changed. Return to the demo and review it.")
                    demo.ledger.undo(demo.actions["reminder"], user_id=DEMO_USER)
                else:
                    return self.reply(400, b"Unknown demo action.")
            except (KeyError, PermissionError, ValueError):
                return self.reply(400, b"This action could not be completed. Return to the demo and try again.")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def main():
    with closing(SQLiteLedger()) as ledger:
        with HTTPServer(("127.0.0.1", 0), handler_for(Demo(ledger))) as server:
            print(f"Open http://127.0.0.1:{server.server_port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
