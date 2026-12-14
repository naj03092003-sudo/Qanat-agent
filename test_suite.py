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

    def test_rejects_missing_opening_without_type(self):
        pages = [{"text": "no opening", "tables": []}]
        rows = [{"date": "01/04/2026", "narration": "X", "amount": "10.00", "balance": "90.00", "type": None}]
        _, errs, _ = validator.build(rows, pages, {}, "Test Bank", None)
        self.assertIn("No opening balance", errs[0])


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
