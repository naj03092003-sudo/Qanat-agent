"""Bank-independent code: turn the rows found by a pattern into JSON and check them. No LLM."""
import re
from datetime import datetime

NUM = r"-?[\d,]+\.\d{2}"
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y",
                "%d %b %Y", "%d-%b-%Y", "%d %b %y", "%d-%b-%y", "%d %B %Y", "%Y-%m-%d")


def money(value):
    """'11,42,857.51', '18,539.02(Cr)', '500.00 Dr' -> signed float (Dr is negative) or None."""
    s = re.sub(r"INR|Rs\.?|[₹,\s]", "", str(value or ""), flags=re.I)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\(?(cr|dr)?\.?\)?", s, re.I)
    if not m:
        return None
    n = float(m[1])
    return -abs(n) if (m[2] or "").lower() == "dr" else n


def date(value):
    s = " ".join(str(value or "").split())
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
    find("closing", rf"balance\s+carried\s+forward\s*:?\s*{currency}{side}")
    for key, word in (("debit", "(?:Withdrawal|Debit)"), ("credit", "(?:Deposit|Credit)")):
        find(key, rf"Total {word}(?:\s+Amount)?\s*:?\s*({NUM})")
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
    for i, line in enumerate(lines):
        if balance_text and balance_text in line:
            return "\n".join(lines[max(0, i - 10):i + 13])
    return ""


def build(rows, pages, facts, bank_name, bank_code):
    """Return (transactions, errors, warnings). No errors means the pattern passed."""
    errors, warnings, txns = [], [], []
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return [], ["parse() must return a non-empty list of dicts."], []
    first, last = date(rows[0].get("date")), date(rows[-1].get("date"))
    if first and last and first > last:  # newest-first statement
        rows = rows[::-1]

    previous, previous_text = facts.get("opening"), None
    for i, r in enumerate(rows, 1):
        when, amount, balance = date(r.get("date")), money(r.get("amount")), money(r.get("balance"))
        narration = " ".join(str(r.get("narration") or "").split())
        if not when or amount is None or balance is None or not narration:
            errors.append(f"Row {i}: date, narration, amount or balance is missing or unreadable: {r}")
            if len(errors) >= 5:
                break
            continue
        amount = abs(amount)
        kind = str(r.get("type") or "").strip().upper()[:2]
        if previous is None:
            if kind not in ("DR", "CR"):
                errors.append("No opening balance in the statement, so row 1 needs type 'DR' or 'CR'.")
                break
            change = amount if kind == "CR" else -amount
        else:
            change = round(balance - previous, 2)
            if abs(abs(change) - amount) > 0.01 or (kind in ("DR", "CR") and (kind == "CR") != (change > 0)):
                errors.append(
                    f"Row {i}: previous balance {previous}, this balance {balance}, so the change is "
                    f"{change}, but amount={amount} type={kind or None}. A row was skipped or a column "
                    f"is wrong. Row you returned: {r}\nNearby statement text around the row:\n"
                    f"{context(pages, previous_text or str(r.get('balance')))}")
                break
        previous, previous_text = balance, str(r.get("balance"))
        txns.append({
            "bank": bank_name, "bankCode": bank_code, "xnsDate": when.strftime("%d/%m/%Y"),
            "narration": narration, "chequeNo": str(r.get("cheque") or "").strip() or None,
            "debits": amount if change < 0 else None,
            "credits": amount if change >= 0 else None,
            "balance": balance, "category": None, "remarks": None})
    if errors:
        return txns, errors, warnings

    for key, field in (("debit", "debits"), ("credit", "credits")):
        values = [t[field] for t in txns if t[field] is not None]
        if key in facts and abs(sum(values) - facts[key]) > 0.01:
            errors.append(f"Total {field} is {sum(values):.2f}, statement says {facts[key]:.2f}")
        if key + "_count" in facts and len(values) != facts[key + "_count"]:
            errors.append(f"{len(values)} {field} rows, statement says {facts[key + '_count']}")
    if "closing" in facts and abs(txns[-1]["balance"] - facts["closing"]) > 0.01:
        errors.append(f"Last balance is {txns[-1]['balance']}, closing balance is {facts['closing']}; "
                      "rows at the end are missing")
    if not {"closing", "debit", "credit"} & set(facts):
        warnings.append("The statement prints no totals or closing balance, so missing rows at the "
                        "very end cannot be detected.")
    return txns, errors, warnings
