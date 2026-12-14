import re

def parse(pages):
    rows = []
    current = None
    last_balance = None
    for page in pages:
        text = page.get("text", "")
        lines = text.splitlines()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith(("Balance Brought Forward", "Balance Carried Forward", "Total Balance")):
                current = None
                continue
            if line.startswith(("Transaction Details", "Page")):
                current = None
                continue
            m = re.match(r"^(\d{2}/\d{2}/\d{4})\s+(.+?)\s+([\d,]+\.?\d*)\s+([\d,]+\.?\d*)$", line)
            if m:
                date, desc, amt, bal = m.groups()
                amt = amt.replace(",", "")
                bal = bal.replace(",", "")
                if last_balance is not None:
                    if float(bal) != (last_balance + float(amt) if "Deposit" in desc or "Interest" in desc else last_balance - float(amt)):
                        current = None
                last_balance = bal
                current = {"date": date, "narration": desc, "cheque": None, "amount": amt, "balance": bal, "type": None}
                rows.append(current)
                continue
            if current and line:
                current["narration"] += " " + line
    return rows
