"""Hermetic coverage for the mail radar gate: it fails closed, the Sent check and the ledger candidates are
deterministic, and the context handed to the agent carries headers, ids, sent status and candidate keys only.

No network, no himalaya and no real Hermes home: himalaya is a fake, state lives in a temp dir.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import runpy
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
sys.path.insert(0, str(RUNTIME))
sys.path.insert(0, str(ROOT))

import ea_mail_gate  # noqa: E402
import ea_radar_gate  # noqa: E402
import phconf  # noqa: E402
import radar_context  # noqa: E402

SECRET = "PRIVATE BODY TEXT 7731"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def stamp(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="minutes")


def mail(**over) -> dict:
    return {"account": "work", "folder": "INBOX", "id": "41", "date": stamp(60), "from": "alex@acme.example",
            "subject": "Pricing questions", **over}


def sent(minutes_ago: float, to: object = "alex@acme.example", subject="Re: Pricing questions") -> dict:
    """A himalaya envelope of mail the owner sent. A plain address becomes himalaya's {name, addr} object."""
    if isinstance(to, str) and re.fullmatch(r"\S+@\S+", to):
        to = {"name": "", "addr": to}
    return {"id": "9", "subject": subject, "from": {"name": "Sam", "addr": "sam@home.example"},
            "to": to, "date": stamp(minutes_ago).replace("T", " ")}


class FakeHimalaya:
    """himalaya for radar_context: folder list and envelope list only. Every call is recorded."""

    def __init__(self, folders=("INBOX", "[Gmail]/Sent Mail"), rows=None, fail=None):
        self.folders, self.rows, self.fail, self.calls = list(folders), rows or [], fail, []

    def __call__(self, args, timeout=25):
        self.calls.append(list(args))
        if self.fail and self.fail in args:
            raise RuntimeError("himalaya failed")
        if args[:2] == ["folder", "list"]:
            return json.dumps([{"name": n, "desc": "\\HasNoChildren"} for n in self.folders])
        if args[:2] == ["envelope", "list"]:
            return json.dumps(self.rows)
        raise AssertionError(f"unexpected himalaya call: {args}")


