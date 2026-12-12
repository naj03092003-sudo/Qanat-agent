#!/usr/bin/env python3
"""Qwen (on vLLM) writes patterns/<bank>_pattern_<n>.py. The agent runs it, checks it,
reuses it next time, and asks for a new one only when no saved pattern fits."""
import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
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
BANKS = {"UTIB": "Axis", "KKBK": "Kotak", "HDFC": "HDFC", "ICIC": "ICICI", "SBIN": "SBI",
         "PUNB": "PNB", "BARB": "BOB", "CNRB": "Canara", "UBIN": "Union", "IDFB": "IDFC",
         "INDB": "IndusInd", "YESB": "Yes", "FDRL": "Federal"}

SYSTEM = r"""You write one small Python function that finds the transaction rows of one bank statement layout.
Reply with ONE complete Python file in a ```python block and nothing else.

def parse(pages):
    # pages: list of {"text": str, "tables": [table, ...]}, one per PDF page.
    # A table is a list of rows; a row is a LIST of cells (str or None). Use row[3], never row.get().
    # Return a list of dicts, one per transaction, with values copied as printed (all strings):
    #   "date", "narration", "cheque" (or None), "amount", "balance",
    #   "type": "DR" or "CR" if the statement prints it, otherwise None

Rules:
- Copy dates and amounts as printed. Set `type` from a printed DR/CR field, or from a populated
  Debit/Withdrawal versus Credit/Deposit column when the statement separates those columns.
  Do not calculate the amount or balance. Return type None only when the statement provides no
  direction marker or separate debit/credit columns.
- Only `import re` is allowed. No try/except. No file or network access. Nothing hard-coded from this statement.
- Never include try/except; the validator rejects it.
- Read every page. Skip headers, opening balance, totals, summaries and footers.
- Inspect every row in each table for its header; a section title can appear before the header.
- Derive column positions from the header and check a data row before mapping values. Do not assume
  the header is table[0] or that a column has a fixed index.
- If the tables hold the transactions, use them and keep rows whose date cell contains a date.
- If there are no usable tables, parse the text line by line. A transaction usually starts with a date;
  tolerate a short page artifact immediately before the date when the rest of the line has a valid
  transaction shape. Narration may wrap onto following lines, and rows may be cut by a page break.
- Keep it under 60 lines.

TEXT statements: NEVER use line.split() to find columns, because narration contains spaces and a reference
can be stuck to the narration. Match the line from both ends with one regex and adapt this template:

    FIRST = re.compile(r"^(\d{2}-\d{2}-\d{4})\s+(.*?)\s*([\d,]+\.\d{2})\s+([\d,]+\.\d{2}\((?:Cr|Dr)\))$")
    rows = []
    for page in pages:
        current = None                      # page headers come before the first match, so they are ignored
        for line in page["text"].splitlines():
            line = line.strip()
            m = FIRST.match(line)
            if m:
                date, middle, amount, balance = m.groups()
                ref = re.search(r"([A-Z]+-?\d{6,})$", middle)    # reference at the end of the middle part
                current = {"date": date, "narration": middle[:ref.start()] if ref else middle,
                           "cheque": ref[1] if ref else None, "amount": amount, "balance": balance,
                           "type": None}
                rows.append(current)
            elif line.startswith(("Statement Summary", "Opening Balance")):   # footer words of this statement
                current = None
            elif current and line:
                current["narration"] += " " + line      # wrapped narration
    return rows"""

class AgentError(Exception):
    pass


def artifact_stem(source_name):
    """Make a safe, readable per-input artifact name from the uploaded/CLI filename."""
    stem = Path(Path(str(source_name or "statement.pdf")).name).stem
    return re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "statement"


def artifact_paths(source_name):
    stem = artifact_stem(source_name)
    return {"json": OUTPUT_JSON_DIR / f"{stem}.json",
            "log": LOG_DIR / f"{stem}.log",
            "agent_json": AGENT_JSON_DIR / f"{stem}.jsonl",
            "manifest": AGENT_JSON_DIR / f"{stem}.json"}


