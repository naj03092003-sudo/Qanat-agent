import re

def parse(pages):
    rows = []
    current = None
    for page in pages:
        text = page.get("text", "")
        lines = text.splitlines()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            # Skip headers, footers, and balance lines that reset context
            if line.startswith(("Balance Brought Forward", "Balance Carried Forward", "Total Balance", "Transaction Details", "Page")):
                current = None
                continue
            # Match date, description, amount, balance on a single line
            m = re.match(r"^(\d{2}/\d{2}/\d{4})\s+(.*?)\s+([\d,]+\.?\d*)\s+([\d,]+\.?\d*)$", line)
            if m:
                date, desc, amt, bal = m.groups()
                # If we already have a current transaction, append description to it
                if current:
                    current["narration"] += " " + desc
                else:
                    # Extract cheque/ref number if present in description
                    ref = re.search(r"\d{6,}", desc)
                    current = {"date": date, "narration": desc[:ref.start()] if ref else desc,
                               "cheque": ref.group() if ref else None, "amount": amt,
                               "balance": bal, "type": None}
                    rows.append(current)
                # Reset current after a complete transaction line is found to avoid merging
                current = None
            elif current and line:
                # Append wrapped lines to the current transaction
                current["narration"] += " " + line
    return rows