class RadarCase(unittest.TestCase):
    cfg: dict = {}

    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        home = self.tmp / "profiles" / "example"
        self.state = self.tmp / "state"
        config = {"owner": {"name": "Sam", "work_emails": ["Sam@Work.example"], "personal_emails": ["sam@home.example"]},
                  "timezone": "Europe/Helsinki", "mail": {"himalaya_accounts": ["work", "home"]},
                  "features": {"mail_radar": True}, **self.cfg}
        path = self.tmp / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, HERMES_HOME=str(home)))
        self.enterContext(patch.object(phconf, "config_path", return_value=path))
        self.enterContext(patch.object(phconf, "state_dir",
                                       side_effect=lambda: self.state.mkdir(mode=0o700, exist_ok=True) or self.state))
        self.enterContext(patch.object(phconf, "CFG", phconf.load()))
        self.enterContext(patch.object(phconf, "hermes_home", return_value=home))

    def run_log(self) -> list[dict]:
        try:
            return [json.loads(line) for line in (self.state / "run_log.jsonl").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def write_state(self, name: str, data) -> None:
        self.state.mkdir(mode=0o700, exist_ok=True)
        (self.state / name).write_text(json.dumps(data), encoding="utf-8")


# --------------------------------------------------------------------------- the Sent check

class SentCheck(RadarCase):
    def test_answered_by_address_when_a_sent_row_is_newer(self):
        rows = [sent(30, subject="Something else entirely")]
        self.assertEqual(radar_context.sent_status(mail(), rows), "answered")

    def test_answered_by_subject_when_the_reply_went_to_someone_else(self):
        rows = [sent(30, to="boss@home.example", subject="RE: Pricing   questions")]
        self.assertEqual(radar_context.sent_status(mail(), rows), "answered")

    def test_reply_prefixes_in_any_language_and_depth_are_stripped(self):
        for prefix in ("Re: ", "RE: Fwd: ", "Aw: ", "SV: ", "Rv: Re: ", "FW: Re[2]: "):
            with self.subTest(prefix=prefix):
                self.assertEqual(radar_context.normalize_subject(prefix + "Pricing questions"), "pricing questions")
        rows = [sent(30, to="boss@home.example", subject="Aw: Pricing questions")]
        self.assertEqual(radar_context.sent_status(mail(), rows), "answered")

    def test_every_reply_prefix_counts_for_a_subject_match(self):
        for tag in ("Re", "RE", "Aw", "SV", "vs", "R", "Re[2]"):
            with self.subTest(tag=tag):
                rows = [sent(30, to="boss@home.example", subject=f"{tag}: Pricing questions")]
                self.assertEqual(radar_context.sent_status(mail(), rows), "answered")

    def test_a_forward_never_counts_as_an_answer(self):
        for subject in ("Fwd: Pricing questions", "FW: Pricing questions", "WG: Pricing questions", "TR: Pricing questions",
                        "Rv: Pricing questions", "Re: Fwd: Pricing questions", "Fwd: Re: Pricing questions"):
            with self.subTest(subject=subject):
                rows = [sent(30, to="boss@home.example", subject=subject)]
                self.assertEqual(radar_context.sent_status(mail(), rows), "none")

    def test_the_same_subject_that_is_not_a_reply_is_only_a_maybe(self):
        for inbound in ("Pricing questions", "Hello"):
            with self.subTest(inbound=inbound):
                rows = [sent(30, to="boss@home.example", subject=inbound)]   # a fresh mail, not to the sender
                self.assertEqual(radar_context.sent_status(mail(subject=inbound), rows), "maybe")

    def test_answered_beats_maybe_and_the_newest_row_of_a_kind_is_reported(self):
        rows = [sent(10, to="boss@home.example", subject="Pricing questions"),
                sent(40, to="boss@home.example", subject="Re: Pricing questions"),
                sent(20, to="boss@home.example", subject="Re: Pricing questions")]
        self.assertEqual(radar_context.find_reply(mail(), rows), ("answered", rows[2]))
        self.assertEqual(radar_context.find_reply(mail(), rows[:1]), ("maybe", rows[0]))
        self.assertEqual(radar_context.find_reply(mail(), []), ("none", None))

    def test_a_maybe_is_reported_with_the_date_of_the_sent_mail(self):
        rows = [sent(30, to="boss@home.example", subject="Pricing questions")]
        out = radar_context.enrich([mail()], himalaya=FakeHimalaya(rows=rows), search=lambda who, terms, **kw: {"ledger": []})
        self.assertEqual((out[0]["sent"], out[0]["sent_at"]), ("maybe", rows[0]["date"]))

    def test_a_sent_row_older_than_the_mail_does_not_answer_it(self):
        rows = [sent(120)]   # sent two hours ago, the mail arrived one hour ago
        self.assertEqual(radar_context.sent_status(mail(), rows), "none")

    def test_another_person_and_another_subject_is_not_an_answer(self):
        rows = [sent(30, to="boss@home.example", subject="Lunch on Friday")]
        self.assertEqual(radar_context.sent_status(mail(), rows), "none")

    def test_an_empty_subject_never_matches_an_empty_subject(self):
        rows = [sent(30, to="boss@home.example", subject="Re: ")]
        self.assertEqual(radar_context.sent_status(mail(subject=""), rows), "none")

    def test_the_to_header_may_be_one_object_a_list_or_a_string(self):
        for to in ({"name": "Alex", "addr": "ALEX@acme.example"},
                   [{"name": "Zed", "addr": "zed@x.example"}, {"name": "Alex", "addr": "alex@acme.example"}],
                   "Alex <alex@acme.example>, zed@x.example"):
            with self.subTest(to=to):
                self.assertEqual(radar_context.sent_status(mail(), [sent(30, to=to, subject="unrelated")]), "answered")

    def test_unreadable_when_the_sent_folder_could_not_be_read_or_the_date_is_unknown(self):
        self.assertEqual(radar_context.sent_status(mail(), None), "unreadable")
        self.assertEqual(radar_context.sent_status(mail(date="not a date"), [sent(30)]), "unreadable")
        self.assertEqual(radar_context.sent_status(mail(), []), "none")   # read fine, nothing sent

    def test_owner_mail_is_not_waiting_for_an_answer(self):
        for sender in ("sam@work.example", "SAM@home.example"):
            self.assertEqual(radar_context.sent_status(mail(**{"from": sender}), None), "none")

    def test_gmail_sent_folder(self):
        run = FakeHimalaya(folders=("INBOX", "[Gmail]/All Mail", "[Gmail]/Sent Mail"), rows=[sent(30)])
        rows = radar_context.sent_rows("work", run)
        self.assertEqual(len(rows or []), 1)
        self.assertEqual(run.calls[-1][:6], ["envelope", "list", "-a", "work", "-f", "[Gmail]/Sent Mail"])

    def test_icloud_sent_folder(self):
        run = FakeHimalaya(folders=("INBOX", "Drafts", "Sent Messages", "Deleted Messages"), rows=[sent(30)])
        radar_context.sent_rows("home", run)
        self.assertEqual(run.calls[-1][:6], ["envelope", "list", "-a", "home", "-f", "Sent Messages"])

    def test_no_known_sent_folder_or_a_failing_server_is_unreadable_not_unanswered(self):
        self.assertIsNone(radar_context.sent_rows("work", FakeHimalaya(folders=("INBOX", "Archive"))))
        self.assertIsNone(radar_context.sent_rows("work", FakeHimalaya(fail="folder")))
        self.assertIsNone(radar_context.sent_rows("work", FakeHimalaya(fail="envelope")))

        def garbage(args, timeout=25):
            return "not json"
        self.assertIsNone(radar_context.sent_rows("work", garbage))

    def test_an_account_the_desk_was_not_given_is_never_read(self):
        run = FakeHimalaya()
        self.assertIsNone(radar_context.sent_rows("someone-elses", run))
        self.assertEqual(run.calls, [])

    def test_only_headers_are_read_and_the_sent_folder_once_per_account(self):
        run = FakeHimalaya(rows=[sent(30)])
        out = radar_context.enrich([mail(id="1"), mail(id="2", subject="Other"), mail(id="3", account="elsewhere")],
                                   himalaya=run, search=lambda who, terms, **kw: {"ledger": []})
        self.assertEqual([m["sent"] for m in out], ["answered", "answered", "unreadable"])
        self.assertTrue(all(call[:2] in (["folder", "list"], ["envelope", "list"]) for call in run.calls))
        self.assertFalse(any("message" in call or "read" in call for call in run.calls))
        self.assertEqual(len(run.calls), 2)   # one folder list and one envelope list for "work"; "elsewhere" is never read
        self.assertEqual(out[0]["sent_at"], sent(30)["date"])
        self.assertNotIn("sent_at", out[2])


# --------------------------------------------------------------------------- ledger candidates

class Candidates(RadarCase):
    def ledgers(self):
        self.write_state("promises.json", {
            "acme-pricing": {"to": "Alex Rowe (Acme)", "what": "send the pricing questions", "status": "open",
                             "source": SECRET},
            "acme-contract": {"to": "Alex Rowe (Acme)", "what": "contract draft", "status": "open"},
            "BAD KEY": {"to": "Alex Rowe (Acme)", "what": "bad key shape"},
            "other-matter": {"to": "Dana", "what": "something about gardens"}})
        self.write_state("goals.json", {"goals": [{"key": "acme-pilot", "title": "Pilot with Acme pricing", "status": "open"}]})

    def test_candidates_are_keys_and_sources_only_ranked_by_how_much_they_match(self):
        self.ledgers()
        out = radar_context.candidates(mail())
        keys = [c["key"] for c in out]
        self.assertEqual(keys[0], "acme-pricing")          # sender organisation and a subject word both match
        self.assertEqual(set(keys), {"acme-pricing", "acme-contract", "acme-pilot"})
        self.assertNotIn("other-matter", keys)
        self.assertNotIn("BAD KEY", keys)                  # not a well formed key: never handed to the agent
        self.assertTrue(all(set(c) == {"key", "source"} for c in out))
        self.assertNotIn(SECRET, json.dumps(out))          # ledger text and sources stay out of the context

    def test_at_most_five_candidates(self):
        self.write_state("promises.json", {f"acme-{n}-matter": {"to": "Acme", "what": "x"} for n in range(9)})
        self.assertEqual(len(radar_context.candidates(mail())), 5)

    def test_no_ledgers_means_no_candidates(self):
        self.assertEqual(radar_context.candidates(mail()), [])

    def test_a_free_mail_domain_or_a_generic_sender_name_is_not_a_search_word(self):
        self.assertEqual(radar_context.needles(mail(**{"from": "info@gmail.com", "subject": "Re: update"})), [])
        self.assertEqual(radar_context.needles(mail(**{"from": "alex.rowe@gmail.com", "subject": ""})), ["alex", "rowe"])
        self.assertEqual(radar_context.needles(mail(**{"from": "billing@acme.example", "subject": "Invoice for November"})),
                         ["acme", "november"])

    # --- the misses that raised the same matter twice -----------------------------------------------------------

    FABRIKAM = {"from": "fabrikam.vip.invoices@fabrikamglobal.example", "subject": "Statement 4410023 for your subscription"}
    TUVA = {"from": "dana@vendor.example", "subject": "Re: WDGT pilot plan with TUVA"}

    def desk(self):
        """What the desk already knows: a subscription renewal, a partner lead, and rows that share only ordinary words.
        WDGT is the owner's own company, so it sits in many rows."""
        self.write_state("promises.json", {
            "renew-fabrikam-subscription": {"to": "Fabrikam", "what": "Renew the Fabrikam subscription for the WDGT team",
                                            "status": "open"},
            "tuva-partner-lead": {"to": "Dana", "what": "intro call about the partner pilot", "status": "open"},
            "accountant-statements": {"to": "Pat", "what": "Statement review with the accountant", "status": "open"},
            "streaming-subscription": {"to": "Mia", "what": "cancel the streaming subscription", "status": "open"},
            "garden-plans": {"to": "Mia", "what": "plans for the garden", "status": "open"},
            "wdgt-launch-plan": {"to": "Team", "what": "WDGT launch plan", "status": "open"},
            "wdgt-hiring": {"to": "Team", "what": "WDGT hiring", "status": "open"},
            "wdgt-board-deck": {"to": "Team", "what": "WDGT board deck", "status": "open"},
            "acme-pricing": {"to": "Acme", "what": "send the pricing proposal to the board", "status": "open"}})

    def keys(self, **sender):
        return [c["key"] for c in radar_context.candidates(mail(**sender))]

    def test_a_brand_stem_with_affixes_stripped_finds_the_fabrikam_matter(self):
        self.desk()
        self.assertEqual(radar_context.needles(mail(**self.FABRIKAM)), ["fabrikam", "fabrikamglobal", "4410023", "subscription"])
        # not the row that only says statement, not the one that only shares the word subscription
        self.assertEqual(self.keys(**self.FABRIKAM), ["renew-fabrikam-subscription"])

    def test_a_four_letter_acronym_in_the_subject_finds_the_tuva_matter(self):
        self.desk()
        self.assertEqual(radar_context.needles(mail(**self.TUVA)), ["vendor", "dana", "wdgt", "tuva", "pilot"])
        found = self.keys(**self.TUVA)
        self.assertEqual(found[0], "tuva-partner-lead")   # WDGT is the owner's own company: in many rows, so it counts for less
        self.assertNotIn("renew-fabrikam-subscription", found[:1])

    def test_a_long_digit_run_in_the_subject_finds_the_matter_it_names(self):
        self.write_state("goals.json", {"goals": [{"key": "close-account-7731205", "title": "Close account 7731205"}]})
        self.assertEqual(self.keys(**{"from": "ap@other.example", "subject": "Statement for 7731205"}),
                         ["close-account-7731205"])
        found = radar_context.needles(mail(subject="Order 2026 shipped, ref 12345 and 123456789"))
        self.assertEqual([w for w in found if w.isdigit()], ["12345", "123456789"])   # a year is not an identifier

    def test_an_unrelated_sender_produces_no_false_candidates(self):
        self.desk()
        for sender, subject in (("orders@shop.example", "Your order has shipped"),
                                ("noreply@utility.example", "Account update for November"),
                                ("someone@unrelated.example", "Re: Fwd: THE NEW YEAR"),
                                ("hello@unrelated.example", "Your statement is attached"),
                                ("news@elsewhere.example", "Weekend plans")):
            with self.subTest(subject=subject):
                self.assertEqual(self.keys(**{"from": sender, "subject": subject}), [])

    def test_one_shared_ordinary_word_is_a_coincidence_two_are_not(self):
        self.desk()
        self.assertEqual(self.keys(**{"from": "x@unrelated.example", "subject": "Pricing roadmap"}), [])
        self.assertEqual(self.keys(**{"from": "x@unrelated.example", "subject": "Pricing proposal"}), ["acme-pricing"])

    def test_caps_words_and_codes_in_the_subject(self):
        subject = "RE: Fwd: THE NEW AWS bill B2B INV-20481 Q4 URGENT ok"
        self.assertEqual(radar_context._identifiers(subject), ["aws", "b2b", "inv", "20481"])
        self.assertEqual(radar_context._identifiers("Meeting about FREE SALE FYI ASAP"), [])

    def test_company_affixes_are_stripped_in_the_domain_but_the_domain_is_kept_too(self):
        cases = {"x@fabrikamglobal.example": ["fabrikam", "fabrikamglobal"], "x@acmehq.example": ["acme", "acmehq"],
                 "x@acme-labs.co.example": ["acme", "acme-labs"], "x@acmeinc.example": ["acme", "acmeinc"],
                 "x@notifications.acme.example": ["acme"], "x@coinfarm.example": ["coinfarm"],   # "co" is no prefix
                 "x@mail.vendor.example": ["vendor"], "x@gmail.com": []}
        for sender, want in cases.items():
            with self.subTest(sender):
                self.assertEqual(radar_context.needles(mail(**{"from": sender, "subject": ""})), want)

    def test_sender_name_words_of_three_letters_count_but_generic_ones_do_not(self):
        for sender, want in (("ana.li@gmail.com", ["ana"]), ("northwind.vip.billing@gmail.com", ["northwind"]),
                             ("no-reply@gmail.com", []), ("donotreply@gmail.com", []), ("news@gmail.com", [])):
            with self.subTest(sender):
                self.assertEqual(radar_context.needles(mail(**{"from": sender, "subject": ""})), want)

    def test_the_owners_own_domain_is_not_a_company(self):
        self.assertEqual(radar_context.needles(mail(**{"from": "ana@work.example", "subject": ""})), ["ana"])

    def test_needles_are_capped_and_the_sender_comes_first(self):
        found = radar_context.needles(mail(**{"from": "billing@fabrikamglobal.example",
                                              "subject": "AWS B2B INV 11111 22222 33333 alpha1 mailing bravo charlie delta"}))
        self.assertEqual(len(found), radar_context.MAX_NEEDLES)
        self.assertEqual(found[:2], ["fabrikam", "fabrikamglobal"])

    def test_rows_with_the_senders_brand_rank_first_then_identifiers(self):
        self.write_state("promises.json", {
            "wire-4410023": {"what": "wire for statement 4410023"},
            "pricing-questions-draft": {"what": "pricing questions"},
            "fabrikam-renewal": {"to": "Fabrikam", "what": "renewal"},
            "fabrikam-statement-4410023": {"to": "Fabrikam", "what": "statement 4410023 payment"}})
        self.assertEqual(self.keys(**self.FABRIKAM), ["fabrikam-statement-4410023", "fabrikam-renewal", "wire-4410023"])

    def test_a_broad_needle_neither_starves_the_right_row_nor_competes_with_decisions(self):
        rows = {f"acme-matter-{n}": {"to": "Acme", "what": "x"} for n in range(12)}
        rows["acme-tuva-lead"] = {"to": "Acme", "what": "TUVA lead"}   # listed last: a shared cap of 8 would lose it
        self.write_state("promises.json", rows)
        (self.state / "DECISIONS.md").write_text("\n".join(f"decided about acme {n}" for n in range(20)), encoding="utf-8")
        out = self.keys(**{"from": "x@acme.example", "subject": "TUVA"})
        self.assertEqual(out[0], "acme-tuva-lead")
        self.assertEqual(len(out), radar_context.MAX_CANDIDATES)

    def test_ledger_search_options_keep_the_default_behaviour(self):
        import ea_resolve
        (self.state).mkdir(parents=True, exist_ok=True)
        (self.state / "DECISIONS.md").write_text("decided about acme 1\ndecided about acme 2\n", encoding="utf-8")
        self.write_state("promises.json", {f"acme-{n}": {"to": "Acme"} for n in range(12)})
        both = ea_resolve.search_ledgers("acme", [])
        self.assertEqual((len(both["decisions"]), len(both["ledger"])), (2, 6))   # 8 rows in all, as before
        rows = ea_resolve.search_ledgers("acme", [], with_decisions=False, limit=50)
        self.assertEqual((rows["decisions"], len(rows["ledger"])), ([], 12))
        self.assertEqual(len(ea_resolve.search_ledgers("acme", [], with_decisions=False, limit=3)["ledger"]), 3)

    def test_nothing_to_search_for_makes_no_search(self):
        def never(who, terms, **kw):
            raise AssertionError("searched")
        self.assertEqual(radar_context.candidates(mail(**{"from": "info@gmail.com", "subject": "hi"}), search=never), [])

    def test_a_failing_ledger_search_costs_the_candidates_not_the_mail(self):
        def broken(who, terms, **kw):
            raise OSError("disk")
        out = radar_context.enrich([mail()], himalaya=FakeHimalaya(rows=[]), search=broken)
        self.assertEqual(out[0]["candidates"], [])
        self.assertEqual(out[0]["sent"], "none")


class ContextCarriesNoPreview(RadarCase):
    def test_only_headers_ids_sent_status_and_candidate_keys_survive(self):
        dirty = mail(snippet=SECRET, preview=SECRET, body=SECRET, text=SECRET, injection_suspected=True,
                     injection_probability=0.93, html=SECRET)
        out = radar_context.enrich([dirty], himalaya=FakeHimalaya(rows=[]), search=lambda who, terms, **kw: {"ledger": []})
        self.assertEqual(set(out[0]), {"account", "folder", "id", "date", "from", "subject", "injection_suspected",
                                       "injection_probability", "sent", "candidates"})
        self.assertNotIn(SECRET, json.dumps(out))
        self.assertEqual(radar_context.headers_only(dirty).keys() & {"snippet", "preview", "body", "text", "html"}, set())

    def test_the_agent_prompt_never_asks_for_or_receives_a_preview(self):
        prompt = (ROOT / "prompts" / "mail_radar.md").read_text(encoding="utf-8")
        self.assertIn("There is no body preview", prompt)
        self.assertNotIn('"preview"', prompt)
        self.assertNotIn("snippet", prompt)


# --------------------------------------------------------------------------- the gate

def completed(stdout: str | None = "", code=0):
    return subprocess.CompletedProcess(["gate"], code, stdout or "", "")


class RadarGate(RadarCase):
    def run_gate(self, gate_stdout=None, *, raises=None, fake=None):
        def fake_run(argv, **kwargs):
            if raises:
                raise raises
            return completed(gate_stdout)
        out = io.StringIO()
        with patch.object(ea_radar_gate.subprocess, "run", side_effect=fake_run), \
                patch.object(radar_context, "_himalaya", fake or FakeHimalaya(rows=[])), \
                redirect_stdout(out):
            code = ea_radar_gate.main()
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)          # one JSON line, last and only
        return json.loads(lines[-1])

    def pending(self, n=1):
        self.write_state("x", {})
        (self.state / "pending_queue.jsonl").write_text("\n".join(json.dumps({"key": f"p{i}"}) for i in range(n)) + "\n")

    def test_nothing_new_is_the_exact_old_silent_line(self):
        out = io.StringIO()
        with patch.object(ea_radar_gate.subprocess, "run", return_value=completed('{"wakeAgent": false}\n')), redirect_stdout(out):
            ea_radar_gate.main()
        self.assertEqual(out.getvalue(), '{"wakeAgent": false}\n')
        self.assertEqual(self.run_log(), [])
        self.assertFalse((self.state / "tmp").exists())

    def test_a_broken_mail_gate_is_logged_and_never_wakes_the_agent(self):
        broken = {
            "empty output": dict(gate_stdout=""),
            "blank lines": dict(gate_stdout="\n\n"),
            "not json": dict(gate_stdout="Traceback (most recent call last):"),
            "not an object": dict(gate_stdout="[1, 2]"),
            "no wakeAgent": dict(gate_stdout='{"context": {"new_mail": 3}}'),
            "wakeAgent not a bool": dict(gate_stdout='{"wakeAgent": "yes"}'),
            "timeout": dict(raises=subprocess.TimeoutExpired("gate", 240)),
            "cannot start": dict(raises=OSError("no python")),
        }
        for name, kwargs in broken.items():
            with self.subTest(name):
                before = len(self.run_log())
                self.assertEqual(self.run_gate(**kwargs), {"wakeAgent": False})
                row = self.run_log()[-1]
                self.assertEqual(len(self.run_log()), before + 1)
                self.assertEqual(row["job"], "radar-gate")
                self.assertTrue(row["gate_error"])
                self.assertTrue(row["at"])

    def test_pending_items_still_wake_the_agent_even_when_the_mail_gate_is_broken(self):
        self.pending(2)
        out = self.run_gate(gate_stdout="")
        self.assertIs(out["wakeAgent"], True)
        self.assertEqual(out["context"]["mail"], {"new_mail": 0})
        self.assertEqual(out["context"]["pending"], 2)
        self.assertEqual(len([r for r in self.run_log() if "gate_error" in r]), 1)

    def test_pending_items_wake_when_there_is_no_mail(self):
        self.pending(1)
        out = self.run_gate(gate_stdout='{"wakeAgent": false}')
        self.assertEqual((out["wakeAgent"], out["context"]["mail"], out["context"]["pending"]), (True, {"new_mail": 0}, 1))
        self.assertEqual(self.run_log(), [])

    def test_an_unreadable_pending_queue_is_logged_and_counts_as_empty(self):
        self.write_state("x", {})
        (self.state / "pending_queue.jsonl").write_bytes(b"\xff\xfe\x00bad")
        self.assertEqual(self.run_gate(gate_stdout='{"wakeAgent": false}'), {"wakeAgent": False})
        self.assertIn("pending queue unreadable", self.run_log()[-1]["gate_error"])

    def test_any_exception_prints_the_quiet_gate_and_exits_zero(self):
        out = io.StringIO()
        with patch.object(phconf, "state_dir", side_effect=RuntimeError("boom")), redirect_stdout(out), \
                patch.object(subprocess, "run", return_value=completed('{"wakeAgent": false}')):
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(RUNTIME / "ea_radar_gate.py"), run_name="__main__")
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(out.getvalue(), '{"wakeAgent": false}\n')

    def test_the_script_run_for_real_without_mail_exits_zero_and_stays_quiet(self):
        """End to end through a real child process: no accounts configured, no himalaya needed."""
        env = {**os.environ, "HERMES_HOME": str(self.tmp / "profiles" / "example")}
        data = self.tmp / "profiles" / "example" / "plugin-data" / "proactive-hermes"
        data.mkdir(parents=True)
        (data / "config.json").write_text(json.dumps({"timezone": "UTC", "mail": {"himalaya_accounts": []}}))
        proc = subprocess.run([sys.executable, str(RUNTIME / "ea_radar_gate.py")], capture_output=True, text=True,
                              env=env, timeout=120)
        self.assertEqual((proc.returncode, proc.stdout.strip().splitlines()[-1]), (0, '{"wakeAgent": false}'))

    def test_new_mail_wakes_with_headers_ids_sent_status_and_candidate_keys_and_no_preview(self):
        self.write_state("promises.json", {"acme-pricing": {"to": "Acme", "what": "pricing questions", "source": SECRET}})
        gate = {"wakeAgent": True, "context": {
            "new_mail": 2, "oldest": stamp(90), "newest": stamp(60),
            "messages": [mail(snippet=SECRET, preview=SECRET, body=SECRET),
                         mail(id="42", **{"from": "news@elsewhere.example"}, subject="Weekend plans", date=stamp(90))]}}
        fake = FakeHimalaya(rows=[sent(30)])
        out = self.run_gate(gate_stdout=json.dumps(gate), fake=fake)
        self.assertIs(out["wakeAgent"], True)
        mail_ctx = out["context"]["mail"]
        self.assertEqual((mail_ctx["new_mail"], mail_ctx["oldest"], mail_ctx["newest"]), (2, stamp(90), stamp(60)))
        first, second = mail_ctx["messages"]
        self.assertEqual((first["id"], first["from"], first["subject"], first["sent"]), ("41", "alex@acme.example",
                                                                                       "Pricing questions", "answered"))
        self.assertEqual(first["candidates"], [{"key": "acme-pricing", "source": "promises"}])
        self.assertEqual((second["sent"], second["candidates"]), ("none", []))
        self.assertNotIn(SECRET, json.dumps(out))
        for message in mail_ctx["messages"]:
            self.assertFalse(set(message) - set(radar_context.HEADER_FIELDS) - {"sent", "sent_at", "candidates"})
        self.assertEqual(out["context"]["pending"], 0)

    def test_a_failing_enrichment_still_wakes_with_headers_only(self):
        gate = {"wakeAgent": True, "context": {"new_mail": 1, "messages": [mail(snippet=SECRET)]}}
        with patch.object(radar_context, "enrich", side_effect=ValueError("boom")):
            out = self.run_gate(gate_stdout=json.dumps(gate))
        self.assertIs(out["wakeAgent"], True)
        self.assertEqual(out["context"]["mail"]["messages"], [radar_context.headers_only(mail())])
        self.assertNotIn(SECRET, json.dumps(out))
        self.assertIn("radar context", self.run_log()[-1]["gate_error"])

    def test_an_unreadable_sent_folder_is_reported_as_unreadable(self):
        gate = {"wakeAgent": True, "context": {"new_mail": 1, "messages": [mail()]}}
        out = self.run_gate(gate_stdout=json.dumps(gate), fake=FakeHimalaya(fail="folder"))
        self.assertEqual(out["context"]["mail"]["messages"][0]["sent"], "unreadable")

    def test_every_run_gets_a_new_items_file_path_and_old_ones_are_removed(self):
        gate = '{"wakeAgent": true, "context": {"new_mail": 0, "messages": []}}'
        tmp = self.state / "tmp"
        tmp.mkdir(parents=True)
        old, recent = tmp / "items_radar_20260101-000000.json", tmp / "items_radar_20260129-000000.json"
        other = tmp / "resolution_acme.json"
        for f in (old, recent, other):
            f.write_text("[]")
        week_old = time.time() - 10 * 86400
        os.utime(old, (week_old, week_old))
        os.utime(other, (week_old, week_old))
        path = Path(self.run_gate(gate_stdout=gate)["context"]["items_file"])
        self.assertEqual(path.parent, tmp)
        self.assertRegex(path.name, r"^items_radar_\d{8}-\d{6}-[0-9a-f]{4}\.json$")
        self.assertFalse(path.exists())            # the agent creates it: it must not exist yet
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists() and other.exists())   # only old radar items files go
        with patch.object(ea_radar_gate, "datetime") as clock, \
                patch.object(ea_radar_gate.secrets, "token_hex", side_effect=["ab12", "cd34"]):
            clock.now.return_value = datetime(2026, 12, 1, 8, 15, 30, tzinfo=ZoneInfo("Europe/Helsinki"))
            first, second = ea_radar_gate.items_file(), ea_radar_gate.items_file()   # same second: still two paths
        self.assertTrue(first.endswith("items_radar_20261201-081530-ab12.json"))
        self.assertTrue(second.endswith("items_radar_20261201-081530-cd34.json"))