def append_file_log(source_name, message):
    path = artifact_paths(source_name)["log"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(message.rstrip() + "\n")
    return path


def append_agent_event(source_name, event):
    """Append one raw attempt or lifecycle event without retaining run history in memory."""
    path = artifact_paths(source_name)["agent_json"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")
    return path


def migrate_legacy_agent_attempts(source_name):
    """Preserve older per-file JSON attempt arrays when switching to streamed JSONL."""
    paths = artifact_paths(source_name)
    if paths["agent_json"].exists() or not paths["manifest"].exists():
        return
    try:
        old = json.loads(paths["manifest"].read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    attempts = old.get("attempts", []) if isinstance(old, dict) else []
    if not attempts:
        return
    paths["agent_json"].parent.mkdir(parents=True, exist_ok=True)
    with paths["agent_json"].open("w", encoding="utf-8") as f:
        f.write(json.dumps({"event": "legacy_attempt_history_imported",
                            "source_pdf": old.get("source_pdf", source_name)},
                           ensure_ascii=False) + "\n")
        for attempt in attempts:
            event = dict(attempt)
            event["event"] = "attempt"
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        if old.get("error"):
            f.write(json.dumps({"event": "run_failed", "error": old["error"]},
                               ensure_ascii=False) + "\n")


def save_run_artifacts(source_name, status, data=None, warnings=None, pattern=None,
                       error=None):
    """Write transaction output and a small manifest; raw attempts are streamed to JSONL."""
    paths = artifact_paths(source_name)
    paths["json"].parent.mkdir(parents=True, exist_ok=True)
    paths["manifest"].parent.mkdir(parents=True, exist_ok=True)
    if data is not None:
        paths["json"].write_text(json.dumps(data, indent=2, ensure_ascii=False),
                                  encoding="utf-8")
    manifest = {"source_pdf": Path(str(source_name)).name,
                "status": status,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "pattern": pattern,
                "transaction_count": len(data.get("xnsTransactions", [])) if data else 0,
                "warnings": warnings or [],
                "output_json": str(paths["json"].relative_to(ROOT)) if data is not None else None,
                "log_file": str(paths["log"].relative_to(ROOT)),
                "raw_attempts": str(paths["agent_json"].relative_to(ROOT))}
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


def read_pdf(path, password):
    with pdfplumber.open(path, password=password or "") as pdf:
        return join_page_breaks(
            [{"text": p.extract_text() or "", "tables": p.extract_tables()} for p in pdf.pages])


def detect_bank(pages, given):
    """The statement's own bank, from the IFSC code on page 1."""
    text = pages[0]["text"]
    labelled = re.search(r"IFSC(?:\s*Code)?\s*:?\s*([A-Z]{4})0[A-Z0-9]{6}", text)
    codes = [labelled[1]] if labelled else re.findall(r"\b([A-Z]{4})0[A-Z0-9]{6}\b", text)
    code = next((c for c in codes if c in BANKS), codes[0] if codes else None)
    name = BANKS.get(code) or code or re.sub(r"\W", "", given or "")
    if not name:
        raise AgentError("could not detect the bank from the PDF; send the bank name")
    return name, code


def sample(pages):
    parts, n = [], len(pages)
    for i in sorted({0, 1, n - 1} & set(range(n))):
        parts.append(f"--- PAGE {i + 1} of {n}: TEXT ---\n{pages[i]['text'][:2500]}")
        for table in pages[i]["tables"]:
            shown = table if len(table) <= 12 else table[:8] + table[-4:]
            parts.append(f"--- PAGE {i + 1}: TABLE ---\n" + "\n".join(map(repr, shown)))
    return "\n".join(parts)


def transaction_table_guidance(pages):
    """Return generic, data-driven guidance when tables resemble transaction ledgers."""
    candidates, row_fragments = [], []
    for page_index, page in enumerate(pages, 1):
        for table_index, table in enumerate(page["tables"], 1):
            if (len(table) <= 2 and table and isinstance(table[0], list) and table[0] and
                    re.fullmatch(r"\s*\d{2}[-/]\d{2}[-/]\d{4}\s*", str(table[0][0] or ""))):
                row_fragments.append(
                    f"PAGE {page_index}, TABLE {table_index}: {table[0]!r}")
            for row_index, row in enumerate(table):
                labels = " ".join(str(cell or "") for cell in row).lower()
                has_date = "date" in labels
                has_amount = any(word in labels for word in
                                 ("amount", "debit", "credit", "withdrawal", "deposit"))
                has_balance = "balance" in labels
                has_narration = any(word in labels for word in
                                    ("narration", "description", "particulars", "remarks"))
                if sum((has_date, has_amount, has_balance, has_narration)) >= 3:
                    data_rows = [r for r in table[row_index + 1:]
                                 if any(str(cell or "").strip() for cell in r)][:2]
                    candidates.append(
                        f"PAGE {page_index}, TABLE {table_index}, HEADER ROW {row_index}: "
                        f"{row!r}; example data rows: {data_rows!r}")
                    break
    if not candidates:
        if len(row_fragments) >= 3:
            return ("NO USABLE TABLE HEADERS. The PDF extractor split transactions into separate "
                    "headerless one-row table fragments. Do not use those fragments as the full "
                    "statement; parse the page text as the source of truth so intermediate rows "
                    "are not missed. Detect each dated line, read amount and balance from its end, "
                    "and attach following wrapped narration lines until the next dated row. "
                    "Some PDF overlays may put a short token before the date. Example fragments:\n"
                    + "\n".join(row_fragments[:6]))
        return ("No transaction-like table header was detected. Use tables if inspection finds "
                "transaction columns; otherwise parse the printed text layout.")
    return ("TRANSACTION TABLES DETECTED. You MUST parse pages[*]['tables'] for these rows; "
            "do not use a text-line date regex for the transactions. Scan every row for the "
            "header, normalize header whitespace/case, map columns from that header, and parse "
            "the corresponding cells across every page. Treat date cells as printed values: "
            "they may be ISO timestamps or contain line breaks.\n" + "\n".join(candidates[:6]))


def layout_hint(pages):
    """Show the model table headers and nearby data rows when a parser finds nothing."""
    parts, n = [], len(pages)
    for page_index in sorted({0, 1, n - 1} & set(range(n))):
        page = pages[page_index]
        for table_index, table in enumerate(page["tables"]):
            if not table:
                continue
            header_rows = [i for i, row in enumerate(table)
                           if any(re.search(r"\b(?:date|narration|amount|balance|type)\b",
                                            str(cell or ""), re.I) for cell in row)]
            indices = sorted({i for header in header_rows for i in (header, header + 1)
                              if i < len(table)})
            if not indices:
                indices = list(range(min(2, len(table))))
            parts.append(
                f"PAGE {page_index + 1}, TABLE {table_index + 1} "
                f"({len(table)} rows): " +
                " ".join(f"row {i}: {table[i]!r}" for i in indices))
    if not parts:
        for page_index in sorted({0, 1, n - 1} & set(range(n))):
            lines = pages[page_index]["text"].splitlines()
            candidates = [line for line in lines if re.search(
                r"\d{2}[-/]\d{2}[-/]\d{2,4}|\d{4}-\d{2}-\d{2}", line)]
            if candidates:
                parts.append(f"PAGE {page_index + 1} DATE LINES: " + " | ".join(candidates[:4]))
    return "\n".join(parts)[:3000]


def failure_history(log_text, max_entries=4, max_chars=1800):
    """Keep concise past rejection reasons; the current statement sample provides the layout."""
    sections = re.split(r"(?=--- attempt \d+:)", log_text)
    failures = []
    for section in sections:
        if not section.startswith("--- attempt "):
            continue
        report = section.split("Extracted layout:", 1)[0].strip()
        report = re.sub(r"^--- attempt \d+:.*?---\s*", "", report, count=1, flags=re.S)
        report = "\n".join(line for line in report.splitlines()
                           if not line.startswith("RL "))
        if report and report not in failures:
            failures.append(report[-600:])
    return "\n".join(failures[-max_entries:])[-max_chars:]


RL_ACTIONS = {
    "empty_parse": (
        ("parse_detected_transaction_tables",
         "Use the detected transaction table header and data cells across every page. Derive "
         "column positions from the header and preserve printed date values."),
        ("scan_table_headers",
         "Find the transaction header by scanning every row in every table, then map its "
         "columns and iterate its data rows across all pages."),
        ("use_text_layout",
         "If no transaction table matches, use the page text and identify transaction rows "
         "from their printed date, amount and balance; do not return an empty result."),
        ("check_row_mapping",
         "Compare the sample data row with your field mapping and verify the returned list "
         "contains dictionaries with date, narration, amount and balance."),
    ),
    "forbidden_construct": (
        ("remove_exception_handling",
         "Remove every try/except block. Use direct parsing and ordinary conditionals; the "
         "validator rejects exception handling."),
        ("write_without_exceptions",
         "Rewrite the complete parser without try, except or finally anywhere in the file; "
         "check the finished code against this restriction."),
    ),
    "execution_error": (
        ("fix_reported_exception",
         "Fix the exact syntax error or traceback shown. Check header names and indexes before "
         "accessing them; do not hide errors with exception handling."),
        ("guard_table_shapes",
         "Guard table and row lengths before indexing, and derive column indexes from the "
         "actual header instead of assuming columns exist."),
    ),
    "validation_error": (
        ("repair_transaction_mapping",
         "Use the reported balance change to verify this row's amount, type and balance columns; "
         "include every transaction in statement order."),
        ("recover_missing_rows",
         "Inspect the supplied page context for omitted or merged rows and preserve wrapped "
         "narrations without dropping transactions."),
    ),
    "date_error": (
        ("normalize_printed_dates",
         "Use the statement's printed transaction date, normalize whitespace and line breaks, "
         "and preserve a date format the validator can read."),
        ("check_date_column",
         "Inspect the header and sample row to distinguish transaction date from value date, "
         "timestamp, opening date, or statement date."),
    ),
    "balance_error": (
        ("verify_amount_balance_columns",
         "Use consecutive balances to verify the selected amount, balance, and debit/credit "
         "columns; account for printed Dr/Cr markers and transaction ordering."),
        ("inspect_skipped_transaction_rows",
         "Inspect the nearby page/table rows for a skipped, duplicated, or merged transaction; "
         "preserve statement order across pages."),
    ),
    "totals_error": (
        ("inspect_statement_totals_and_rows",
         "Compare parsed debit/credit rows with the statement totals and counts. Find omitted "
         "or duplicated transactions across all pages."),
        ("check_non_transaction_rows",
         "Check that opening balances, summaries, and footer totals are excluded while every "
         "dated transaction row is retained."),
    ),
    "missing_opening_balance": (
        ("find_balance_brought_forward",
         "Search all pages for Opening Balance, Balance Brought Forward, B/F, or equivalent and "
         "map the printed value into the row sequence. If none is printed, derive row 1's DR/CR "
         "from the statement's separate Debit/Withdrawal or Credit/Deposit column."),
        ("derive_first_row_direction",
         "The validator cannot infer the first row's direction without an opening balance. "
         "Inspect the table headers and first data row; set type to DR or CR from the populated "
         "debit/credit column and preserve every transaction."),
    ),
}


def load_policy(path):
    if not path.exists():
        return {"version": 3, "q": {}, "visits": {}}
    policy = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(policy, dict) or not isinstance(policy.get("q"), dict) or not isinstance(
            policy.get("visits"), dict):
        raise AgentError(f"Invalid RL policy in {path}; repair or remove this policy file.")
    # Reward scale changed in v3, so old values cannot be compared fairly.
    if policy.get("version") != 3:
        return {"version": 3, "q": {}, "visits": {}}
    return policy


def save_policy(path, policy):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(policy, indent=2), encoding="utf-8")
    temporary.replace(path)


def failure_state(errors):
    message = "\n".join(errors).lower()
    if "no opening balance in the statement" in message:
        return "missing_opening_balance"
    if ("missing or unreadable" in message and
            re.search(r"\b(?:19|20)\d{2}-\d{2}-\d{2}t", message)):
        return "date_error"
    if any(term in message for term in ("previous balance", "change is", "amount=", "type=")):
        return "balance_error"
    if any(term in message for term in ("total debits", "total credits", "statement says", "rows, statement says")):
        return "totals_error"
    markers = (
        ("empty_parse", "parse() must return a non-empty list of dicts"),
        ("forbidden_construct", "remove every try/except"),
        ("execution_error", "syntax error", "code crashed", "timed out",
         "longer than 120 seconds"),
    )
    matches = []
    for state, *terms in markers:
        for marker in terms:
            position = message.rfind(marker)
            if position >= 0:
                matches.append((position, state))
    return max(matches, key=lambda match: match[0])[1] if matches else "validation_error"


def code_fingerprint(code):
    """Hash parser structure so whitespace-only rewrites count as repeats."""
    try:
        normalized = ast.dump(ast.parse(code), include_attributes=False)
    except SyntaxError:
        normalized = "\n".join(line.rstrip() for line in code.splitlines()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def recent_code_fingerprints(source_name, max_bytes=2_000_000, max_entries=256):
    """Load a bounded tail of earlier parser attempts for this input file."""
    path = artifact_paths(source_name)["agent_json"]
    if not path.exists():
        return {}
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - max_bytes))
        data = f.read().decode("utf-8", errors="replace")
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]
    found = {}
    for line in lines[-max_entries * 2:]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        code = event.get("generated_code") if isinstance(event, dict) else None
        if code:
            fingerprint = code_fingerprint(code)
            found.pop(fingerprint, None)
            found[fingerprint] = (event.get("run_id"), event.get("attempt"))
    while len(found) > max_entries:
        del found[next(iter(found))]
    return found


