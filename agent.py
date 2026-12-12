#!/usr/bin/env python3
"""Qwen (on vLLM) writes patterns/<bank>_pattern_<n>.py. The agent runs it, checks it,
reuses it next time, and asks for a new one only when no saved pattern fits."""
import argparse
import ast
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
- Only copy text. Do not convert numbers or dates and do not work out debit or credit: the caller does that.
- Only `import re` is allowed. No try/except. No file or network access. Nothing hard-coded from this statement.
- Never include try/except; the validator rejects it.
- Read every page. Skip headers, opening balance, totals, summaries and footers.
- Inspect every row in each table for its header; a section title can appear before the header.
- Derive column positions from the header and check a data row before mapping values. Do not assume
  the header is table[0] or that a column has a fixed index.
- If the tables hold the transactions, use them and keep rows whose date cell contains a date.
- If there are no usable tables, parse the text line by line: a transaction starts at a line beginning with a
  date, narration may wrap onto following lines, and a row may be cut by a page break.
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


def latest_attempt_failure(log_path, attempt):
    log_text = log_path.read_text(encoding="utf-8")
    start = log_text.rfind(f"--- attempt {attempt}:")
    if start < 0:
        raise AgentError(f"Attempt {attempt} failure was not written to {log_path}.")
    end = log_text.find("\n--- attempt ", start + 1)
    if end < 0:
        end = log_text.find("\n--- new extraction run ---", start + 1)
    section = log_text[start:end if end >= 0 else len(log_text)]
    lines = section.splitlines()[1:]
    report = "\n".join(line for line in lines if not line.startswith("RL ")).strip()
    if not report:
        raise AgentError(f"Attempt {attempt} log entry in {log_path} is empty.")
    return report[:3000]


RL_ACTIONS = {
    "empty_parse": (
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
                     "validation_error": 0.0}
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
    reply = r.json()["choices"][0]["message"]["content"] or ""
    return re.sub(r"^.*?</think>", "", reply, flags=re.S)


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
    if any(isinstance(n, ast.Try) for n in ast.walk(tree)):
        return [], ["Remove every try/except block: it hides the real error."], []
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


def extract_statement(pdf, bank="", password=None, api_key="EMPTY", tries=8, max_tokens=None):
    """Return (data, warnings, pattern_name)."""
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
                break

        if txns is None:  # no saved pattern fits: ask the model for a new one
            final = folder / f"{slug}_pattern_{saved[-1][0] + 1 if saved else 1}.py"
            draft = folder / f"{slug}_draft.py"
            log = folder / f"{slug}_errors.log"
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
            start = [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content":
                      f"Write parse(pages) for this statement.\n\n{sample(pages)}{learning}"}]
            messages, errors = start, []
            attempt_history = []
            for attempt in range(1, tries + 1):
                print(f"{slug}: attempt {attempt}/{tries}, model is writing code...")
                reply = ask_llm(messages, max_tokens, api_key, min(0.2 + 0.1 * (attempt - 1), 0.8))
                draft.write_text(get_code(reply), encoding="utf-8")
                rows, errors, warn = check(draft, pages_file, pages, facts, name, code)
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
                report = latest_attempt_failure(log, attempt)
                print(report[:800])
                concise_report = report.split("Extracted layout:", 1)[0].strip()
                if concise_report and concise_report not in attempt_history:
                    attempt_history.append(concise_report[-600:])
                if attempt == tries:
                    continue
                if rows:
                    failure = f"{len(rows)} rows were accepted, then validation failed:\n{report}"
                elif errors and errors[0].startswith("parse() must return"):
                    failure = ("parse(pages) returned no usable transaction rows. Inspect the "
                               f"extracted layout below and rewrite the parser:\n{report}")
                else:
                    failure = ("No transaction rows passed validation. Fix the reported row issue "
                               f"and rewrite the parser:\n{report}")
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
                    {"role": "assistant", "content": f"```python\n{get_code(reply)}```"},
                    {"role": "user", "content": failure +
                                                "\n\nFix the parser and reply with the complete file."}]
            if txns is None:
                raise AgentError(f"FAILED after {tries} attempts. See patterns/{log.name} and "
                                 f"patterns/{draft.name}. Last error: {errors[0][:500]}")

    return {"xnsTransactions": txns}, warnings, pattern


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--bank", default="", help="only needed if there is no IFSC code")
    ap.add_argument("--password", default=os.getenv("PDF_PASSWORD"))
    ap.add_argument("--tries", type=int, default=8)
    args = ap.parse_args()
    try:
        data, warnings, pattern = extract_statement(
            args.pdf, args.bank, args.password, os.getenv("LLM_API_KEY", "EMPTY"), args.tries)
    except (AgentError, requests.RequestException) as e:
        sys.exit(str(e))
    out = ROOT / "output" / (Path(args.pdf).stem + ".json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    for w in warnings:
        print("WARNING:", w)
    print(f"PASS ({pattern}): {len(data['xnsTransactions'])} transactions -> {out}")


if __name__ == "__main__":
    main()