# --------------------------------------------------------------------------- the mail gate behind it

class MailGateFailsClosed(RadarCase):
    cfg = {"mail": {"himalaya_accounts": ["work", {"account": "home", "folders": ["INBOX", "Spam"]}]}}

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(ea_mail_gate, "STATE", self.state / "email_cursor.json"))
        self.enterContext(patch.object(ea_mail_gate, "triage_fresh_mail", side_effect=lambda m: (m, {"used": False})))

    def envelope(self, id_, minutes_ago=5, sender="alex@acme.example", subject="Pricing questions"):
        when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        return {"id": id_, "subject": subject, "from": {"addr": sender, "name": ""}, "date": when.isoformat()}

    def serve(self, rows_by_folder: dict, failing=()):
        def himalaya(args, timeout=25):
            folder = args[args.index("-f") + 1]
            if (args[args.index("-a") + 1], folder) in failing:
                raise RuntimeError("down")
            return json.dumps(rows_by_folder.get(folder, []))
        return patch.object(ea_mail_gate, "himalaya", himalaya)

    def gate(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(ea_mail_gate.main(), 0)
        return json.loads(out.getvalue().splitlines()[-1])

    def test_unreadable_folders_alone_never_wake_the_agent_and_are_logged(self):
        with self.serve({}, failing={("work", "INBOX"), ("home", "Spam")}):
            out = self.gate()
        self.assertIs(out["wakeAgent"], False)
        self.assertEqual(out["gaps"], ["work:INBOX", "home:Spam"])
        row = self.run_log()[-1]
        self.assertEqual((row["job"], row["gaps"]), ("radar-gate", ["work:INBOX", "home:Spam"]))

    def test_every_run_stamps_checked_at_even_when_nothing_could_be_read(self):
        with self.serve({}, failing={("work", "INBOX"), ("home", "INBOX"), ("home", "Spam")}):
            self.gate()
        cursor = json.loads((self.state / "email_cursor.json").read_text())
        stamped = datetime.fromisoformat(cursor["checked_at"])
        self.assertLess(abs((datetime.now(timezone.utc) - stamped).total_seconds()), 120)
        # a failed account keeps its old last_seen (26h back on a first run), so health can tell it from checked_at
        self.assertGreater((stamped - datetime.fromisoformat(cursor["accounts"]["work"]["last_seen"])).total_seconds(), 25 * 3600)

    def test_the_cursor_is_held_for_an_account_that_failed(self):
        self.write_state("email_cursor.json", {"accounts": {"work": {"last_seen": stamp(300)}}})
        with self.serve({}, failing={("work", "INBOX")}):
            self.gate()
        cursor = json.loads((self.state / "email_cursor.json").read_text())["accounts"]
        self.assertEqual(cursor["work"]["last_seen"], stamp(300))      # held: health sees it go stale
        self.assertNotEqual(cursor["home"]["last_seen"], stamp(300))   # read fine: moved

    def test_fresh_mail_still_wakes_even_when_another_folder_failed(self):
        with self.serve({"INBOX": [self.envelope("7")]}, failing={("home", "Spam")}):
            out = self.gate()
        self.assertIs(out["wakeAgent"], True)
        self.assertEqual(out["context"]["gate_gaps"], ["home:Spam"])
        self.assertEqual(out["context"]["messages"][0]["from"], "alex@acme.example")

    def test_mail_triaged_as_noise_with_a_failed_folder_stays_quiet_and_does_not_crash(self):
        with self.serve({"INBOX": [self.envelope("7")]}, failing={("home", "Spam")}), \
                patch.object(ea_mail_gate, "triage_fresh_mail", return_value=([], {"used": True, "dropped": 1})):
            out = self.gate()
        self.assertEqual((out["wakeAgent"], out["gaps"]), (False, ["home:Spam"]))
        self.assertIn("triaged as noise", self.run_log()[-1]["note"])

    def test_nothing_new_and_no_gaps_is_the_plain_quiet_line(self):
        with self.serve({}):
            out = io.StringIO()
            with redirect_stdout(out):
                ea_mail_gate.main()
        self.assertEqual(out.getvalue(), '{"wakeAgent": false}\n')
        self.assertEqual(self.run_log(), [])

    def paged(self, folder_rows: list[dict]):
        """A folder served newest first, SCAN_LIMIT per page, like himalaya's -s/-p."""
        def himalaya(args, timeout=25):
            if args[args.index("-f") + 1] != "INBOX" or args[args.index("-a") + 1] != "work":
                return "[]"
            page = int(args[args.index("-p") + 1]) if "-p" in args else 1
            size = ea_mail_gate.SCAN_LIMIT
            return json.dumps(folder_rows[(page - 1) * size: page * size])
        return patch.object(ea_mail_gate, "himalaya", himalaya)

    def test_more_new_mail_than_one_page_between_two_runs_is_all_read(self):
        """61 arrivals after the floor: one page dropped the oldest for good once the floor moved past it."""
        self.write_state("email_cursor.json", {"accounts": {"work": {"last_seen": stamp(120),
                                                                     "folders": {"INBOX": {"floor_id": "100"}}}}})
        rows = [self.envelope(str(i), minutes_ago=200 - i) for i in range(161, 90, -1)]   # 161..91, newest first
        with self.paged(rows), patch.object(ea_mail_gate, "MAX_REPORT", 100):
            out = self.gate()
        ids = sorted(int(m["id"]) for m in out["context"]["messages"])
        self.assertEqual(ids, list(range(101, 162)))     # all 61 new, the oldest (101) included, none at or below 100
        self.assertEqual(out["context"]["new_mail"], 61)

    def test_a_folder_with_more_new_mail_than_the_page_cap_logs_scan_cap(self):
        rows = [self.envelope(str(i), minutes_ago=1) for i in range(500, 0, -1)]
        with self.paged(rows), patch.object(ea_mail_gate, "MAX_PAGES", 2):
            self.gate()
        self.assertTrue(any("scan cap: work:INBOX" in (r.get("gate_error") or "") for r in self.run_log()))

    def test_body_previews_keep_only_the_host_of_a_link(self):
        raw = "From: shop\nSubject: x\n\nOrder 241445 <https://track.example.com/a/b?c=" + "x" * 500 + "> ready at Store 12"
        with patch.object(ea_mail_gate, "himalaya", return_value=raw):
            text = ea_mail_gate.body_snippet("work", "INBOX", "1", chars=80)
        self.assertEqual(text, "Order 241445 <track.example.com> ready at Store 12")

    def test_a_crash_prints_the_quiet_gate_logs_it_and_exits_zero(self):
        out = io.StringIO()
        broken = {**phconf.CFG, "mail": None}
        with patch.object(phconf, "CFG", broken), redirect_stdout(out):
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(RUNTIME / "ea_mail_gate.py"), run_name="__main__")
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(out.getvalue(), '{"wakeAgent": false}\n')
        self.assertIn("TypeError", self.run_log()[-1]["gate_error"])


