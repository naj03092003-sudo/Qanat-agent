import re

def parse(pages):
    rows = []
    current = None
    header_re = re.compile(r"(?:\w+\s+)+Date\s*\(\d{2}/\d{2}/\d{4}\)")
    
    for page in pages:
        text = page.get("text", "")
        if header_re.search(text):
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if not line.strip(): continue
                m = re.match(r"(\d{2}/\d{2}/\d{4})\s+(.*?)\s*(\d{2},\d{4},\d{2})\s*(\d{2},\d{4},\d{2})$", line)
                if m:
                    date, mid, amt, bal = m.groups()
                    ref = re.search(r"\d{6,}", mid)
                    current = {"date": date, "narration": mid[:ref.start()] if ref else mid,
                               "cheque": ref.group() if ref else None, "amount": amt, "balance": bal, "type": None}
                    rows.append(current)
                    continue
                if current and line.strip():
                    current["narration"] += " " + line.strip()
        if "S.NO" in str(page.get("tables", [])):
            for tbl in page.get("tables", []):
                for r in tbl:
                    if r and len(r) > 4:
                        d = r[1]
                        if re.match(r"\d{2}/\d{2}/\d{4}", d):
                            curr = {"date": d, "narration": r[3], "cheque": r[7], 
                                   "amount": r[4], "balance": r[6], "type": r[5].strip()}
                            rows.append(curr)
    return rows
