"""Unit and integration tests for validator, agent, and HTTP server (no LLM/network required)."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import agent
import server
import validator


class ValidatorTests(unittest.TestCase):
    def test_money_formats(self):
        self.assertEqual(validator.money("11,42,857.51"), 1142857.51)
        self.assertEqual(validator.money("18,539.02(Cr)"), 18539.02)
        self.assertEqual(validator.money("500.00 Dr"), -500.0)
        self.assertEqual(validator.money("₹-18,26,544"), -1826544.0)
        self.assertEqual(validator.money("SGD 1,250.50"), 1250.5)
        self.assertEqual(validator.money("(250.00)"), -250.0)
        self.assertIsNone(validator.money("-"))
        self.assertIsNone(validator.money(""))

    def test_date_formats(self):
        self.assertEqual(validator.date("15 JUL 2025").strftime("%Y-%m-%d"), "2025-07-15")
        self.assertEqual(validator.date("16-10-2026 10:30:00").strftime("%Y-%m-%d"), "2026-10-16")
        self.assertEqual(validator.date("2026-09-05T14:20:00").strftime("%Y-%m-%d"), "2026-09-05")
        self.assertEqual(validator.date("15 - 04 - 2026").strftime("%Y-%m-%d"), "2026-04-15")
        self.assertIsNone(validator.date("not-a-date"))

    def test_pdf_facts_and_build_forward_and_reversed(self):
        pages = [{"text": "Opening Balance: INR 1,000.00\nTotal Debit: INR 200.00\n"
                          "Total Credit: INR 500.00\nClosing Balance: INR 1,300.00", "tables": []}]
        facts = validator.pdf_facts(pages)
        self.assertEqual(facts, {"opening": 1000.0, "closing": 1300.0, "debit": 200.0, "credit": 500.0})
        rows = [
            {"date": "01/04/2026", "narration": "ATM", "amount": "200.00", "balance": "800.00", "type": "DR"},
            {"date": "02/04/2026", "narration": "SALARY", "amount": "500.00", "balance": "1300.00", "type": "CR"},
        ]
        txns, errs, warns = validator.build(rows, pages, facts, "Test Bank", "TEST")
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])
        self.assertEqual(len(txns), 2)
        # Reversed (newest-first) should also pass identically
        txns_rev, errs_rev, _ = validator.build(rows[::-1], pages, facts, "Test Bank", "TEST")
        self.assertEqual(errs_rev, [])
        self.assertEqual(txns_rev, txns)

    def test_pdf_facts_two_line_summary_table(self):
        pages = [{"text": (
            "Summary\n"
            "Opening balance Total debit amount Debit count\n"
            "INR 7,453.22 INR 6,19,734.38 249\n"
            "Closing balance Total credit amount Credit count\n"
            "INR 6,972.84 INR 6,19,254.00 118\n"
        ), "tables": []}]
        facts = validator.pdf_facts(pages)
        self.assertEqual(facts, {
            "opening": 7453.22, "debit": 619734.38, "debit_count": 249,
            "closing": 6972.84, "credit": 619254.0, "credit_count": 118,
        })

    def test_zero_amount_and_one_day_reverse(self):
        pages = [{"text": "Opening Balance: 100.00\nClosing Balance: 150.00", "tables": []}]
        facts = validator.pdf_facts(pages)
        rows = [
            {"date": "01/04/2026", "narration": "CR", "amount": "50.00", "balance": "150.00", "type": "CR"},
            {"date": "01/04/2026", "narration": "FEE WAIVER", "amount": "0.00", "balance": "100.00", "type": "CR"},
        ]
        txns, errs, _ = validator.build(rows, pages, facts, "Test Bank", None)
        self.assertEqual(errs, [])
        self.assertEqual(len(txns), 2)

    def test_dues_ledger_sign_convention(self):
        pages = [{"text": "DATE PARTICULARS DEBIT CREDIT NET DUES", "tables": []}]
        rows = [
            {"date": "16-10-2026", "narration": "FEE", "amount": "₹100", "balance": "₹100", "type": "DR"},
            {"date": "16-10-2026", "narration": "LOAN", "amount": "₹500", "balance": "₹-400", "type": "CR"},
            {"date": "16-10-2026", "narration": "DISB", "amount": "₹400", "balance": "₹0", "type": "DR"},
        ]
        txns, errs, warns = validator.build(rows, pages, {}, "CapCredit Bank", None)
        self.assertEqual(errs, [])
        self.assertEqual(len(txns), 3)
        self.assertEqual(txns[0]["debits"], 100.0)
        self.assertEqual(txns[1]["credits"], 500.0)
        self.assertEqual(len(warns), 1)

    def test_context_matches_across_comma_formatting(self):
        pages = [{"text": "line A\n03/04/2024 UPI 100.00 10,298.22\n04/04/2024 SKIPPED 1,000.00 11,298.22\n19/04/2023 UPI 2,200.00 9,098.22", "tables": []}]
        ctx = validator.context(pages, "10298.22")
        self.assertIn("10,298.22", ctx)
        self.assertIn("SKIPPED", ctx)

    def test_infers_row1_when_missing_opening_and_rows_chain(self):
        pages = [{"text": "no opening", "tables": []}]
        rows = [
            {"date": "18-SEP-2021", "narration": "By Transfer IMPS", "amount": "100000", "balance": "197629.55", "type": None},
            {"date": "18-SEP-2021", "narration": "IMPS", "amount": "50000", "balance": "147629.55", "type": None},
            {"date": "18-SEP-2021", "narration": "IMPS", "amount": "50000", "balance": "97629.55", "type": None},
        ]
        txns, errs, warns = validator.build(rows, pages, {}, "Yes Bank", "YESB")
        self.assertEqual(errs, [])
        self.assertEqual(len(txns), 3)
        self.assertEqual(txns[0]["credits"], 100000.0)
        self.assertTrue(any("implied opening balance: 97629.55" in w for w in warns))

    def test_single_row_still_requires_type_when_no_opening(self):
        pages = [{"text": "no opening", "tables": []}]
        rows = [{"date": "01/04/2026", "narration": "X", "amount": "10.00", "balance": "90.00", "type": None}]
        _, errs, _ = validator.build(rows, pages, {}, "Test Bank", None)
        self.assertIn("No opening balance", errs[0])

    def test_missing_opening_disambiguated_by_printed_totals(self):
        pages = [{"text": "Total Debit: 100.00\nTotal Credit: 50.00", "tables": []}]
        facts = validator.pdf_facts(pages)
        rows = [
            {"date": "01/04/2026", "narration": "ATM", "amount": "100.00", "balance": "900.00", "type": None},
            {"date": "02/04/2026", "narration": "DEP", "amount": "50.00", "balance": "950.00", "type": None},
        ]
        txns, errs, _ = validator.build(rows, pages, facts, "Test Bank", None)
        self.assertEqual(errs, [])
        self.assertEqual(txns[0]["debits"], 100.0)
        self.assertEqual(txns[1]["credits"], 50.0)


class AgentTests(unittest.TestCase):
    def test_detect_bank_override_and_fallback(self):
        pages = [{"text": "Some IFSC Code: HDFC0000123", "tables": []}]
        self.assertEqual(agent.detect_bank(pages, ""), ("HDFC", "HDFC"))
        self.assertEqual(agent.detect_bank(pages, "CAMS"), ("CAMS", "HDFC"))
        cap = [{"text": "CapCredit Investments Private Limited\nwww.capcredit.in", "tables": []}]
        self.assertEqual(agent.detect_bank(cap, ""), ("CapCredit", None))
        with self.assertRaises(agent.AgentError):
            agent.detect_bank([{"text": "random text", "tables": []}], "")

    def test_rule_errors_and_without_try(self):
        bad = "import os\ndef parse(pages):\n    try:\n        return eval('[]')\n    except Exception:\n        return []\n"
        errs = agent.rule_errors(bad)
        self.assertTrue(any("import re" in e for e in errs))
        self.assertTrue(any("try/except" in e for e in errs))
        self.assertTrue(any("eval" in e for e in errs))
        self.assertEqual(agent.rule_errors("import re\ndef parse(pages):\n    return vars()\n")[0],
                         "line 3: `vars` is forbidden")
        cleaned = agent.without_try("import re\ndef parse(pages):\n    try:\n        return []\n    except Exception:\n        pass\n")
        self.assertNotIn("try:", cleaned)
        self.assertEqual(agent.rule_errors(cleaned), [])

    def test_generate_pattern_shows_latest_error_after_stall(self):
        pages = [{"text": "Opening Balance: 100.00\n01/04/2026 TEST 10.00 90.00", "tables": []}]
        facts = validator.pdf_facts(pages)
        seen_prompts = []

        # Attempt 1 returns 1 partial row; attempt 2 crashes; attempt 3 crashes; attempt 4 fixes it
        replies = [
            ("```python\nimport re\ndef parse(pages):\n    return [{'date':'01/04/2026','narration':'A','amount':'10.00','balance':'90.00','type':'DR'}, {'date':'02/04/2026','narration':'B','amount':'5.00','balance':'99.00','type':'DR'}]\n```", False),
            ("```python\nimport re\ndef parse(pages):\n    return [{'date':'bad','narration':'A','amount':'10.00','balance':'90.00','type':'DR'}]\n```", False),
            ("```python\nimport re\ndef parse(pages):\n    return [][0]\n```", False),
            ("```python\nimport re\ndef parse(pages):\n    return [{'date':'01/04/2026','narration':'A','amount':'10.00','balance':'90.00','type':'DR'}]\n```", False),
        ]

        def fake_llm(messages, *_args):
            seen_prompts.append(messages[-1]["content"])
            return replies.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pages_file = tmp_path / "pages.json"
            pages_file.write_text(json.dumps(pages), encoding="utf-8")
            draft = tmp_path / "draft.py"
            with patch.object(agent, "ask_llm", side_effect=fake_llm), \
                 patch.object(agent, "LOG_DIR", tmp_path), \
                 patch.object(agent, "AGENT_JSON_DIR", tmp_path):
                # Force stall >= 2 before attempt 4 by patching MAX_STALL=5
                # Attempt 1 -> 1 row (stall=0), attempt 2 -> 0 rows (stall=1),
                # attempt 3 -> 0 rows (stall=2 -> next prompt must include attempt 3 crash!)
                txns, _ = agent.generate_pattern(
                    "test.pdf", pages, facts, "Test", None, pages_file, draft, "EMPTY", 1000)
        self.assertEqual(len(txns), 1)
        self.assertIn("IndexError", seen_prompts[3])

    def test_table_guidance_detects_month_name_dates(self):
        pages = [{
            "text": "15 JUL 2025 TRANSFER TO X 283.20 - 18476.82\n17 JUL 2025 TRANSFER TO Y 8000.00 - 10476.82",
            "tables": [[
                ["Date", "Details", "Ref No./Cheque\nNo", "Debit", "Credit", "Balance"],
                ["15 JUL 2025", "TRANSFER TO X", "", "283.20", "-", "18476.82"],
                ["17 JUL 2025", "TRANSFER TO Y", "", "8000.00", "-", "10476.82"],
            ]],
        }]
        guidance = agent.table_guidance(pages)
        self.assertIn("Transaction tables were detected. Parse the tables.", guidance)
        self.assertNotIn("DO NOT USE TABLES", guidance)

    def test_comments_with_balances_not_flagged_as_hardcoded(self):
        pages = [{"text": "Opening Balance: 1000.00\n01/04/2026 TEST 100.00 900.00", "tables": []}]
        facts = validator.pdf_facts(pages)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pages_file = tmp_path / "pages.json"
            pages_file.write_text(json.dumps(pages), encoding="utf-8")
            pat_ok = tmp_path / "p_ok.py"
            pat_ok.write_text(
                "import re\n"
                "def parse(pages):\n"
                "    # Example balance: 900.00 in a comment must NOT fail hardcode check\n"
                "    m = re.search(r'(\\d{2}/\\d{2}/\\d{4})\\s+(\\w+)\\s+(\\d+\\.\\d{2})\\s+(\\d+\\.\\d{2})', pages[0]['text'])\n"
                "    return [{'date': m[1], 'narration': m[2], 'amount': m[3], 'balance': m[4], 'type': 'DR'}]\n",
                encoding="utf-8",
            )
            _, errs_ok, _, kind_ok = agent.check(pat_ok, pages_file, pages, facts, "Test", None)
            self.assertEqual(errs_ok, [])
            self.assertIsNone(kind_ok)

            pat_bad = tmp_path / "p_bad.py"
            pat_bad.write_text(
                "import re\n"
                "def parse(pages):\n"
                "    return [{'date': '01/04/2026', 'narration': 'TEST', 'amount': '100.00', 'balance': '900.00', 'type': 'DR'}]\n",
                encoding="utf-8",
            )
            _, _, _, kind_bad = agent.check(pat_bad, pages_file, pages, facts, "Test", None)
            self.assertEqual(kind_bad, "rules")

    def test_infer_types_from_layout_text(self):
        layout = (
            "Date       Description          Debit      Credit     Balance\n"
            "03/04/2024 UPI 1234             2,600.00              10,053.22\n"
            "10/04/2024 UPI 5678                        1,000.00   11,053.22\n"
            "10/04/2024 UPI 9999             1,000.00               9,812.22\n"
        )
        pages = [{"text": "\n".join(" ".join(x.split()) for x in layout.splitlines()),
                  "layout_text": layout, "tables": []}]
        rows = agent.balance_rows(pages)
        self.assertEqual(rows[0]["type"], "DR")
        self.assertEqual(rows[1]["type"], "CR")
        self.assertEqual(rows[2]["type"], "DR")

    def test_empty_error_includes_dated_lines_and_generic_handles_integer_amounts(self):
        layout = (
            "Date        Particulars                   Withdrawals  Deposits  Balance\n"
            "18-SEP-2021                               100000                 197629.55\n"
            "            WDL TFR\n"
            "18-SEP-2021 IMPS126112650956YESB0000176   50000                  147629.55\n"
            "18-SEP-2021 IMPS126112651292YESB0000176                50000     197629.55\n"
        )
        pages = [{"text": "\n".join(" ".join(x.split()) for x in layout.splitlines()),
                  "layout_text": layout, "tables": []}]
        rows = agent.generic_rows(pages)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["amount"], "100000")
        self.assertEqual(rows[0]["type"], "DR")
        txns, errs, _ = validator.build(rows, pages, {}, "Yes Bank", "YESB")
        self.assertEqual(errs, [])
        self.assertEqual(len(txns), 3)
        brows = agent.balance_rows(pages)
        self.assertEqual(len(brows), 3)
        self.assertEqual(brows[0]["type"], "DR")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pf = tmp_path / "pages.json"
            pf.write_text(json.dumps(pages), encoding="utf-8")
            pat = tmp_path / "empty.py"
            pat.write_text("import re\ndef parse(pages):\n    return []\n", encoding="utf-8")
            _, errs, _, kind = agent.check(pat, pf, pages, {}, "Yes", None)
            self.assertEqual(kind, "empty")
            self.assertIn("18-SEP-2021 100000 197629.55", errs[0])

    def test_generate_pattern_keeps_fields_progress_over_empty(self):
        pages = [{"text": "Opening Balance: 147629.55\n18-SEP-2021 IMPS126112651087 50000 97629.55", "tables": []}]
        facts = validator.pdf_facts(pages)
        seen_prompts = []
        replies = [
            ("```python\nimport re\ndef parse(pages):\n    return []\n```", False),
            ("```python\nimport re\ndef parse(pages):\n    p = pages[0]['text'].splitlines()[1].split()\n    return [{'date':p[0],'narration':'','cheque':p[1],'amount':p[2],'balance':p[3],'type':'DR'}]\n```", False),
            ("```python\nimport re\ndef parse(pages):\n    p = pages[0]['text'].splitlines()[1].split()\n    return [{'date':p[0],'narration':p[1],'cheque':p[1],'amount':p[2],'balance':p[3],'type':'DR'}]\n```", False),
        ]

        def fake_llm(messages, *_args):
            seen_prompts.append(messages[-1]["content"])
            return replies.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pf = tmp_path / "pages.json"
            pf.write_text(json.dumps(pages), encoding="utf-8")
            draft = tmp_path / "draft.py"
            with patch.object(agent, "ask_llm", side_effect=fake_llm), \
                 patch.object(agent, "LOG_DIR", tmp_path), \
                 patch.object(agent, "AGENT_JSON_DIR", tmp_path):
                txns, _ = agent.generate_pattern(
                    "yes.pdf", pages, facts, "Yes", None, pf, draft, "EMPTY", 1000)
        self.assertEqual(len(txns), 1)
        self.assertIn("missing or unreadable", seen_prompts[2])

    def test_layout_profile_detects_dates_integers_footers_and_columns(self):
        layout = (
            "YES BANK STATEMENT\n"
            "Date        Particulars                   Withdrawals  Deposits  Balance\n"
            "18-SEP-2021                               100000                 197629.55\n"
            "Page 1 of 2\n"
        )
        layout2 = (
            "YES BANK STATEMENT\n"
            "Date        Particulars                   Withdrawals  Deposits  Balance\n"
            "19-SEP-2021 IMPS                          50000                  147629.55\n"
            "Page 2 of 2\n"
        )
        pages = [
            {"text": "\n".join(" ".join(x.split()) for x in layout.splitlines()), "layout_text": layout, "tables": []},
            {"text": "\n".join(" ".join(x.split()) for x in layout2.splitlines()), "layout_text": layout2, "tables": []},
        ]
        profile = agent.layout_profile(pages, {})
        self.assertIn(r"\d{2}-[A-Za-z]{3}-\d{4}", profile)
        self.assertIn(r"[\d,]+(?:\.\d{1,2})?", profile)
        self.assertIn("YES BANK STATEMENT", profile)
        self.assertIn("layout_text", profile)

    def test_save_run_artifacts_outside_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with patch.object(agent, "OUTPUT_JSON_DIR", tmp_path / "out"), \
                 patch.object(agent, "LOG_DIR", tmp_path / "log"), \
                 patch.object(agent, "AGENT_JSON_DIR", tmp_path / "agent"):
                paths = agent.save_run_artifacts("demo.pdf", "passed", {"xnsTransactions": []}, [], "generic_reader")
                manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
                self.assertEqual(manifest["status"], "passed")
                self.assertEqual(manifest["pattern"], "generic_reader")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.client = server.app.test_client()

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "ok")

    def test_auth_and_missing_file(self):
        with patch.object(server, "API_KEY", "secret"):
            r = self.client.post("/extract")
            self.assertEqual(r.status_code, 401)
            r2 = self.client.post("/extract", headers={"X-API-Key": "secret"})
            self.assertEqual(r2.status_code, 400)

    def test_extract_success_and_error_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with patch.object(agent, "OUTPUT_JSON_DIR", tmp_path), \
                 patch.object(agent, "LOG_DIR", tmp_path), \
                 patch.object(agent, "AGENT_JSON_DIR", tmp_path), \
                 patch.object(server, "API_KEY", None):
                with patch.object(server, "extract_statement",
                                  return_value=({"xnsTransactions": [{"xnsDate": "01/04/2026"}]}, [], "generic_reader")):
                    r = self.client.post("/extract", data={"file": (io.BytesIO(b"%PDF-1.4"), "s.pdf")})
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.get_json()["pattern"], "generic_reader")

                with patch.object(server, "extract_statement", side_effect=agent.PDFReadError("bad password")):
                    r = self.client.post("/extract", data={"file": (io.BytesIO(b"%PDF-1.4"), "s.pdf")})
                    self.assertEqual(r.status_code, 400)

                with patch.object(server, "extract_statement", side_effect=agent.AgentError("failed validation")):
                    r = self.client.post("/extract", data={"file": (io.BytesIO(b"%PDF-1.4"), "s.pdf")})
                    self.assertEqual(r.status_code, 422)

                with patch.object(server, "extract_statement", side_effect=requests.ConnectionError("down")):
                    r = self.client.post("/extract", data={"file": (io.BytesIO(b"%PDF-1.4"), "s.pdf")})
                    self.assertEqual(r.status_code, 502)

                with patch.object(server, "extract_statement", side_effect=RuntimeError("boom")):
                    r = self.client.post("/extract", data={"file": (io.BytesIO(b"%PDF-1.4"), "s.pdf")})
                    self.assertEqual(r.status_code, 500)


if __name__ == "__main__":
    unittest.main()
