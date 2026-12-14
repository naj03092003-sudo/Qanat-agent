import re

def parse(pages):
    rows, block = [], []
    for page in pages:
        lines = [x.strip() for x in page["text"].splitlines()]
        head = next((i + 1 for i, x in enumerate(lines) if "Narration" in x and "Balance" in x), 0)
        for line in lines[head:]:
            if not line or re.search(r"Page \d+ of \d+", line):
                continue
            m = re.search(r"(DEBIT|CREDIT)\s+(-?[\d,]+\.\d{2})\s+(-?[\d,]+\.\d{2})(?:\s+(\S+))?$", line)
            block.append(line[:m.start()] if m else line)
            if not m:
                continue
            text, block = " ".join(block), []
            date = re.search(r"\d{2}/\d{2}/\d{4}", text)
            times = list(re.finditer(r"\d{1,2}:\d{2}(?::\d{2})?\s*[ap]m", text))
            if date:
                narration = text[times[-1].end() if times else date.end():]
                rows.append({"date": date[0], "narration": re.sub(r"^\s*OTHERS\b", "", narration).strip(),
                             "cheque": m[4], "amount": m[2], "balance": m[3], "type": m[1]})
    return rows