def failure_signature(errors):
    """Reduce a validator failure to a stable signature independent of row values."""
    if not errors:
        return "passed"
    message = errors[0].splitlines()[0].lower()
    message = re.sub(r"\brow\s+\d+\b", "row #", message)
    message = re.sub(r"[-+]?\d[\d,]*(?:\.\d+)?", "#", message)
    return f"{failure_state(errors)}:{' '.join(message.split())[:180]}"


def choose_rl_action(policy, state, tried=None):
    """Use an upper-confidence bandit score to balance exploration and reward."""
    actions = RL_ACTIONS[state]
    q_values = policy["q"].setdefault(state, {})
    visits = policy["visits"].setdefault(state, {})
    tried = tried or set()
    candidates = [(name, _) for name, _ in actions if name not in tried]
    if not candidates:
        candidates = list(actions)
    total = sum(visits.get(name, 0) for name, _ in actions)
    for name, _ in candidates:
        if visits.get(name, 0) == 0:
            return name
    return max((name for name, _ in candidates), key=lambda name:
               q_values.get(name, 0.0) + (2 * (total + 1) / visits[name]) ** 0.5)


def update_rl_policy(policy, state, action, reward):
    q_values = policy["q"].setdefault(state, {})
    visits = policy["visits"].setdefault(state, {})
    count = visits.get(action, 0)
    old_value = q_values.get(action, 0.0)
    q_values[action] = old_value + (reward - old_value) / (count + 1)
    visits[action] = count + 1
    return q_values[action], visits[action]


