#!/usr/bin/env python3
"""Qwen (on vLLM) writes patterns/<bank>_pattern_<n>.py. The agent runs it, checks it,
reuses it next time, and asks for a new one only when no saved pattern fits.

Loop rules: a fixed attempt and time budget, never run the same code twice, always show
the model code together with the errors THAT code produced, and resume the best draft."""
import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pdfplumber
import requests

from validator import build, pdf_facts

ROOT = Path(__file__).resolve().parent
PDF_DIR = ROOT / "pdfs"
OUTPUT_JSON_DIR = ROOT / "output" / "json"
LOG_DIR = ROOT / "logs"
AGENT_JSON_DIR = ROOT / "agent_json"
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://45.194.2.101:9004/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "Qwen/Qwen3.5-9B")
THINKING = os.getenv("LLM_THINKING") == "1"
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "50"))
MAX_SECONDS = int(os.getenv("MAX_SECONDS", "3600"))
MAX_STALL = int(os.getenv("MAX_STALL", "15"))  # attempts in a row with no extra accepted rows
BANKS = {"UTIB": "Axis", "KKBK": "Kotak", "HDFC": "HDFC", "ICIC": "ICICI", "SBIN": "SBI",
         "PUNB": "PNB", "BARB": "BOB", "CNRB": "Canara", "UBIN": "Union", "IDFB": "IDFC",
         "INDB": "IndusInd", "YESB": "Yes", "FDRL": "Federal", "KARB": "Karnataka",
         "IOBA": "IOB", "BKID": "BOI", "CBIN": "CentralBank", "MAHB": "BOM",
         "UCBA": "UCO", "PSIB": "PSB", "KVGB": "KVGB", "SIBL": "SouthIndian",
         "BAND": "Bandhan", "AUBL": "AU", "ESFB": "Equitas", "SCBL": "StandardChartered",
         "CITI": "Citibank", "HSBC": "HSBC", "DBSS": "DBS"}
_BANK_LOCKS = {}
_BANK_LOCKS_GUARD = threading.Lock()


def _bank_lock(slug):
    with _BANK_LOCKS_GUARD:
        if slug not in _BANK_LOCKS:
            _BANK_LOCKS[slug] = threading.Lock()
        return _BANK_LOCKS[slug]

SYSTEM = r"""You are a parser engineer. You write ONE Python function that extracts every transaction
from ONE bank statement layout. An automatic validator runs your code and checks it with arithmetic:
each balance must equal the previous balance plus or minus the amount, and printed totals must match.
A single skipped, merged or invented row fails.

OUTPUT: one complete Python file in a ```python block. No explanation.

CONTRACT
def parse(pages):
    # pages: list of {"text": str, "tables": [table, ...], "layout_text": str (when tables empty)}, one per PDF page.
    # A table is a list of rows. A row is a LIST of cells (str or None): use row[3], never row.get().
    # Return one dict per transaction, values copied exactly as printed (strings):
    #   "date", "narration", "cheque" (or None), "amount", "balance", "type" ("DR", "CR" or None)

HARD RULES (the file is rejected if broken)
1. The only import allowed is `import re`.
2. No try/except. No file, network, eval or exec.
3. No dates, amounts, balances or narrations copied from the statement into code or comments.
4. Keep code concise (under 60 lines) with minimal comments.

METHOD, in this order
1. SOURCE. If the tables contain the transactions, use the tables. Use page text only if the tables
   are missing, headerless one-row fragments, or incomplete.
2. COLUMNS. Find the header row by scanning all rows (a title may come before it). Get column
   indexes from header names. Later pages may have no header: keep the indexes from the earlier page.
3. ROWS. A transaction row has a date in its date cell. Read ALL pages. Skip headers, opening
   balance, totals, summaries and footers.
4. TYPE. Use the printed DR/CR field, or which of Debit/Withdrawal or Credit/Deposit is filled
   (that filled cell is also the amount). Otherwise None. Never calculate amount or balance.
5. NARRATION. Append wrapped lines to the current transaction. A row may be cut by a page break.

TEXT LAYOUTS
Never use line.split() to find columns: narration contains spaces. Match each transaction line from
both ends with one regex, and adapt this template to the real layout:

    FIRST = re.compile(r"^(\d{2}-(?:\d{2}|[A-Za-z]{3})-\d{4})\s+(.*?)\s*([\d,]+(?:\.\d{2})?)\s+([\d,]+\.\d{2}(?:\((?:Cr|Dr)\))?)$")
    rows = []
    for page in pages:
        current = None                      # ignores page headers
        for line in page["text"].splitlines():
            line = line.strip()
            m = FIRST.match(line)
            if m:
                date, middle, amount, balance = m.groups()
                ref = re.search(r"([A-Z]+-?\d{6,})$", middle)
                narration = middle[:ref.start()].strip() if ref and ref.start() > 0 else middle
                current = {"date": date, "narration": narration or date,
                           "cheque": ref[1] if ref else None, "amount": amount,
                           "balance": balance, "type": None}
                rows.append(current)
            elif line.startswith(("Statement Summary", "Opening Balance")):   # this layout's footer words
                current = None
            elif current and line:
                current["narration"] += " " + line
    return rows
If extraction glued two transactions onto one line, split the text at every transaction date first.
Leave "type": None on rows 2+ unless a DR/CR column/marker is explicitly printed; never guess "DR"/"CR" on every row.

FIXING A FAILURE
The validator names the first bad row and shows nearby text. Find the cause in that text (wrong
column, missed date format, wrapped or merged line, page break), then change exactly that. Keep the
parts that already work. Make it general: the same code must work on next month's statement."""

# One focused instruction per failure type.
HINTS = {
    "empty": "Your parser extracted 0 rows. Adapt the date format (e.g. \\d{2}-[A-Za-z]{3}-\\d{4} "
             "for 18-SEP-2021) and amount format (decimals may be omitted, e.g. 50000) to match "
             "the sample lines shown.",
    "rules": "Fix the broken hard rule. Keep code under 60 lines with minimal comments, and never "
             "copy sample numbers, dates, or balances into code or comments.",
    "crash": "Fix the exact error shown. Check row length before indexing.",
    "fields": "Check the column mapping or regex groups for the row shown.",
    "balance": "Look at the text near the bad row: a transaction is missing/merged, narration or "
               "amount/balance is from the wrong column, or 'type' was guessed wrong (leave "
               "'type': None on rows 2+ unless printed explicitly).",
    "opening": "No opening balance is printed before row 1, so set 'type' to 'DR' or 'CR' on row 1 "
               "(from page.get('layout_text') Debit/Withdrawal vs Credit/Deposit column alignment, "
               "or row 1 keywords). Leave 'type': None on rows 2+ unless printed explicitly.",
    "totals": "Rows are missing or extra. Check all pages, and exclude summary and total lines.",
}


