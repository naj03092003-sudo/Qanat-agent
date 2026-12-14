"""Bank-independent code: turn the rows found by a pattern into JSON and check them. No LLM."""
import re
from datetime import datetime

NUM = r"-?[\d,]+\.\d{2}"
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y",
                "%d %b %Y", "%d-%b-%Y", "%d %b, %Y", "%d %b %y", "%d-%b-%y",
                "%d %B %Y", "%b %d, %Y", "%Y-%m-%d", "%Y/%m/%d")


def money(value):
    """'11,42,857.51', '18,539.02(Cr)', '500.00 Dr' -> signed float (Dr is negative) or None."""
    raw = str(value or "").strip().replace("\u2212", "-")
    if raw.startswith("(") and raw.endswith(")") and re.fullmatch(r"\([\d,.\s₹$€£+]+\)", raw):
        raw = "-" + raw[1:-1]
    s = re.sub(r"INR|SGD|USD|EUR|GBP|Rs\.?|[₹$€£,\s]", "", raw, flags=re.I)
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\(?(cr|dr)?\.?\)?", s, re.I)
    if not m:
        return None
    n = float(m[1])
    return -abs(n) if (m[2] or "").lower() == "dr" else n


def date(value):
    """Accept the date as printed, including a trailing time or a line break inside it."""
    s = " ".join(str(value or "").split())
    s = re.sub(r"(?<=[-/.])\s+|\s+(?=[-/.])", "", s)
    s = re.sub(r"(?:T|\s+)\d{1,2}:\d{2}.*$", "", s)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def pdf_facts(pages):
    """Opening/closing balance, totals and counts printed in the statement."""
    text = "\n".join(p["text"] for p in pages)
    facts = {}

    def find(key, pattern):
        m = re.search(pattern, text, re.I)
        if m and key not in facts:
            facts[key] = money("".join(m.groups(default="")))

    side = rf"({NUM})(\s*\(?(?:Cr|Dr)\b\)?)?"
    currency = r"(?:[A-Z]{3})?\s*"
    find("opening", rf"opening\s+balance\s*:?\s*{currency}{side}")
    find("opening", rf"balance\s+brought\s+forward\s*:?\s*{currency}{side}")
    find("opening", rf"\bB/F\s+{side}")
    find("closing", rf"closing\s+balance\s*:?\s*{currency}{side}")
    total = re.search(rf"total\s+balance\s+carried\s+forward(?:\s+in\s+[A-Z]{{3}})?\s*:?\s*"
                      rf"({NUM})\s+({NUM})\s+({NUM})", text, re.I)
    if total:  # total withdrawals, total deposits, final balance
        facts["debit"], facts["credit"], facts["closing"] = map(money, total.groups())
    carried = re.findall(rf"balance\s+carried\s+forward\s*:?\s*{currency}{side}", text, re.I)
    if carried and "closing" not in facts:  # every page prints one: the last is the closing
        facts["closing"] = money("".join(carried[-1]))
    for key, word in (("debit", "(?:Withdrawal|Debit)"), ("credit", "(?:Deposit|Credit)")):
        find(key, rf"Total {word}(?:\s+Amount)?\s*:?\s*{currency}({NUM})")
        m = re.search(rf"{word} Count\s*:?\s*(\d+)", text, re.I)
        if m:
            facts[key + "_count"] = int(m[1])
    for page in pages:
        for table in page["tables"]:
            for row in table:
                cells = [c or "" for c in row]
                if any("TRANSACTION TOTAL" in c.upper() for c in cells):
                    for c in cells:  # a total can wrap mid-number
                        m = re.fullmatch(rf"({NUM})/({NUM})", re.sub(r"\s", "", c))
                        if m:
                            facts["debit"], facts["credit"] = money(m[1]), money(m[2])
    return facts


def context(pages, balance_text):
    """Nearby page text before and after a balance, so skipped rows are visible."""
    lines = "\n".join(p["text"] for p in pages).splitlines()
    needle = " ".join(str(balance_text or "").split())
    for i, line in enumerate(lines):
        if balance_text and (balance_text in line or (needle and needle in " ".join(line.split()))):
            return "\n".join(lines[max(0, i - 6):i + 8])
    return ""