def attempt_reward(errors, rows, facts):
    """Score validator progress: success, partial extraction, then failure stage."""
    if not errors:
        return 1.0, "passed"
    expected = facts.get("debit_count", 0) + facts.get("credit_count", 0)
    if rows:
        coverage = min(len(rows) / expected, 1.0) if expected else 0.5
        return round(0.2 + 0.75 * coverage, 3), "partial_rows"
    state = failure_state(errors)
    stage_rewards = {"empty_parse": -0.6, "forbidden_construct": -0.3,
                     "execution_error": -0.2, "date_error": 0.0,
                     "balance_error": 0.1, "totals_error": 0.1,
                     "validation_error": 0.0, "missing_opening_balance": 0.0}
    return stage_rewards.get(state, -0.2), state


def record_rl_event(folder, bank, state, action, reward, value, visits, attempt,
                    row_count, outcome):
    """Store privacy-conscious cross-bank bandit feedback for later analysis."""
    event = {"bank": bank, "state": state, "action": action, "reward": reward,
             "q": round(value, 4), "visits": visits, "attempt": attempt,
             "accepted_rows": row_count, "outcome": outcome}
    with (folder / "agent_rl_events.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def rl_instruction(state, action):
    return next(instruction for name, instruction in RL_ACTIONS[state] if name == action)


def ask_llm(messages, max_tokens, api_key, temperature=0.2):
    base = LLM_BASE_URL.rstrip("/")
    base = base if base.endswith("/v1") else base + "/v1"
    r = requests.post(f"{base}/chat/completions", timeout=900,
                      headers={"Authorization": f"Bearer {api_key}"},
                      json={"model": LLM_MODEL, "messages": messages, "temperature": temperature,
                            "max_tokens": max_tokens,
                            "chat_template_kwargs": {"enable_thinking": THINKING}})
    if r.status_code != 200:
        raise AgentError(f"vLLM error {r.status_code}: {r.text[:500]}")
    raw_reply = r.json()["choices"][0]["message"]["content"] or ""
    usable_reply = re.sub(r"^.*?</think>", "", raw_reply, flags=re.S)
    return usable_reply, raw_reply


def get_code(reply):
    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", reply, re.S)
    return max(blocks, key=len) if blocks else reply


RUNNER = """
import json, sys, importlib.util
spec = importlib.util.spec_from_file_location("pattern", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
rows = m.parse(json.load(open(sys.argv[2], encoding="utf-8")))
print("<<<JSON>>>" + json.dumps(rows))
"""


def check(path, pages_file, pages, facts, bank, code):
    """Run one pattern. Return (transactions, errors, warnings)."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except SyntaxError as e:
        return [], [f"Syntax error on line {e.lineno}: {e.msg}. Keep the file short and complete."], []
    try_nodes = [n for n in ast.walk(tree) if isinstance(n, ast.Try)]
    if try_nodes:
        lines = ", ".join(str(n.lineno) for n in try_nodes)
        return [], [f"Forbidden try/except construct at line(s) {lines}. Remove every "
                    "try/except block and rewrite the complete parser without exception "
                    "handling; keep its table extraction logic and return transaction rows."], []
    # separate process, time limit, no inherited secrets (this is NOT a full sandbox)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT", "LANG")}
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        p = subprocess.run([sys.executable, "-B", "-c", RUNNER, str(path), str(pages_file)],
                           capture_output=True, text=True, encoding="utf-8", timeout=120, env=env)
    except subprocess.TimeoutExpired:
        return [], ["The code ran longer than 120 seconds."], []
    if p.returncode != 0 or "<<<JSON>>>" not in p.stdout:
        return [], ["The code crashed:\n" + p.stderr[-2000:]], []
    rows = json.loads(p.stdout.rsplit("<<<JSON>>>", 1)[1])
    txns, errors, warnings = build(rows, pages, facts, f"{bank} Bank", code)
    if errors and errors[0] == "parse() must return a non-empty list of dicts.":
        errors[0] += "\nThe parser found no usable transactions. Extracted layout:\n" + layout_hint(pages)
    return txns, errors, warnings


def extract_statement(pdf, bank="", password=None, api_key="EMPTY", max_tokens=None,
                     source_name=None):
    """Return (data, warnings, pattern_name)."""
    source_name = source_name or Path(pdf).name
    run_log = append_file_log(
        source_name, f"\n--- run started {datetime.now(timezone.utc).isoformat()} ---")
    migrate_legacy_agent_attempts(source_name)
    run_id = datetime.now(timezone.utc).isoformat()
    append_agent_event(source_name, {"event": "run_started", "run_id": run_id,
                                    "source_pdf": source_name,
                                    "started_at": datetime.now(timezone.utc).isoformat()})
    save_run_artifacts(source_name, "running")
    max_tokens = max_tokens or (8000 if THINKING else 3000)
    pages = read_pdf(pdf, password)
    if not any(p["text"].strip() for p in pages):
        raise AgentError("the PDF has no text (scanned image); OCR is not supported")
    name, code = detect_bank(pages, bank)
    slug = name.lower()
    facts = pdf_facts(pages)
    folder = ROOT / "patterns"
    folder.mkdir(exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        pages_file = Path(tmp) / "pages.json"
        pages_file.write_text(json.dumps(pages), encoding="utf-8")

        number = re.compile(rf"{slug}_pattern_(\d+)\.py")
        saved = sorted((int(m[1]), p) for p in folder.iterdir() if (m := number.fullmatch(p.name)))
        txns, pattern, warnings = None, None, []
        for _, path in saved:
            rows, errors, warn = check(path, pages_file, pages, facts, name, code)
            if not errors:
                txns, pattern, warnings = rows, path.name, warn
                print(f"Reused {path.name}")
                append_file_log(source_name, f"Reused pattern: {path.name}; rows={len(rows)}")
                break

        if txns is None:  # no saved pattern fits: ask the model for a new one
            final = folder / f"{slug}_pattern_{saved[-1][0] + 1 if saved else 1}.py"
            draft = folder / f"{slug}_draft.py"
            log = run_log
            # This policy is shared across banks: the strategy is generic even though
            # each bank's generated parser remains a separate pattern file.
            policy_path = folder / "agent_rl_policy.json"
            policy = load_policy(policy_path)
            previous_failures = failure_history(
                log.read_text(encoding="utf-8") if log.exists() else "")
            with log.open("a", encoding="utf-8") as f:
                f.write("\n--- new extraction run ---\n")
            if previous_failures:
                learning = (
                    "\n\nPrior parser failures recorded for this bank (use as debugging clues "
                    "only when they match this statement; do not repeat rejected approaches):\n"
                    + previous_failures)
            else:
                learning = ""
            pending_action = None
            tried_actions = {}
            if previous_failures:
                state = failure_state([previous_failures])
                action = choose_rl_action(policy, state, tried_actions.setdefault(state, set()))
                tried_actions[state].add(action)
                pending_action = (state, action)
                learning += (f"\n\nRL correction strategy ({action}): "
                             f"{rl_instruction(state, action)}")
                with log.open("a", encoding="utf-8") as f:
                    f.write(f"RL state={state} selected_action={action} source=prior_log\n")
            layout_guidance = transaction_table_guidance(pages)
            start = [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content":
                      f"Write parse(pages) for this statement.\n\n"
                      f"Layout-specific extraction guidance:\n{layout_guidance}\n\n"
                      f"Statement sample:\n{sample(pages)}{learning}"}]
            messages, errors = start, []
            attempt_history = []
            seen_code = recent_code_fingerprints(source_name)
            failure_counts = {}
            prompted_failures = set()
            best_code, best_rows, best_errors, best_attempt = None, 0, [], None
            attempt = 0
            while True:
                attempt += 1
                print(f"{slug}: attempt {attempt} (no limit), model is writing code...")
                reply, raw_reply = ask_llm(
                    messages, max_tokens, api_key, (0.2, 0.4, 0.6, 0.8)[(attempt - 1) % 4])
                generated_code = get_code(reply)
                fingerprint = code_fingerprint(generated_code)
                repeated_from = seen_code.get(fingerprint)
                if repeated_from is not None:
                    rows, warn = [], []
                    prior_run, prior_attempt = repeated_from
                    prior_location = (f"attempt {prior_attempt} in this run" if prior_run == run_id
                                      else f"attempt {prior_attempt} from an earlier run")
                    errors = [f"Parser code is structurally unchanged from {prior_location}; "
                              "that version already failed. Produce a structurally different parser."]
                else:
                    seen_code[fingerprint] = (run_id, attempt)
                    while len(seen_code) > 256:
                        del seen_code[next(iter(seen_code))]
                    draft.write_text(generated_code, encoding="utf-8")
                    rows, errors, warn = check(draft, pages_file, pages, facts, name, code)
                signature = failure_signature(errors)
                failure_counts[signature] = failure_counts.get(signature, 0) + 1
                if len(failure_counts) > 128:
                    del failure_counts[next(iter(failure_counts))]
                same_failure_count = failure_counts[signature]
                is_best = False
                if not errors or len(rows) > best_rows:
                    best_code, best_rows, best_errors, best_attempt = (
                        generated_code, len(rows), errors[:], attempt)
                    is_best = True
                if best_code:
                    draft.write_text(best_code, encoding="utf-8")
                append_agent_event(source_name, {
                    "event": "attempt", "attempt": attempt,
                    "run_id": run_id,
                    "failure_state": pending_action[0] if pending_action else None,
                    "strategy": pending_action[1] if pending_action else None,
                    "code_repeated_from": repeated_from,
                    "failure_signature": signature,
                    "failure_occurrences": same_failure_count,
                    "model_response": raw_reply, "generated_code": generated_code,
                    "accepted_rows": len(rows), "best_so_far": is_best,
                    "best_rows_so_far": best_rows,
                    "validation_errors": errors, "warnings": warn})
                if pending_action:
                    prior_state, prior_action = pending_action
                    reward, outcome = attempt_reward(errors, rows, facts)
                    value, visits = update_rl_policy(policy, prior_state, prior_action, reward)
                    save_policy(policy_path, policy)
                    record_rl_event(folder, slug, prior_state, prior_action, reward,
                                    value, visits, attempt, len(rows), outcome)
                    with log.open("a", encoding="utf-8") as f:
                        f.write(f"RL state={prior_state} action={prior_action} outcome={outcome} "
                                f"reward={reward:.2f} q={value:.2f} visits={visits}\n")
                    pending_action = None
                if not errors:
                    draft.replace(final)
                    txns, pattern, warnings = rows, final.name, warn
                    print(f"Saved {final.name}")
                    break
                report = "\n".join(errors[:5])[:3000]
                with log.open("a", encoding="utf-8") as f:
                    f.write(f"--- attempt {attempt}: {len(rows)} rows accepted ---\n{report}\n")
                if repeated_from is not None:
                    print(f"Attempt {attempt}: parser duplicated {prior_location}; forcing a redesign.")
                elif same_failure_count >= 2:
                    print(f"Attempt {attempt}: same failure repeated {same_failure_count} times; forcing a redesign.")
                else:
                    print(report[:800])
                concise_report = report.split("Extracted layout:", 1)[0].strip()
                if concise_report and signature not in prompted_failures:
                    prompted_failures.add(signature)
                    if len(prompted_failures) > 128:
                        prompted_failures.pop()
                    attempt_history.append(concise_report[-600:])
                    attempt_history = attempt_history[-6:]
                if rows:
                    failure = f"{len(rows)} rows were accepted, then validation failed:\n{report}"
                elif errors and errors[0].startswith("parse() must return"):
                    failure = ("parse(pages) returned no usable transaction rows. Inspect the "
                               f"extracted layout below and rewrite the parser:\n{report}")
                else:
                    failure = ("No transaction rows passed validation. Fix the reported row issue "
                               f"and rewrite the parser:\n{report}")
                if repeated_from is not None or same_failure_count >= 2:
                    redesign = (
                        f"STRUCTURAL REDESIGN REQUIRED: this failure has occurred "
                        f"{same_failure_count} times. Do not repeat the same parser structure or "
                        "make another cosmetic edit. Re-read the statement sample, identify why "
                        "the current extraction source misses rows, and write a materially different "
                        "minimal parser. Preserve any rows from the best attempt."
                    )
                    if "NO USABLE TABLE HEADERS" in layout_guidance:
                        redesign += (" The tables are headerless fragments; use page text as the "
                                     "complete source and scan every page for dated transaction "
                                     "lines, including lines with a short page-artifact prefix.")
                    failure = redesign + "\n\nLatest validator report:\n" + report
                if best_code and generated_code != best_code:
                    failure += (f"\n\nYour current attempt accepted {len(rows)} rows. Earlier, "
                                f"attempt {best_attempt} accepted {best_rows} rows before failing. "
                                "Start from that better parser, keep its accepted rows, and fix only "
                                "the new validation issue. Do not return from inside the page loop; "
                                "process every page.")
                state = failure_state(errors)
                tried_for_state = tried_actions.setdefault(state, set())
                action = choose_rl_action(policy, state, tried_for_state)
                tried_for_state.add(action)
                pending_action = (state, action)
                instruction = rl_instruction(state, action)
                with log.open("a", encoding="utf-8") as f:
                    f.write(f"RL state={state} selected_action={action}\n")
                earlier_attempts = attempt_history[:-1][-3:]
                if earlier_attempts:
                    failure = ("Earlier rejected attempts in this run:\n- " +
                               "\n- ".join(earlier_attempts) + "\n\n" + failure)
                failure += f"\n\nRL correction strategy ({action}): {instruction}"
                messages = start + [
                    {"role": "assistant", "content": f"```python\n{best_code or generated_code}```"},
                    {"role": "user", "content": failure +
                                                "\n\nFix the parser and reply with the complete file."}]
    append_file_log(source_name, f"PASS pattern={pattern}; rows={len(txns)}")
    data = {"xnsTransactions": txns}
    append_agent_event(source_name, {"event": "run_passed", "pattern": pattern,
                                    "transaction_count": len(txns),
                                    "finished_at": datetime.now(timezone.utc).isoformat()})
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
        source_name = pdf.name
        try:
            data, warnings, pattern = extract_statement(
                pdf, args.bank, args.password, os.getenv("LLM_API_KEY", "EMPTY"),
                source_name=source_name)
        except KeyboardInterrupt:
            message = "Stopped by user; the best generated draft is kept in patterns/."
            append_file_log(source_name, message)
            append_agent_event(source_name, {"event": "run_stopped", "reason": "keyboard_interrupt",
                                             "finished_at": datetime.now(timezone.utc).isoformat()})
            save_run_artifacts(source_name, "stopped", error=message)
            print(f"STOPPED ({pdf.name}): {message}")
            return 130
        except (AgentError, requests.RequestException) as e:
            append_file_log(source_name, f"FAILED: {e}")
            append_agent_event(source_name, {"event": "run_failed", "error": str(e),
                                             "finished_at": datetime.now(timezone.utc).isoformat()})
            save_run_artifacts(source_name, "failed", error=str(e))
            print(f"FAILED ({pdf.name}): {e}")
            exit_code = 1
            continue
        except Exception as e:
            append_file_log(source_name, f"FAILED ({type(e).__name__}): {e}")
            append_agent_event(source_name, {"event": "run_failed",
                                             "error": f"{type(e).__name__}: {e}",
                                             "finished_at": datetime.now(timezone.utc).isoformat()})
            save_run_artifacts(source_name, "failed", error=f"{type(e).__name__}: {e}")
            print(f"FAILED ({pdf.name}): {type(e).__name__}: {e}")
            exit_code = 1
            continue
        paths = save_run_artifacts(source_name, "passed", data, warnings, pattern)
        for warning in warnings:
            print("WARNING:", warning)
        print(f"PASS ({pattern}): {len(data['xnsTransactions'])} transactions -> {paths['json']}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
