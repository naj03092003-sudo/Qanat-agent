import re

def parse(pages):
    rows = []
    header_idx = None
    date_idx = None
    detail_idx = None
    debit_idx = None
    credit_idx = None
    balance_idx = None

    for page in pages:
        if "tables" in page:
            for t in page["tables"]:
                if header_idx is None and isinstance(t, list) and len(t) > 0:
                    header = t[0]
                    if isinstance(header, str):
                        header_idx = 0
                        date_idx = header.find("Date")
                        detail_idx = header.find("Details")
                        debit_idx = header.find("Debit")
                        credit_idx = header.find("Credit")
                        balance_idx = header.find("Balance")
                if header_idx is not None and isinstance(t, list) and len(t) > 1:
                    r = t[1]
                    if isinstance(r, list) and len(r) > max(date_idx, detail_idx, debit_idx, credit_idx, balance_idx):
                        d = r[date_idx].strip() if date_idx >= 0 else ""
                        det = r[detail_idx].strip() if detail_idx >= 0 else ""
                        deb = r[debit_idx].strip() if debit_idx >= 0 else ""
                        cred = r[credit_idx].strip() if credit_idx >= 0 else ""
                        bal = r[balance_idx].strip() if balance_idx >= 0 else ""
                        if d and det and (deb or cred) and bal:
                            rows.append({
                                "date": d,
                                "narration": det,
                                "cheque": None,
                                "amount": deb if deb else cred,
                                "balance": bal,
                                "type": "DR" if deb else "CR"
                            })
        if "text" in page:
            lines = page["text"].splitlines()
            for i, line in enumerate(lines):
                line = line.strip()
                if not line: continue
                m = re.match(r"^(\d{2}\s+\w{3}\s+\d{4})\s+(.*?)\s+(-?\d+\.?\d*)\s+(-?\d+\.?\d*)$", line)
                if m:
                    d, det, deb, bal = m.groups()
                    if d and det and (deb != "-" or bal != "-") and bal != "-":
                        rows.append({
                            "date": d,
                            "narration": det,
                            "cheque": None,
                            "amount": deb if deb != "-" else bal,
                            "balance": bal,
                            "type": "DR" if deb != "-" else "CR"
                        })
                elif line.startswith("Date Details") or line.startswith("Statement Summary") or line.startswith("Opening Balance"):
                    pass
                elif rows and line and not line.startswith("Date Details"):
                    if rows[-1]["narration"]:
                        rows[-1]["narration"] += " " + line
    return rows