def _is_dues_ledger(pages):
    """True for loan/dues ledgers (e.g. 'NET DUES') where DR increases dues and CR decreases them."""
    text = "\n".join(p["text"] for p in pages)
    return bool(re.search(r"\bNET\s+DUES\b", text, re.I))


def build(rows, pages, facts, bank_name, bank_code):
    """Return (transactions, errors, warnings). No errors means the pattern passed."""
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return [], ["parse() must return a non-empty list of dicts."], []
    first, last = date(rows[0].get("date")), date(rows[-1].get("date"))
    if first and last and first > last:  # newest-first statement
        rows = rows[::-1]
    dues_ledger = _is_dues_ledger(pages)
    result = _check(rows, pages, facts, bank_name, bank_code, dues_ledger=dues_ledger)
    if result[1] and first and first == last:  # one-day statement: order may be newest-first
        other = _check(rows[::-1], pages, facts, bank_name, bank_code, dues_ledger=dues_ledger)
        if not other[1]:
            return other
    return result


def _check(rows, pages, facts, bank_name, bank_code, dues_ledger=False):
    errors, warnings, txns = [], [], []
    previous, previous_text = facts.get("opening"), None
    for i, r in enumerate(rows, 1):
        when, amount, balance = date(r.get("date")), money(r.get("amount")), money(r.get("balance"))
        narration = " ".join(str(r.get("narration") or "").split())
        if not when or amount is None or balance is None or not narration:
            errors.append(f"Row {i}: date, narration, amount or balance is missing or unreadable: {r}")
            break  # later rows cannot be chained past a bad one
        amount = abs(amount)
        kind = str(r.get("type") or "").strip().upper().rstrip(".")
        kind = {"DEBIT": "DR", "CREDIT": "CR", "DR": "DR", "CR": "CR"}.get(kind, "")
        if previous is None:
            if kind not in ("DR", "CR"):
                errors.append("No opening balance in the statement, so row 1 needs type 'DR' or 'CR'.")
                break
            change = (amount if kind == "DR" else -amount) if dues_ledger else (
                amount if kind == "CR" else -amount)
        else:
            change = round(balance - previous, 2)
            expected_positive = (kind == "DR") if dues_ledger else (kind == "CR")
            sign_mismatch = amount > 0.01 and kind in ("DR", "CR") and expected_positive != (change > 0)
            if abs(abs(change) - amount) > 0.01 or sign_mismatch:
                errors.append(
                    f"Row {i}: previous balance {previous}, this balance {balance}, so the change is "
                    f"{change}, but amount={amount} type={kind or None}. A row was skipped or a column "
                    f"is wrong. Row you returned: {r}\nNearby statement text:\n"
                    f"{context(pages, previous_text or str(r.get('balance')))}")
                break
        previous, previous_text = balance, str(r.get("balance"))
        is_debit = (kind == "DR") if (amount <= 0.01 and kind in ("DR", "CR")) else (
            change > 0 if dues_ledger else change < 0
        )
        txns.append({
            "bank": bank_name, "bankCode": bank_code, "xnsDate": when.strftime("%d/%m/%Y"),
            "narration": narration, "chequeNo": str(r.get("cheque") or "").strip() or None,
            "debits": amount if is_debit else None,
            "credits": amount if not is_debit else None,
            "balance": balance, "category": None, "remarks": None})
    if errors:
        return txns, errors, warnings

    for key, field in (("debit", "debits"), ("credit", "credits")):
        values = [t[field] for t in txns if t[field] is not None]
        total_val = round(sum(values), 2)
        if key in facts and abs(total_val - facts[key]) > 0.01:
            errors.append(f"Total {field} is {total_val:.2f}, statement says {facts[key]:.2f}")
        if key + "_count" in facts and len(values) != facts[key + "_count"]:
            errors.append(f"{len(values)} {field} rows, statement says {facts[key + '_count']}")
    if "closing" in facts and abs(txns[-1]["balance"] - facts["closing"]) > 0.01:
        errors.append(f"Last balance is {txns[-1]['balance']}, closing balance is {facts['closing']}; "
                      "rows at the end are missing")
    if not {"closing", "debit", "credit"} & set(facts):
        warnings.append("The statement prints no totals or closing balance, so missing rows at the "
                        "very end cannot be detected.")
    return txns, errors, warnings
