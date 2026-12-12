import re

def parse(pages):
    rows = []
    FIRST = re.compile(r"^(\d{2}-\d{2}-\d{4})\s+(.*?)\s*([\d,]+\.\d{2})\s+([\d,]+\.\d{2}\((?:Cr|Dr)\))$")
    for page in pages:
        current = None
        for line in page["text"].splitlines():
            line = line.strip()
            if not line:
                continue
            m = FIRST.match(line)
            if m:
                date, middle, amount, balance = m.groups()
                ref_match = re.search(r"([A-Z]+-?\d{6,})$", middle)
                ref = ref_match.group(1) if ref_match else None
                narration = middle[:ref_match.start()] if ref_match else middle
                current = {"date": date, "narration": narration, "cheque": ref, "amount": amount, "balance": balance, "type": None}
                rows.append(current)
            elif line.startswith(("Statement Summary", "Opening Balance")):
                current = None
            elif current and line:
                current["narration"] += " " + line
    return rows
