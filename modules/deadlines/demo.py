"""Serve the Deadlines replay demo over loopback, with optional localized PDFs."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import secrets
from urllib.parse import parse_qs, urlencode

import cards_render
from ledger import SQLiteLedger
import packets
import playbooks
import replay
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
        self.cases = {case["fixture_id"]: case for case in self.fixture["cases"]}
        self.report = self.cases["sample_verified_1"]["report"]
        self.inputs = self.fixture
        self.scenario = "recorded"
        self.token = secrets.token_urlsafe(32)
        self.verification = None
        self.hearing = None
        self.missed = None
        self.actions = {}
        self.reminders = {}
        self.reminder_key = None

    def submit(self, day, scenario="recorded"):
        case_id = "reschedule_new_date_after_change" if scenario == "rescheduled" else "sample_verified_1"
        case = self.cases[case_id]
        inputs = replay._replay_inputs(self.fixture, case)
        claim = case["report"]["claim"]
        day = day or claim["hearing_date"]
        report = {**case["report"], "claim": {**claim, "hearing_date": day}}
        if scenario == "missing":
            # Deliberately use an empty saved selection for the same claim.
            inputs["oath_rows"] = []
        elif scenario == "unavailable":
            inputs.update(as_of=None, oath_rows=[])
        elif scenario == "stale":
            inputs["now"] = (datetime.fromisoformat(inputs["now"]) + timedelta(days=3)).isoformat()
        elif scenario == "urgent":
            # Advance the simulated publication and clock, not the real one.
            inputs["as_of"] = "2027-01-17T11:00:00Z"
            inputs["now"] = "2027-01-17T12:00:00Z"
        elif scenario == "missed":
            inputs["as_of"] = "2027-01-20T11:00:00Z"
            inputs["now"] = "2027-01-20T12:00:00Z"
            inputs["oath_rows"] = [{**row, "hearing_status": "DEFAULTED", "hearing_result": "DEFAULTED"}
                                  for row in inputs["oath_rows"]]
        elif scenario not in ("recorded", "rescheduled"):
            raise ValueError("Unknown replay scenario.")
        if self.verification and (report, inputs, scenario) == (self.report, self.inputs, self.scenario):
            return
        self.report, self.inputs, self.scenario = report, inputs, scenario
        self.verification = service.verify_summons(report, inputs)
        self.hearing, self.missed = None, None
        self.reminder_key = None
        self.actions.clear()
        if self.verification["result"] == "verified" and scenario == "missed":
            self.missed = playbooks.run_playbook(playbooks.MISSED_HEARING, {
                "source": playbooks.DATASET, "as_of": inputs["as_of"], "key_hash": "0" * 64,
                "hearing_date": day, "hearing_status": "DEFAULTED", "hearing_result": "DEFAULTED",
            }, user_id=DEMO_USER, now=inputs["now"])
        elif self.verification["result"] == "verified":
            self.hearing = playbooks.hearing_plan(day, today=datetime.fromisoformat(inputs["now"]).date())
            subject = report["subject_key"]
            ticket = claim.get("summons_number")
            if ticket is None and subject["type"] == "summons_number":
                ticket = subject["value"]
            self.hearing["summons_masked"] = cards_render.mask_summons_number(ticket)
            self.reminder_key = (ticket, self.hearing["hearing_on"])
            if self.reminder_key in self.reminders:
                self.actions["reminder"] = self.reminders[self.reminder_key]

    def propose(self, kind, *, lang="en"):
        if not self.hearing:
            raise ValueError("Submit a verified report before proposing an action.")
        current = self.action(kind)
        if current:
            if current["status"] == "proposed":
                return
            if current["status"] == "executed" and (kind == "reminder" or current["payload"]["lang"] == lang):
                return
        if kind == "reminder":
            action = service.on_report_verified({
                **self.report, "user_id": DEMO_USER, "hearing_date": self.hearing["hearing_on"],
                "verification_id": self.verification["verification_id"],
            }, ledger_instance=self.ledger)
        else:
            evidence, _ = self.resolve_hearing_evidence(DEMO_USER, [])
            action = packets.render_packet("hearing_checklist", evidence, user_id=DEMO_USER, ledger=self.ledger, lang=lang,
                                           resolve_hearing_evidence=self.resolve_hearing_evidence)
        if not action:
            raise ValueError("The module could not propose that action.")
        self.actions[kind] = action["action_id"]
        if kind == "reminder":
            self.reminders[self.reminder_key] = action["action_id"]

    def resolve_hearing_evidence(self, owner, _requested):
        if owner != DEMO_USER or not self.hearing or self.verification["result"] != "verified":
            return None, None
        return [{"source": self.verification["sources"][0]["dataset_id"], "fetched_at": self.inputs["as_of"],
                 "value": self.hearing, "replayed": True}], None

    def action(self, kind):
        action_id = self.actions.get(kind)
        return self.ledger.get_action(action_id) if action_id else None

    def form(self, command, label, fields=""):
        return (f'<form method="post" class="actions"><input type="hidden" name="csrf" value="{self.token}">'
                f'<input type="hidden" name="command" value="{command}">{fields}'
                f'<button class="btn btn-primary">{label}</button></form>')

    def checklist_form(self, lang="en"):
        options = "".join(f'<option value="{code}"{" selected" if code == lang else ""}>{label}</option>'
                          for code, label in (("en", "English"), ("es", "Español"), ("zh", "简体中文")))
        return self.form("checklist", "Propose checklist PDF",
                         f'<label>PDF language <select name="lang">{options}</select></label>')

    def page(self):
        parts = ['<h1>Deadlines &amp; Licences</h1><p>Synthetic replay · local calendar and PDF</p>',
                 '<h2>Summons report</h2>', self.form("submit", "Submit synthetic report", (
                     '<label>Override claimed hearing date <input name="day" type="date"></label>'
                     '<label>Replay evidence <select name="scenario"><option value="recorded">Recorded fixture</option>'
                     '<option value="missing">No matching row</option><option value="stale">Stale fixture</option>'
                     '<option value="unavailable">Unavailable snapshot</option>'
                     '<option value="urgent">Urgent hearing simulation</option>'
                     '<option value="rescheduled">Recorded reschedule</option>'
                     '<option value="missed">Missed hearing simulation</option>'
                     '</select></label>'))]
        if self.verification:
            parts += [f'<h2>Verification · {escape(self.verification["result"])}</h2>',
                      f'<p>{escape(self.verification["explanation"])}</p>']
            for source in self.verification["sources"]:
                parts.append(f'<p>Fixture citation: {escape(source["name"])} · {escape(source["row_ref"])} · '
                             f'{escape(source["as_of"])}. <a href="{SOURCE_URL}">NYC Open Data reference</a></p>')
        if self.missed:
            parts.append(f'<h2>Missed hearing simulation</h2><p>{escape(self.missed["reason"])}</p>'
                         f'<p><a href="{playbooks.OATH_REOPEN}">Official OATH reopening guidance</a></p>')
        if self.hearing:
            if self.scenario == "urgent":
                parts.append("<p>Simulated clock: the preparation target has passed and the hearing is still ahead.</p>")
            hearing_card = card_content(cards_render.render_hearing_html(
                [self.hearing], replayed=True, as_of=self.inputs["as_of"],
                now=datetime.fromisoformat(self.inputs["now"])))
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
                    parts.append(self.checklist_form() if kind == "checklist" else self.form(kind, f"Propose {label}"))
                elif action["status"] == "proposed":
                    parts.append(card_content(cards_render.render_approval_html([action])))
                    parts.append(self.form(f"approve-{kind}", f"Approve {label}",
                                           f'<input type="hidden" name="action" value="{escape(action["action_id"])}">'
                                           f'<input type="hidden" name="hash" value="{escape(action["plan_hash"])}">'))
                    if kind == "reminder":
                        parts.append(self.form("reject-reminder", "Reject hearing reminder",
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
                        query = urlencode({"action": action["action_id"]})
                        parts.append(f'<p><a href="/checklist.pdf?{query}" download="hearing_checklist.pdf">'
                                     'Download approved checklist PDF</a></p>')
                        parts.append(self.checklist_form(action["payload"]["lang"]))
                    elif kind == "checklist" and action["status"] in ("expired", "failed"):
                        parts.append(self.checklist_form(action["payload"]["lang"]))
                    if kind == "reminder" and action["status"] in ("rejected", "undone", "expired", "failed"):
                        parts.append(self.form(kind, "Propose hearing reminder again"))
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
            path, _, query = self.path.partition("?")
            if path == "/favicon.ico" and not query:
                return self.reply(204, b"")
            if path == "/checklist.pdf":
                try:
                    requested = parse_qs(query, max_num_fields=1).get("action", [])
                    current = demo.actions.get("checklist")
                    if not current or requested != [current]:
                        return self.reply(403, b"This checklist is unavailable. Review and approve a current checklist.")
                    pdf = packets.approved_packet_pdf(
                        current, user_id=DEMO_USER, ledger=demo.ledger,
                        resolve_hearing_evidence=demo.resolve_hearing_evidence, now=demo.inputs["now"],
                    )
                except packets.pdf_locale.PDFSetupError as exc:
                    return self.reply(503, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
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
                    demo.propose(command, lang=fields.get("lang", ["en"])[0])
                elif command in ("approve-reminder", "approve-checklist", "reject-reminder"):
                    choice, kind = command.split("-", 1)
                    action_id = demo.actions.get(kind)
                    if not action_id or fields["action"][0] != action_id:
                        return self.reply(409, b"The preview changed. Return to the demo and review the new action.")
                    plan_hash = fields["hash"][0]
                    action = demo.action(kind)
                    if not (choice == "reject" and action["status"] == "rejected" and action["plan_hash"] == plan_hash):
                        demo.ledger.decide(action_id, choice, plan_hash=plan_hash, user_id=DEMO_USER)
                elif command == "undo-reminder":
                    current = demo.actions.get("reminder")
                    if not current or fields["action"][0] != current:
                        return self.reply(409, b"The reminder changed. Return to the demo and review it.")
                    if demo.action("reminder")["status"] != "undone":
                        demo.ledger.undo(current, user_id=DEMO_USER)
                else:
                    return self.reply(400, b"Unknown demo action.")
            except packets.pdf_locale.PDFSetupError as exc:
                return self.reply(503, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            except TimeoutError:
                return self.reply(409, b"The approval expired. Return to the demo and propose the action again.")
            except (KeyError, PermissionError, ValueError):
                return self.reply(400, b"This action could not be completed. Return to the demo and try again.")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Loopback port (default: choose a free port).")
    args = parser.parse_args()
    with closing(SQLiteLedger()) as ledger:
        with HTTPServer(("127.0.0.1", args.port), handler_for(Demo(ledger))) as server:
            print(f"Open http://127.0.0.1:{server.server_port}/", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