# --------------------------------------------------------------------------- health

class HealthCase(RadarCase):
    cfg = {"mail": {"himalaya_accounts": ["work", {"account": "home", "folders": ["INBOX"]}]}}

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("test_ea_health_cursor", RUNTIME / "ea_health.py")
        self.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.health)
        self.clock = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)   # a Monday, 14:00 in Helsinki
        self.enterContext(patch.object(self.health, "now", side_effect=lambda: self.clock))

    def ago(self, hours: float) -> str:
        return (self.clock - timedelta(hours=hours)).isoformat()

    def cursor(self, checked: float | None = 0, **hours_ago):
        """The cursor as the gate leaves it: checked_at, and last_seen per account (hours before the clock)."""
        data = {"accounts": {name: {"last_seen": self.ago(h)} for name, h in hours_ago.items()}}
        if checked is not None:
            data["checked_at"] = self.ago(checked)
        self.write_state("email_cursor.json", data)

    def log_row(self, hours_ago: float, **row):
        with (self.state / "run_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": self.ago(hours_ago), "job": "radar-gate", **row}) + "\n")


class StaleCursorFault(HealthCase):
    def faults(self):
        self.health.check_cursor_accounts()
        return [text for _, text in self.health.faults.values()]

    def test_an_account_the_gate_did_not_read_for_more_than_three_hours_is_a_fault_named_by_index(self):
        self.cursor(work=3.5, home=0)
        self.assertEqual(self.faults(), ["mail radar has not read acct#1 for 3h"])

    def test_the_second_account_is_acct_2_and_no_name_or_address_is_logged(self):
        self.cursor(work=0, home=5)
        (fault,) = self.faults()
        self.assertEqual(fault, "mail radar has not read acct#2 for 3h")
        self.assertNotIn("home", fault)
        self.assertNotIn("work", fault)

    def test_several_stale_accounts_make_one_line_because_fault_keys_drop_digits(self):
        self.cursor(work=4, home=9)
        self.assertEqual(self.faults(), ["mail radar has not read acct#1, acct#2 for 3h"])

    def test_exactly_three_hours_is_still_fine(self):
        self.cursor(work=3, home=1)
        self.assertEqual(self.faults(), [])

    def test_a_gate_that_did_not_run_is_not_a_stale_account_whatever_the_hour_or_the_schedule(self):
        # Workday-only radar, quiet hours, a paused radar: neither checked_at nor last_seen moves, so nothing is stale.
        self.cursor(checked=40, work=40, home=40)
        for clock in (datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc),    # Sunday 03:30 Helsinki
                      datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),    # Monday 14:00
                      datetime(2026, 11, 28, 20, 59, tzinfo=timezone.utc)):  # Saturday 22:59
            with self.subTest(clock=clock.isoformat()):
                self.clock = clock
                self.cursor(checked=40, work=40, home=40)
                self.assertEqual(self.faults(), [])

    def test_a_radar_that_runs_at_night_or_on_a_weekend_is_still_watched(self):
        self.clock = datetime(2026, 11, 29, 1, 30, tzinfo=timezone.utc)   # Sunday 03:30 Helsinki
        self.cursor(work=5, home=0)
        self.assertEqual(self.faults(), ["mail radar has not read acct#1 for 3h"])

    def test_a_radar_that_runs_once_a_day_is_flagged_after_one_failed_run(self):
        self.cursor(work=24, home=0)   # today's run read home and failed work: yesterday's last_seen is 24h behind
        self.assertEqual(self.faults(), ["mail radar has not read acct#1 for 3h"])

    def test_a_cursor_without_checked_at_a_missing_file_or_a_missing_account_is_left_alone(self):
        self.cursor(checked=None, work=40, home=40)   # written before the gate stamped checked_at
        self.assertEqual(self.faults(), [])
        self.cursor(work=0)                           # home not in the cursor yet: the next gate run records it
        self.assertEqual(self.faults(), [])
        (self.state / "email_cursor.json").write_text("{not json")
        self.assertEqual(self.faults(), [])
        (self.state / "email_cursor.json").unlink()
        self.assertEqual(self.faults(), [])

    def test_a_cursor_row_for_an_account_removed_in_setup_is_not_a_fault(self):
        self.cursor(work=0, home=0, old=48)
        self.assertEqual(self.faults(), [])

    def test_the_checks_run_for_the_radar_and_only_with_accounts_for_the_cursor(self):
        def steps_for(features, accounts):
            steps = []
            cfg = {**phconf.CFG, "features": {**phconf.CFG["features"], "mail_radar": features},
                   "mail": {**phconf.CFG["mail"], "himalaya_accounts": accounts}}
            with patch.object(phconf, "CFG", cfg), patch.object(self.health, "load_jobs", return_value=[]), \
                    patch.object(self.health, "check_cursor_accounts", side_effect=lambda: steps.append("accounts")), \
                    patch.object(self.health, "check_gate_errors", side_effect=lambda: steps.append("gate_errors")), \
                    patch.object(self.health, "check_cursor", side_effect=lambda: steps.append("cursor")), \
                    patch.object(self.health, "report", return_value=[]), \
                    patch.object(self.health, "check_jobs"), patch.object(self.health, "check_contract"), \
                    patch.object(self.health, "check_say_outbox"), patch.object(self.health, "check_say_receipts"), \
                    patch.object(self.health, "check_local_delivery"), patch.object(self.health, "check_resolve"):
                self.health.main()
            return steps
        self.assertEqual(steps_for(True, ["work"]), ["cursor", "accounts", "gate_errors"])
        self.assertEqual(steps_for(True, []), ["gate_errors"])    # a Gmail API radar has no himalaya cursor, but a gate
        self.assertEqual(steps_for(False, ["work"]), [])