class AgentError(Exception):
    pass


class PDFReadError(Exception):
    pass


_ARTIFACT_LOCK = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat()


def artifact_paths(source_name):
    stem = Path(Path(str(source_name or "statement.pdf")).name).stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "statement"
    return {"json": OUTPUT_JSON_DIR / f"{stem}.json", "log": LOG_DIR / f"{stem}.log",
            "agent_json": AGENT_JSON_DIR / f"{stem}.jsonl",
            "manifest": AGENT_JSON_DIR / f"{stem}.json", "stem": stem}


def append_file_log(source_name, message):
    path = artifact_paths(source_name)["log"]
    with _ARTIFACT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(message.rstrip() + "\n")
    return path


def append_agent_event(source_name, event):
    path = artifact_paths(source_name)["agent_json"]
    with _ARTIFACT_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return path


def _rel_path(path):
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def save_run_artifacts(source_name, status, data=None, warnings=None, pattern=None, error=None):
    paths = artifact_paths(source_name)
    with _ARTIFACT_LOCK:
        paths["json"].parent.mkdir(parents=True, exist_ok=True)
        paths["manifest"].parent.mkdir(parents=True, exist_ok=True)
        if data is not None:
            paths["json"].write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        manifest = {"source_pdf": Path(str(source_name)).name, "status": status, "updated_at": now(),
                    "pattern": pattern,
                    "transaction_count": len(data["xnsTransactions"]) if data else 0,
                    "warnings": warnings or [],
                    "output_json": _rel_path(paths["json"]) if data is not None else None,
                    "log_file": _rel_path(paths["log"]),
                    "raw_attempts": _rel_path(paths["agent_json"])}
        if error:
            manifest["error"] = str(error)
        paths["manifest"].write_text(json.dumps(manifest, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    return paths


def join_page_breaks(pages):
    """Rejoin a row cut by a page break: '14-11- ...' ends one page, '2023 ...' starts on the next."""
    for page, following in zip(pages, pages[1:]):
        lines, after = page["text"].split("\n"), following["text"].split("\n")
        cut = next((i for i in range(len(lines) - 1, -1, -1)
                    if re.match(r"\d{2}[-/]\d{2}[-/]\s", lines[i])), None)
        year = next((i for i, x in enumerate(after) if re.match(r"(19|20)\d{2}(\s|$)", x)), None)
        if cut is None or year is None:
            continue
        moved = after.pop(year)
        first, digits, rest = lines[cut], moved[:4], moved[4:].strip()
        stub, number = re.search(r"\b([A-Z]+-)\s", first), re.search(r"\b\d{9,}$", rest)
        if stub and number:  # the reference was cut in two as well
            first = first[:stub.start()] + stub[1] + number[0] + " " + first[stub.end():]
            rest = rest[:number.start()].strip()
        lines[cut] = first[:6] + digits + first[6:] + ("\n" + rest if rest else "")
        page["text"], following["text"] = "\n".join(lines), "\n".join(after)
    return pages


def upright(obj):
    """False for rotated margin print, which otherwise lands in the middle of transaction lines."""
    return obj.get("object_type") != "char" or obj.get("upright", True)


def read_pdf(path, password):
    try:
        with pdfplumber.open(path, password=password or "") as pdf:
            return join_page_breaks(
                [{"text": re.sub(r"\(cid:\d+\)", "", p.extract_text() or "").replace("\x02", "-"),
                  "tables": p.extract_tables()}
                 for p in (page.filter(upright) for page in pdf.pages)])
    except Exception as e:
        raise PDFReadError(f"could not read the PDF (check the file or password): {type(e).__name__}") from e


def _attach_layout_text(pdf, pages, password):
    """Populate layout-preserved text on tableless pages so column alignment stays visible."""
    need = [i for i, p in enumerate(pages) if not p["tables"] and "layout_text" not in p]
    if not need:
        return
    with pdfplumber.open(pdf, password=password or "") as doc:
        for i in need:
            raw = doc.pages[i].filter(upright).extract_text(layout=True) or ""
            pages[i]["layout_text"] = re.sub(r"\(cid:\d+\)", "", raw).replace("\x02", "-")
def detect_bank(pages, given):
    """The statement's own bank, using explicit override first, then IFSC/printed name."""
    all_text = "\n".join(p["text"] for p in pages)
    labelled = re.search(r"IFSC(?:\s*Code)?\s*:?\s*([A-Z]{4})0[A-Z0-9]{6}", pages[0]["text"])
    codes = [labelled[1]] if labelled else re.findall(r"\b([A-Z]{4})0[A-Z0-9]{6}\b", all_text)
    code = next((c for c in codes if c in BANKS), codes[0] if codes else None)
    clean_given = re.sub(r"[^A-Za-z0-9_-]", "", given or "")
    if clean_given:
        return clean_given, code
    printed = re.search(
        r"\b(DBS|POSB|OCBC|UOB|HSBC|Citibank|Maybank|Standard Chartered|State Bank of India|"
        r"HDFC Bank|ICICI Bank|Axis Bank|Kotak Mahindra|Canara Bank)\b", all_text)
    company = (re.search(r"\b([A-Z][A-Za-z0-9]{2,})\s+(?:Investments|Finance|Capital|Credit)\b", all_text)
               or re.search(r"\bwww\.([a-z0-9-]{3,})\.", all_text, re.I))
    name = (BANKS.get(code) or code
            or (re.sub(r"\W", "", printed[1]) if printed else "")
            or (re.sub(r"\W", "", company[1]) if company else ""))
    if not name:
        raise AgentError("could not detect the bank from the PDF; send the bank name")
    return name, code


def dated_lines(page):
    """Lines that look like the start of a transaction: a date first, an amount somewhere after."""
    start = r"\s*(\d{2}[-/. ](\d{2}|[A-Za-z]{3})[-/. ]\d{2,4}|\d{4}-\d{2}-\d{2})\b.*\d\.\d{2}"
    return [x for x in page["text"].splitlines() if re.match(start, x)]


def sample(pages):
    """First, second and last page: enough to see the header, continuation and footer."""
    parts, n = [], len(pages)
    busy = [i for i, p in enumerate(pages) if dated_lines(p)] or list(range(n))
    for i in sorted({busy[0], busy[len(busy) // 2], busy[-1]}):
        parts.append(f"--- PAGE {i + 1} of {n}: TEXT ---\n{pages[i]['text'][:3500]}")
        for table in pages[i]["tables"]:
            shown = table if len(table) <= 12 else table[:8] + table[-4:]
            parts.append(f"--- PAGE {i + 1}: TABLE ---\n" + "\n".join(map(repr, shown)))
    return "\n".join(parts)


ROW = re.compile(
    r"^(?:[A-Z0-9:.]{1,12}\s+)??"  # a short page artifact before the date
    r"(\d{1,2}[-/. ](?:\d{1,2}|[A-Za-z]{3})[-/. ]\d{2,4}|\d{4}-\d{2}-\d{2})\s+(.*?)\s*"
    r"([\d,]+(?:\.\d{1,2})?)(?:\s*\(?(Cr|Dr)\b\)?)?\s+(-?[\d,]+\.\d{2}(?:\s*\(?(?:Cr|Dr)\b\)?)?)$", re.I)
NOT_NARRATION = re.compile(
    r"^(balance (brought|carried) forward|opening balance|closing balance|total\b|grand total|"
    r"statement summary|transaction details)|page \d+ (of|/) ?\d+", re.I)


def generic_rows(pages):
    """Built-in reader for the common layout: a line 'date description amount balance', followed
    by wrapped description lines. Not bank specific; the validator decides whether it is right."""
    rows, pending = [], []
    for page in pages:
        current = None  # so page headers never enter a narration
        lines = [x.strip() for x in page["text"].splitlines()]
        start = next((i + 1 for i, x in enumerate(lines) if column_header(x)), 0)
        pending = []
        for line in lines[start:]:
            if not line or re.search(r"\bpage \d+ (of|/) ?\d+", line, re.I):
                continue
            m = ROW.match(line)
            if m:
                day, text, amount, kind, balance = m.groups()
                narr = text or " ".join(pending)
                pending = []
                current = {"date": day, "narration": narr, "cheque": None, "amount": amount,
                           "balance": balance, "type": kind}
                rows.append(current)
            elif NOT_NARRATION.search(line) or column_header(line):
                current, pending = None, []
            elif current:
                current["narration"] = (current["narration"] + " " + line).strip()
            else:
                pending.append(line)
        for r in rows:
            if not r["narration"]:
                r["narration"] = r["date"]
    if rows and not rows[0]["type"]:
        _infer_types_from_layout(pages, rows)
    return rows


TYPED_END = re.compile(  # 'DEBIT 500.00 11689.30 REF', possibly glued to the narration
    r"(DEBIT|CREDIT)\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})(?:\s+([A-Z0-9/-]+))?$")
ANY_DATE = re.compile(r"\b\d{2}[-/]\d{2}[-/]\d{4}\b|\b\d{4}-\d{2}-\d{2}(?=T|\b)")


def column_header(text):
    t = text.lower()
    return (("balance" in t or "net dues" in t)
            and any(w in t for w in ("narration", "description", "particulars", "details"))
            and any(w in t for w in ("amount", "debit", "withdrawal")))


def typed_rows(pages):
    """Built-in reader: each transaction spans several lines and ENDS with type, amount, balance."""
    rows, block = [], []
    for page in pages:
        lines = [x.strip() for x in page["text"].splitlines()]
        start = next((i + 1 for i, x in enumerate(lines) if column_header(x)), 0)
        for line in lines[start:]:  # a row cut by a page break continues here
            if not line or re.search(r"\bpage \d+ of \d+", line, re.I):
                continue
            m = TYPED_END.search(line)
            block.append(line[:m.start()] if m else line)
            if not m:
                continue
            text = " ".join(x for x in block if x)
            block = []
            day = ANY_DATE.search(text)
            if not day:
                continue
            times = list(re.finditer(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*[ap]m\b", text, re.I))
            narration = text[times[-1].end():] if times else text[day.end():]
            rows.append({"date": day[0], "narration": re.sub(r"^\s*OTHERS\b", "", narration).strip(),
                         "type": m[1], "amount": m[2], "balance": m[3], "cheque": m[4]})
    return rows


def header_rows(pages):
    """Built-in reader: ruled tables with a header. Later pages may have no header."""
    wanted = {"date": ("transaction time", "transaction date", "txn date", "tran date",
                       "value date", "date"),
              "narration": ("narration", "description", "particulars", "details"),
              "type": ("type",), "amount": ("amount",), "debit": ("withdrawal", "debit"),
              "credit": ("deposit", "credit"), "balance": ("balance", "net dues"),
              "cheque": ("reference", "chq", "cheque", "ref no")}
    rows, cols, width = [], {}, 0
    for page in pages:
        for table in page["tables"]:
            for row in table:
                cells = [" ".join(str(c or "").split()) for c in row]
                if column_header(" ".join(cells)):
                    cols, width = {}, len(cells)
                    for key, names in wanted.items():
                        for name in names:  # names are in order of preference
                            hit = next((i for i, c in enumerate(cells) if name in c.lower()), None)
                            if hit is not None:
                                cols[key] = hit
                                break
                    continue
                if not cols or len(cells) != width:
                    continue
                get = lambda key: cells[cols[key]] if key in cols else ""
                date_cell = get("date")
                day = LOOSE_DATE.search(date_cell.replace(" ", "") if "-" in date_cell[:8]
                                        else date_cell) or LOOSE_DATE.search(" ".join(cells))
                amount, kind = get("amount"), get("type")
                if not amount:
                    kind = "DR" if re.search(r"[1-9]", get("debit")) else "CR"
                    amount = get("debit" if kind == "DR" else "credit")
                if day and get("balance"):
                    rows.append({"date": day[0], "narration": get("narration"), "type": kind,
                                 "amount": amount, "balance": get("balance"),
                                 "cheque": get("cheque") or None})
                elif (not day and rows and get("balance") and re.search(r"\d", amount)
                      and get("narration") and not NOT_NARRATION.search(get("narration"))
                      and not re.search(r"\b(total|grand\s+total|opening|closing|brought|carried)\b",
                                        " ".join(cells), re.I)):
                    rows.append({"date": rows[-1]["date"], "narration": get("narration"), "type": kind,
                                 "amount": amount, "balance": get("balance"),
                                 "cheque": get("cheque") or None})
                elif rows and get("narration") and not day and not get("balance"):
                    rows[-1]["narration"] += " " + get("narration")
    return rows


MONEY = re.compile(r"(?<![\w.,])-?\d[\d,]*\.\d{2}(?![\d.])(?:\s*\(?(?:Cr|Dr)\b\)?)?", re.I)
LOOSE_DATE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}([-/. ])(?:\d{1,2}|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"\1(?:\d{4}|\d{2})(?![\d.,]))", re.I)


END_PAIR = re.compile(
    r"(?<![\w.,])([\d,]+(?:\.\d{1,2})?)\s+(-?[\d,]+\.\d{2}(?:\s*\(?(?:Cr|Dr)\b\)?)?)$", re.I)


def balance_rows(pages):
    """Built-in reader for unknown layouts. A transaction line carries at least two money values:
    the last is the balance, the nearest non-zero one before it is the amount. Column order of
    the other fields does not matter. The balance arithmetic in the validator is the proof."""
    lines = []  # (text, starts_a_page)
    for page in pages:
        text = [x.strip() for x in page["text"].splitlines() if x.strip()]
        start = next((i + 1 for i, x in enumerate(text) if column_header(x)), 0)
        lines += [(x, i == 0) for i, x in enumerate(text[start:])
                  if not re.search(r"\bpage \d+ (of|/) ?\d+", x, re.I)]
    anchors = [x for x, _ in lines
               if (len(MONEY.findall(x)) >= 2 or (LOOSE_DATE.search(x[:30]) and END_PAIR.search(x)))
               and not NOT_NARRATION.search(x)]
    if not anchors:
        return []
    # does the money line open a transaction (narration follows) or close it (narration before)?
    opens = sum(bool(LOOSE_DATE.search(x[:30])) for x in anchors) > len(anchors) / 2
    rows, block, current = [], [], None
    for line, new_page in lines:
        if new_page and opens:
            current = None
        if NOT_NARRATION.search(line):
            current, block = None, []
            continue
        found = list(MONEY.finditer(line))
        if len(found) >= 2:
            values = [m[0] for m in found]
        elif (m_pair := END_PAIR.search(line)) and (not opens or LOOSE_DATE.search(line[:30])):
            values = [m_pair[1], m_pair[2]]
        else:
            values = None
        if values:
            amount = next((v for v in reversed(values[:-1]) if re.search(r"[1-9]", v)), values[-2])
            text = " ".join(block + [line]) if not opens else line
            day = LOOSE_DATE.search(text)
            block = []
            if not day:
                current = None
                continue
            marker = re.search(r"\b(DEBIT|CREDIT|DR|CR)\b(?!\))", text, re.I)
            narration = text
            for piece in [day[0], *values]:
                narration = narration.replace(piece, " ", 1)
            current = {"date": day[0], "narration": " ".join(narration.split()) or line,
                       "cheque": None, "amount": re.sub(r"(?i)\s*\(?(cr|dr)\)?$", "", amount),
                       "balance": values[-1], "type": marker[1] if marker else None}
            if len(values) == 3 and sum(bool(re.search(r"[1-9]", v)) for v in values[:2]) == 1:
                current["column"] = 0 if re.search(r"[1-9]", values[0]) else 1
            rows.append(current)
        elif not opens:
            block.append(line)
        elif current:
            current["narration"] += " " + line
    learn_columns(rows)
    if rows and not rows[0]["type"]:
        _infer_types_from_layout(pages, rows)
    return rows


def _infer_types_from_layout(pages, rows):
    """For borderless Debit/Credit layouts without opening balance, use layout_text column X-offset."""
    debit_mid = credit_mid = None
    for page in pages:
        ltext = page.get("layout_text") or ""
        if not ltext:
            continue
        for line in ltext.splitlines():
            m_dr = re.search(r"\b(?:Debits?|Withdrawals?)\b", line, re.I)
            m_cr = re.search(r"\b(?:Credits?|Deposits?)\b", line, re.I)
            if m_dr and m_cr and re.search(r"\bBalance\b", line, re.I):
                debit_mid = (m_dr.start() + m_dr.end()) / 2
                credit_mid = (m_cr.start() + m_cr.end()) / 2
            elif debit_mid is not None and credit_mid is not None:
                for row in rows:
                    if row["type"]:
                        continue
                    if row["date"] in line and row["amount"] in line and row["balance"] in line:
                        m_amt = re.search(rf"(?<!\d){re.escape(row['amount'])}(?!\d)", line)
                        if m_amt:
                            pos = (m_amt.start() + m_amt.end()) / 2
                            row["type"] = "DR" if abs(pos - debit_mid) <= abs(pos - credit_mid) else "CR"
                            break
        if rows and rows[0]["type"]:
            break


def learn_columns(rows):
    """Two amount columns (one is 0.00): the balance changes show which one is debit."""
    def number(value):
        n = float(re.sub(r"[^\d.-]", "", value).rstrip(".") or 0)
        return -abs(n) if re.search(r"dr", value, re.I) else n

    def fits(order):  # how many rows agree with the previous balance
        return sum(abs(abs(number(y["balance"]) - number(x["balance"])) - abs(number(y["amount"])))
                   < 0.01 for x, y in zip(order, order[1:]))

    ordered = rows if fits(rows) >= fits(rows[::-1]) else rows[::-1]
    seen = {}
    for before, row in zip(ordered, ordered[1:]):
        old, new = number(before["balance"]), number(row["balance"])
        if "column" in row and old != new:
            seen.setdefault(row["column"], set()).add("CR" if new > old else "DR")
    for row in rows:
        kinds = seen.get(row.pop("column", None), ())
        if len(kinds) == 1 and not row["type"]:
            row["type"] = next(iter(kinds))


# Tried in this order; the first whose rows pass the checks wins. Add new readers at the END,
# so a statement that already passes keeps giving the same result.
READERS = (("generic_reader", "generic_rows"), ("typed_reader", "typed_rows"),
           ("table_reader", "header_rows"),
           ("balance_reader", "balance_rows"))


TYPED_EXAMPLE = r'''import re

END = re.compile(r"(DEBIT|CREDIT)\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})(?:\s+(\S+))?$")

def parse(pages):
    rows, block = [], []          # block keeps its lines even across a page break
    for page in pages:
        lines = [x.strip() for x in page["text"].splitlines()]
        head = next((i + 1 for i, x in enumerate(lines) if "Narration" in x and "Balance" in x), 0)
        for line in lines[head:]:
            if not line or re.search(r"Page \d+ of \d+", line):
                continue
            m = END.search(line)  # search, not match: it can be glued to the narration
            block.append(line[:m.start()] if m else line)
            if not m:
                continue
            text, block = " ".join(block), []
            date = re.search(r"\d{2}/\d{2}/\d{4}", text)
            times = list(re.finditer(r"\d{1,2}:\d{2}(?::\d{2})?\s*[ap]m", text))
            if date:
                narration = text[times[-1].end() if times else date.end():]
                rows.append({"date": date[0], "narration": re.sub(r"^\s*OTHERS\b", "", narration).strip(),
                             "cheque": m[4], "amount": m[2], "balance": m[3], "type": m[1]})
    return rows
'''


def layout_profile(pages, facts):
    """Pre-compute concrete layout facts so the LLM does not guess date/amount/column rules."""
    notes = []
    dlines = [ln.strip() for p in pages for ln in dated_lines(p)]
    if dlines:
        date_specs = (
            (r"^\d{2}/\d{2}/\d{4}\b", r"\d{2}/\d{2}/\d{4}"),
            (r"^\d{2}-\d{2}-\d{4}\b", r"\d{2}-\d{2}-\d{4}"),
            (r"^\d{2}-[A-Za-z]{3}-\d{4}\b", r"\d{2}-[A-Za-z]{3}-\d{4}"),
            (r"^\d{2}\s+[A-Za-z]{3}\s+\d{4}\b", r"\d{2}\s+[A-Za-z]{3}\s+\d{4}"),
            (r"^\d{4}-\d{2}-\d{2}\b", r"\d{4}-\d{2}-\d{2}"),
        )
        matched_re = next((rx for pat, rx in date_specs if any(re.match(pat, x) for x in dlines[:8])), None)
        has_int_amt = any(re.search(r"\s\d[\d,]*\s+-?[\d,]+\.\d{2}", x) for x in dlines[:15])
        amt_rx = r"[\d,]+(?:\.\d{1,2})?" if has_int_amt else r"[\d,]+\.\d{2}"
        if matched_re:
            notes.append(f"- Detected date regex: `{matched_re}` (example: `{dlines[0].split()[0]}`).")
        notes.append(f"- Detected amount regex: `{amt_rx}`" +
                     (" (note: decimals may be omitted on amounts)." if has_int_amt else "."))
        notes.append("- Sample transaction lines:\n  " + "\n  ".join(dlines[:4]))

    if len(pages) >= 2:
        counts = {}
        for p in pages:
            seen_p = set()
            for raw in p["text"].splitlines():
                s = raw.strip()
                if not s or LOOSE_DATE.match(s):
                    continue
                norm = re.sub(r"\d+", "#", s)
                if norm not in seen_p:
                    seen_p.add(norm)
                    counts[norm] = counts.get(norm, [0, s])[0] + 1, counts.get(norm, [0, s])[1]
        repeated = [orig for cnt, orig in counts.values() if cnt >= 2][:5]
        if repeated:
            notes.append("- Repeated page headers/footers (flush any pending transaction BEFORE setting "
                         f"`current = None` on these): {repeated!r}")

    if facts.get("opening") is not None:
        notes.append(f"- Opening balance is printed ({facts['opening']}), so leave `'type': None` "
                     "unless a DR/CR column is explicitly printed.")
    else:
        has_cols = any(
            re.search(r"\b(?:Debits?|Withdrawals?)\b", ln, re.I)
            and re.search(r"\b(?:Credits?|Deposits?)\b", ln, re.I)
            and re.search(r"\bBalance\b", ln, re.I)
            for p in pages for ln in (p.get("layout_text") or "").splitlines()
        )
        if has_cols:
            notes.append(
                "- NO opening balance is printed. Use `page.get('layout_text', '')` on page 1 to set "
                "`'type'` for row 1 from the Debit/Withdrawal vs Credit/Deposit column position "
                "(leave `'type': None` on rows 2+):\n"
                "```python\n"
                "# Find header column centers in layout_text:\n"
                "m_dr = re.search(r'\\b(?:Debits?|Withdrawals?)\\b', ln, re.I)\n"
                "m_cr = re.search(r'\\b(?:Credits?|Deposits?)\\b', ln, re.I)\n"
                "# On row 1's layout line, compare amount midpoint (m.start()+m.end())/2 to dr_mid vs cr_mid\n"
                "```")
        else:
            notes.append("- NO opening balance is printed, so row 1 MUST set `'type'` to `'DR'` or `'CR'`. "
                         "Leave `'type': None` on rows 2+ unless explicitly printed.")
    return "\n".join(notes)


def table_guidance(pages):
    typed = sum(1 for p in pages for x in p["text"].splitlines() if TYPED_END.search(x.strip()))
    if typed >= 2:
        return (f"DO NOT USE TABLES. {typed} transactions each span several lines and END with "
                "DEBIT or CREDIT, amount, balance, reference. Do not match a whole transaction "
                "on one line. This example works for this kind of layout; keep its structure and "
                "adapt it only where the sample differs:\n```python\n" + TYPED_EXAMPLE + "```")
    dated = sum(len(dated_lines(p)) for p in pages)
    in_tables = sum(1 for p in pages for t in p["tables"] for row in t
                    if row and LOOSE_DATE.match(str(row[0] or "").strip()))
    if dated and in_tables < 0.9 * dated:
        layout_note = ""
        for p in pages:
            lt = p.get("layout_text") or ""
            for ln in lt.splitlines():
                if (re.search(r"\b(?:Debits?|Withdrawals?)\b", ln, re.I)
                        and re.search(r"\b(?:Credits?|Deposits?)\b", ln, re.I)
                        and re.search(r"\bBalance\b", ln, re.I)):
                    layout_note = (" Note: page['layout_text'] preserves horizontal Debit/Credit "
                                   "column spacing—use it if rows lack explicit DR/CR markers.")
                    break
            if layout_note:
                break
        return (f"DO NOT USE TABLES: they contain only {in_tables} of about {dated} transactions. "
                "Parse page['text'] line by line. A transaction starts at a line beginning with a "
                "date and ending with amount and balance; the lines after it are its narration. "
                "Stop appending (set current=None WITHOUT dropping already-appended rows) at balance "
                "brought/carried forward, total, and page header/footer lines." + layout_note)
    found = []
    for p, page in enumerate(pages, 1):
        for t, table in enumerate(page["tables"], 1):
            for r, row in enumerate(table):
                labels = " ".join(str(c or "") for c in row).lower()
                groups = (("date",), ("amount", "debit", "credit", "withdrawal", "deposit"),
                          ("balance", "net dues"), ("narration", "description", "particulars", "details", "remarks"))
                if sum(any(w in labels for w in g) for g in groups) >= 3:
                    found.append(f"page {p}, table {t}, header row {r}: {row!r}")
                    break
    if found:
        return "Transaction tables were detected. Parse the tables.\n" + "\n".join(found[:6])
    return ("No table header was detected. Parse the page text unless the tables clearly hold "
            "complete transaction columns.")


class DropTry(ast.NodeTransformer):
    def visit_Try(self, node):
        self.generic_visit(node)
        return node.body + node.orelse + node.finalbody


def without_try(code):
    """Keep the body of every try block. A real error then shows up as a crash to be fixed."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    if not any(isinstance(n, ast.Try) for n in ast.walk(tree)):
        return code
    return ast.unparse(DropTry().visit(tree))


def rule_errors(code):
    """Enforce the prompt's hard rules before running anything."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"Syntax error on line {e.lineno}: {e.msg}. Keep the file short and complete."]
    banned = {"open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars",
              "dir", "getattr", "input", "breakpoint", "help", "memoryview", "exit", "quit"}
    problems = []
    for n in ast.walk(tree):
        line = getattr(n, "lineno", 0)
        if isinstance(n, ast.Try):
            problems.append(f"line {line}: try/except is forbidden")
        elif isinstance(n, ast.Import) and any(a.name != "re" for a in n.names):
            problems.append(f"line {line}: only `import re` is allowed")
        elif isinstance(n, ast.ImportFrom) and n.module != "re":
            problems.append(f"line {line}: only `import re` is allowed")
        elif isinstance(n, ast.Name) and (n.id in banned or n.id.startswith("__")):
            problems.append(f"line {line}: `{n.id}` is forbidden")
        elif isinstance(n, ast.Attribute) and n.attr.startswith("__"):
            problems.append(f"line {line}: dunder access is forbidden")
    if not any(isinstance(n, ast.FunctionDef) and n.name == "parse" for n in tree.body):
        problems.append("the file must define parse(pages)")
    return problems[:5]


RUNNER = """
import json, sys, importlib.util
spec = importlib.util.spec_from_file_location("pattern", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
with open(sys.argv[2], encoding="utf-8") as f:
    rows = m.parse(json.load(f))
print("<<<JSON>>>" + json.dumps(rows))
"""


def check(path, pages_file, pages, facts, bank, ifsc):
    """Run one pattern. Return (transactions, errors, warnings, failure_kind)."""
    code = Path(path).read_text(encoding="utf-8")
    problems = rule_errors(code)
    if problems:
        return [], ["Hard rules broken: " + "; ".join(problems)], [], "rules"
    # separate process, time limit, no inherited secrets (this is NOT a full sandbox)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT", "LANG")}
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        p = subprocess.run([sys.executable, "-B", "-c", RUNNER, str(path), str(pages_file)],
                           capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    except subprocess.TimeoutExpired:
        return [], ["The code ran longer than 60 seconds."], [], "crash"
    if p.returncode != 0 or "<<<JSON>>>" not in p.stdout:
        err = p.stderr[-1500:]
        m_ln = re.findall(r'File ".*?", line (\d+)', err)
        if m_ln:
            ln_no = int(m_ln[-1])
            src_lines = code.splitlines()
            lo, hi = max(1, ln_no - 2), min(len(src_lines), ln_no + 2)
            snippet = "\n".join(f"  {k}: {src_lines[k - 1]}" for k in range(lo, hi + 1))
            err = f"{err}\nOffending code around line {ln_no}:\n{snippet}"
        return [], ["The code crashed:\n" + err], [], "crash"
    rows = json.loads(p.stdout.rsplit("<<<JSON>>>", 1)[1])
    txns, errors, warnings = build(rows, pages, facts, f"{bank} Bank", ifsc)
    if rows and isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
        try:
            exec_code = ast.unparse(ast.parse(code))  # ignore comments when checking hardcoded literals
        except SyntaxError:
            exec_code = code
        hardcoded = next((str(r.get("balance")) for r in rows
                          if len(str(r.get("balance"))) >= 6 and str(r.get("balance")) in exec_code), None)
        if hardcoded:
            return [], [f"Hard rules broken: statement value '{hardcoded}' is hard-coded in the code."], [], "rules"
    if not errors:
        return txns, errors, warnings, None
    message = errors[0]
    if message.startswith("parse() must"):
        kind = "empty"
        sample_rows = [ln.strip() for p in pages for ln in dated_lines(p)][:5]
        extra_hint = ""
        if sample_rows and re.search(r"\\d\{2\}[-/]\\d\{2\}[-/]\\d\{4\}", code) and any(
                re.match(r"^\d{2}[-/ ][A-Za-z]{3}[-/ ]\d{2,4}", s) for s in sample_rows):
            extra_hint = ("\nNOTE: Your regex uses numeric months (\\d{2}-\\d{2}-\\d{4}), which "
                          "cannot match month names like '18-SEP-2021'. Use \\d{2}-[A-Za-z]{3}-\\d{4}!")
        if sample_rows:
            errors = [message + extra_hint + "\nSample transaction lines from PDF (check date & amount format):\n"
                      + "\n".join(sample_rows)]
    elif "missing or unreadable" in message:
        kind = "fields"
    elif "No opening balance" in message:
        kind = "opening"
    elif "previous balance" in message:
        kind = "balance"
    else:
        kind = "totals"
    return txns, errors, warnings, kind


def ask_llm(messages, max_tokens, api_key, temperature, deadline):
    """Return (reply, truncated). Retry only temporary server/network failures."""
    base = LLM_BASE_URL.rstrip("/")
    base = base if base.endswith("/v1") else base + "/v1"
    for tries in range(1, 4):
        try:
            r = requests.post(
                f"{base}/chat/completions", headers={"Authorization": f"Bearer {api_key}"},
                timeout=(10, max(30, min(600, deadline - time.monotonic()))),
                json={"model": LLM_MODEL, "messages": messages, "temperature": temperature,
                      "max_tokens": max_tokens,
                      "chat_template_kwargs": {"enable_thinking": THINKING}})
            if r.status_code == 200:
                choice = r.json()["choices"][0]
                text = choice["message"]["content"] or ""
                return (re.sub(r"^.*?</think>", "", text, flags=re.S),
                        choice.get("finish_reason") == "length")
            if r.status_code < 500 and r.status_code != 429:  # our mistake: retrying cannot help
                raise AgentError(f"vLLM error {r.status_code}: {r.text[:500]}")
            problem = AgentError(f"vLLM error {r.status_code}: {r.text[:500]}")
        except (requests.ConnectionError, requests.Timeout) as e:
            problem = e
        if tries == 3 or time.monotonic() >= deadline:
            raise problem
        time.sleep(2 ** tries)


def get_code(reply):
    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", reply, re.S)
    return max(blocks, key=len) if blocks else reply


def fingerprint(code):
    """Whitespace and comment changes count as the same code."""
    try:
        code = ast.dump(ast.parse(code))
    except SyntaxError:
        code = code.strip()
    return hashlib.sha256(code.encode()).hexdigest()


def generate_pattern(source_name, pages, facts, bank, ifsc, pages_file, draft, api_key,
                     max_tokens):
    """Bounded write -> check -> repair loop. Return (txns, warnings) and leave code in draft."""
    deadline = time.monotonic() + MAX_SECONDS
    profile = layout_profile(pages, facts)
    start = [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": f"Write parse(pages) for this statement.\n\n"
              f"{table_guidance(pages)}\n\nLayout profile:\n{profile}\n\n"
              f"Statement sample:\n{sample(pages)}"}]
    best = None  # {"code", "rows", "report", "kind"}: highest accepted rows so far
    last = None  # most recent checked attempt, so stall>=2 never hides fresh crashes
    seen, seen_errors, stall, truncations, duplicate = set(), [], 0, 0, False

    def remember_error(kind, report):
        lines = [ln.strip() for ln in (report or "").splitlines() if ln.strip()]
        if kind == "crash" and len(lines) > 1:
            summary = next((ln for ln in reversed(lines) if not ln.startswith(("Offending code", "  "))), lines[0])
        else:
            summary = lines[0] if lines else ""
        head = (kind, summary[:160])
        if head not in seen_errors:
            seen_errors.append(head)

    def score(item):
        if item is None:
            return (-1, -1)
        tier = 2 if item["rows"] > 0 else (1 if item["kind"] in ("fields", "opening", "balance", "totals") else 0)
        return (item["rows"], tier)

    if draft.exists():  # resume earlier work instead of starting from zero
        txns, errors, warnings, kind = check(draft, pages_file, pages, facts, bank, ifsc)
        if not errors:
            return txns, warnings
        code = draft.read_text(encoding="utf-8")
        seen.add(fingerprint(code))
        report = "\n".join(errors[:5])[:2500]
        remember_error(kind, report)
        last = {"code": code, "rows": len(txns), "report": report, "kind": kind}
        if score(last)[1] > 0:
            best = last

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if time.monotonic() >= deadline or stall >= MAX_STALL:
            break
        messages = start
        anchor = best or last
        if anchor:
            feedback = (f"{anchor['rows']} rows passed, then it failed:\n{anchor['report']}\n\n"
                        f"What to check: {HINTS[anchor['kind']]}")
            avoid = ""
            if len(seen_errors) > 1 or (duplicate or stall >= 2):
                avoid_lines = "\n".join(f"- [{k}] {msg}" for k, msg in seen_errors[-5:])
                avoid = f"\n\nFailures already seen (DO NOT repeat these mistakes):\n{avoid_lines}"
            extra = ""
            if last and last is not anchor:
                extra = (f"\n\nYour most recent attempt also failed ({last['rows']} rows, "
                         f"{last['kind']}):\n{last['report'][:1200]}\n"
                         f"Hint: {HINTS[last['kind']]}")
            reset_needed = duplicate or (score(anchor) == (0, 0)) or stall >= 3
            if reset_needed:  # stuck with no rows or stalled 3x: switch strategy cleanly
                messages = start + [{"role": "user", "content":
                    f"Earlier parsers failed like this:\n{feedback}{extra}{avoid}\n\n"
                    "Write a new, concise parser (<60 lines, no verbose comments) using a different "
                    "strategy (tables vs text/layout_text, or a different row boundary)."}]
            else:
                messages = start + [
                    {"role": "assistant", "content": f"```python\n{anchor['code']}\n```"},
                    {"role": "user", "content": feedback + extra + avoid + "\n\nReply with the complete fixed file."}]
        print(f"{bank}: attempt {attempt}/{MAX_ATTEMPTS}")
        temperature = min(0.1 + 0.2 * stall, 0.8)  # precise first, more varied only when stuck
        reply, truncated = ask_llm(messages, max_tokens, api_key, temperature, deadline)
        code = without_try(get_code(reply))
        if truncated:
            truncations += 1
            max_tokens = min(max_tokens * 2, 12000)
            append_file_log(source_name, f"attempt {attempt}: reply cut off; raising max_tokens")
            if truncations >= 3:
                stall += 1
            continue
        truncations = 0
        duplicate = fingerprint(code) in seen
        if duplicate:  # already known to fail: do not run it again
            stall += 1
            append_file_log(source_name, f"attempt {attempt}: duplicate code, not re-run")
            continue
        seen.add(fingerprint(code))
        draft.write_text(code, encoding="utf-8")
        txns, errors, warnings, kind = check(draft, pages_file, pages, facts, bank, ifsc)
        report = "\n".join(errors[:5])[:2500]
        append_agent_event(source_name, {"event": "attempt", "attempt": attempt,
                                         "generated_code": code, "accepted_rows": len(txns),
                                         "failure_kind": kind, "validation_errors": errors})
        if not errors:
            return txns, warnings
        append_file_log(source_name, f"attempt {attempt}: {len(txns)} rows, {kind}\n{report}")
        remember_error(kind, report)
        last = {"code": code, "rows": len(txns), "report": report, "kind": kind}
        improved = score(last) > score(best)
        stall = 0 if improved else stall + 1
        if score(last) >= score(best):  # on a tie, keep the newer report
            best = last
        draft.write_text(best["code"], encoding="utf-8")

    summary_src = best or last
    detail = f"best {summary_src['rows']} rows; last problem: {summary_src['report'][:300]}" if summary_src else \
        "the model returned no runnable code"
    raise AgentError(f"no parser passed within the budget ({detail}). Draft kept: {draft.name}")


def extract_statement(pdf, bank="", password=None, api_key="EMPTY", max_tokens=None,
                      source_name=None):
    """Return (data, warnings, pattern_name)."""
    run_started = time.perf_counter()
    timings = {"pdf_read_seconds": 0.0, "saved_patterns_seconds": 0.0,
               "llm_seconds": 0.0, "built_in_seconds": 0.0}
    source_name = source_name or Path(pdf).name
    append_file_log(source_name, f"\n--- run started {now()} ---")
    append_agent_event(source_name, {"event": "run_started", "source_pdf": source_name,
                                     "started_at": now()})
    save_run_artifacts(source_name, "running")
    pdf_read_started = time.perf_counter()
    pages = read_pdf(pdf, password)
    timings["pdf_read_seconds"] = round(time.perf_counter() - pdf_read_started, 3)
    if not any(p["text"].strip() for p in pages):
        raise AgentError("the PDF has no text (scanned image); OCR is not supported")
    name, ifsc = detect_bank(pages, bank)
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "bank"
    facts = pdf_facts(pages)
    folder = ROOT / "patterns"
    folder.mkdir(exist_ok=True)
    number = re.compile(rf"{re.escape(slug)}_pattern_(\d+)\.py")

    def saved_patterns():
        return sorted((int(m[1]), p) for p in folder.iterdir() if (m := number.fullmatch(p.name)))

    with tempfile.TemporaryDirectory() as tmp:
        pages_file = Path(tmp) / "pages.json"
        pages_file.write_text(json.dumps(pages), encoding="utf-8")
        txns, pattern, warnings = None, None, []
        saved_started = time.perf_counter()
        for _, path in saved_patterns():
            rows, errors, warn, _kind = check(path, pages_file, pages, facts, name, ifsc)
            if not errors:
                txns, pattern, warnings = rows, path.name, warn
                print(f"Reused {path.name}")
                break
        timings["saved_patterns_seconds"] = round(time.perf_counter() - saved_started, 3)
        if txns is None:  # Qwen writes a custom pattern for novel/unseen bank layouts
            with _bank_lock(slug):
                saved = saved_patterns()
                saved_started = time.perf_counter()
                for _, path in saved:
                    rows, errors, warn, _kind = check(path, pages_file, pages, facts, name, ifsc)
                    if not errors:
                        txns, pattern, warnings = rows, path.name, warn
                        print(f"Reused {path.name}")
                        break
                timings["saved_patterns_seconds"] += round(time.perf_counter() - saved_started, 3)
                if txns is None:
                    _attach_layout_text(pdf, pages, password)
                    pages_file.write_text(json.dumps(pages), encoding="utf-8")
                    draft = folder / f"{slug}_draft_{artifact_paths(source_name)['stem']}.py"
                    try:
                        llm_started = time.perf_counter()
                        txns, warnings = generate_pattern(
                            source_name, pages, facts, name, ifsc, pages_file, draft, api_key,
                            max_tokens or (8000 if THINKING else 4500))
                        timings["llm_seconds"] = round(time.perf_counter() - llm_started, 3)
                    except (AgentError, requests.RequestException) as e:
                        timings["llm_seconds"] = round(time.perf_counter() - llm_started, 3)
                        reader_errs = []
                        built_in_started = time.perf_counter()
                        for label, reader in READERS:  # backup: JSON only, no pattern file
                            rows, errors, warn = build(globals()[reader](pages), pages, facts,
                                                       f"{name} Bank", ifsc)
                            if not errors:
                                txns, pattern, warnings = rows, label, warn
                                break
                            reader_errs.append(f"{label}: {errors[0].splitlines()[0][:120]}")
                        timings["built_in_seconds"] = round(time.perf_counter() - built_in_started, 3)
                        if txns is None:
                            append_file_log(source_name, "fallback readers failed: " + "; ".join(reader_errs))
                            raise
                        append_file_log(source_name, f"no pattern generated: {e}")
                        print(f"No pattern generated: {str(e)[:200]}")
                        print(f"Read with the built-in {pattern} (no pattern file written)")
                    else:
                        final = folder / f"{slug}_pattern_{saved[-1][0] + 1 if saved else 1}.py"
                        draft.replace(final)
                        pattern = final.name
                        print(f"Saved {final}")

    timings["total_seconds"] = round(time.perf_counter() - run_started, 3)
    timings["route"] = "saved_pattern" if pattern and (ROOT / "patterns" / pattern).exists() else \
        ("llm" if timings["llm_seconds"] and not timings["built_in_seconds"] else "built_in")
    timings["saved_patterns_seconds"] = round(timings["saved_patterns_seconds"], 3)
    append_file_log(source_name, f"PASS pattern={pattern}; rows={len(txns)}")
    data = {"xnsTransactions": txns, "_timings": timings}
    append_agent_event(source_name, {"event": "run_passed", "pattern": pattern,
                                     "transaction_count": len(txns), "finished_at": now()})
    save_run_artifacts(source_name, "passed", data, warnings, pattern)
    return data, warnings, pattern


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", nargs="?", help="PDF to extract; omit to process all PDFs in ./pdfs")
    ap.add_argument("--bank", default="", help="only needed if there is no IFSC code")
    ap.add_argument("--password", default=os.getenv("PDF_PASSWORD"))
    args = ap.parse_args()
    inputs = [Path(args.pdf)] if args.pdf else sorted(PDF_DIR.glob("*.pdf"))
    if not inputs:
        ap.error(f"no PDFs found in {PDF_DIR}; add PDFs there or pass a PDF path")
    exit_code = 0
    for pdf in inputs:
        try:
            data, warnings, pattern = extract_statement(
                pdf, args.bank, args.password, os.getenv("LLM_API_KEY", "EMPTY"),
                source_name=pdf.name)
        except KeyboardInterrupt:
            save_run_artifacts(pdf.name, "stopped", error="Stopped by user; draft kept.")
            print("STOPPED; the best draft is kept in patterns/.")
            return 130
        except Exception as e:  # one bad PDF must not stop the batch
            message = f"{type(e).__name__}: {e}"
            append_file_log(pdf.name, f"FAILED: {message}")
            append_agent_event(pdf.name, {"event": "run_failed", "error": message,
                                          "finished_at": now()})
            save_run_artifacts(pdf.name, "failed", error=message)
            print(f"FAILED ({pdf.name}): {message}")
            exit_code = 1
            continue
        for warning in warnings:
            print("WARNING:", warning)
        print(f"PASS ({pattern}): {len(data['xnsTransactions'])} transactions -> "
              f"{artifact_paths(pdf.name)['json']}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
