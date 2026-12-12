import re

def parse(pages):
    rows = []
    current = None
    first_date_idx = None
    for page in pages:
        for t in page.get("tables", []):
            for i, r in enumerate(t):
                if isinstance(r, list) and len(r) >= 3:
                    d = r[1] if r[1] else r[2]
                    if re.match(r"^\d{2}/\d{2}/\d{4}$", d):
                        if first_date_idx is None: first_date_idx = i
                        if first_date_idx and i > first_date_idx: break
            continue
        for line in page.get("text", "").splitlines():
            m = re.match(r"^(\d{2}/\d{2}/\d{4})\s+(\d{2}/\d{2}/\d{4})\s+(.+?)\s+([\d,]+\.\d{2})\s+([DR|CR])\s+([\d,]+\.\d{2})\s+", line)
            if m:
                date, val, narr, amt, typ, bal = m.groups()
                if not current: current = {}
                current["date"] = date
                current["narration"] = narr.strip()
                current["cheque"] = None
                current["amount"] = amt
                current["balance"] = bal
                current["type"] = typ
                rows.append(current)
                current = None
            elif current and line.strip():
                current["narration"] += " " + line.strip()
    return rows