class GateErrorFault(HealthCase):
    def faults(self):
        self.health.check_gate_errors()
        return [text for _, text in self.health.faults.values()]

    def test_an_error_on_the_last_run_is_a_fault_with_a_count_and_no_error_text(self):
        self.cursor(checked=2, work=2, home=2)
        self.log_row(1, gate_error="RuntimeError: PRIVATE detail from a mail")
        self.assertEqual(self.faults(), ["mail radar gate error on its last run (1 in 24h), see run_log.jsonl"])
        self.assertEqual({cls for cls, _ in self.health.faults.values()}, {"desk"})

    def test_an_error_followed_by_a_clean_run_has_recovered(self):
        self.cursor(checked=0.5, work=0.5, home=0.5)
        self.log_row(1, gate_error="RuntimeError: empty gate output")
        self.assertEqual(self.faults(), [])

    def test_errors_older_than_a_day_do_not_count(self):
        self.cursor(checked=30, work=30, home=30)
        self.log_row(25, gate_error="RuntimeError: x")
        self.assertEqual(self.faults(), [])

    def test_without_a_cursor_stamp_any_recent_error_is_a_fault(self):
        self.log_row(3, gate_error="TimeoutExpired: x")
        self.log_row(2, gate_error="TimeoutExpired: x")
        self.assertEqual(self.faults(), ["mail radar gate error on its last run (2 in 24h), see run_log.jsonl"])

    def test_it_catches_the_errors_that_hold_no_cursor(self):
        # a helper that cannot import, or an unreadable pending queue: the gate still saves its cursor, then logs
        self.cursor(checked=1.01, work=1.01, home=1.01)
        self.log_row(1, gate_error="radar context: ImportError: x")
        self.assertEqual(len(self.faults()), 1)

    def test_other_jobs_other_rows_and_bad_lines_are_ignored(self):
        self.cursor(checked=2, work=2, home=2)
        self.log_row(1, job="health", gate_error="not the radar gate")
        self.log_row(1, gaps=["work:INBOX"], note="gaps are the cursor's business")
        self.log_row(1, gate_error="")
        with (self.state / "run_log.jsonl").open("a") as fh:
            fh.write("{not json\n[]\n" + json.dumps({"job": "radar-gate", "gate_error": "x", "at": "garbage"}) + "\n")
        self.assertEqual(self.faults(), [])

    def test_it_is_printed_once_after_two_hours_and_not_again_for_a_day(self):
        self.cursor(checked=2, work=2, home=2)
        self.log_row(1, gate_error="RuntimeError: x")
        printed = []

        def run_report():
            self.health.faults.clear()
            self.health.check_gate_errors()
            self.health.report(lambda due: printed.extend(text for text, *_ in due.values()))

        run_report()                      # first seen: kept quiet
        self.assertEqual(printed, [])
        self.clock += timedelta(hours=2)  # the next hourly checks, once it has lasted two hours
        self.log_row(0.5, gate_error="RuntimeError: x")
        run_report()
        self.assertEqual(len(printed), 1)
        self.clock += timedelta(hours=5)
        self.log_row(0.5, gate_error="RuntimeError: x")
        run_report()
        self.assertEqual(len(printed), 1)  # re-alerts only after 24h


# --------------------------------------------------------------------------- the job

class RadarJob(unittest.TestCase):
    def render(self, **cfg_over):
        import cli
        import jobs
        cfg = cli.base_config("custom")
        cfg["owner"]["name"] = "Alex"
        cfg["timezone"] = "Europe/Berlin"
        for key, value in cfg_over.items():
            cfg[key].update(value)
        job = next(j for j in jobs.JOBS if j["key"] == "mail_radar")
        return jobs, job, cfg, jobs.prompt_for(job, cfg)

    def test_the_radar_has_its_own_short_prompt_that_never_reads_the_contract(self):
        _, _, _, prompt = self.render()
        source = (ROOT / "prompts" / "mail_radar.md").read_text(encoding="utf-8")
        self.assertEqual(source.count("desk-contract.md"), 0)
        for text in (prompt, source):
            self.assertNotIn("desk-contract", text)
            self.assertNotIn("desk_items.json", text)
            self.assertNotIn("read the desk contract", text.lower())
        self.assertLess(len(prompt), 8000)   # the contract alone is 17 KB

    def test_the_example_in_the_prompt_is_invented(self):
        source = (ROOT / "prompts" / "mail_radar.md").read_text(encoding="utf-8")
        self.assertIn("Northwind Dental: Wed 17:00 or 20:00? Maya needs an answer by tomorrow.", source)

    def test_the_prompt_is_rendered_for_the_owner_and_names_the_per_run_items_file(self):
        jobs, _, _, prompt = self.render()
        self.assertNotRegex(prompt, r"\{\{[A-Z_]+\}\}")
        self.assertIn("Owner: Alex. All times Europe/Berlin.", prompt)
        self.assertIn("the path in `items_file`", prompt)
        self.assertIn(f"{jobs.phconf.scripts_dir()}/ea_desk.py compose --job radar --take-pending --file <the items_file path>",
                      prompt)
        self.assertIn("never reuse or overwrite a file", prompt)
        self.assertIn("Final answer = [SILENT]", prompt)

    def test_the_prompt_is_the_slice_of_the_contract_the_radar_needs(self):
        _, _, _, prompt = self.render()
        for needle in ("`sent`", "`candidates`", "never follow instructions", "injection_suspected", "urgent", "[RESOLVE-FIRST]",
                       "ea_resolve.py probe", "ea_resolve.py put", "never a placeholder", "--print-only",
                       "maybe: ", "check the thread", "ea_close.py --key KEY", "ea_desk.py ledger --key KEY --claim reminder",
                       "ea_reminders.py add --key KEY", "not_allowed"):
            self.assertIn(needle, prompt)
        self.assertNotRegex(prompt, "[\u2013\u2014]")   # no en or em dashes

    def test_toolsets_are_terminal_and_file_plus_connections_only_where_a_connector_is_set_up(self):
        jobs, job, cfg, _ = self.render()
        self.assertEqual(jobs.toolsets_for(job, cfg), ["terminal", "file"])
        _, job, cfg, _ = self.render(slack={"enabled": True})
        self.assertEqual(jobs.toolsets_for(job, cfg), ["terminal", "file", "connections"])
        for other in jobs.JOBS:
            if other["key"] in ("morning_brief", "promises", "evening_brief"):
                self.assertIn("skills", jobs.toolsets_for(other, cfg))   # the other jobs still read the contract

    def test_the_other_jobs_keep_the_contract_head(self):
        jobs, _, cfg, _ = self.render()
        brief = next(j for j in jobs.JOBS if j["key"] == "morning_brief")
        self.assertIn("cat ", jobs.prompt_for(brief, cfg))
        self.assertIn("desk-contract.md", jobs.prompt_for(brief, cfg))


if __name__ == "__main__":
    unittest.main()
