import re

def parse(pages):
    rows = []
    current = None
    pattern = re.compile(r"^(\d{2}-\d{2}-\d{4})\s+(.*?)\s*([\d,]+\.\d{2})\s+([\d,]+\.\d{2}\(Cr\))$")
    
    for page in pages:
        text = page.get("text", "")
        lines = text.splitlines()
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Detect new page header (starts with account holder name usually)
            if line.startswith("MOHIT"):
                current = None
                continue
                
            m = pattern.match(line)
            if m:
                date, middle, amount, balance = m.groups()
                ref_match = re.search(r"[A-Z]+-\d{6,}", middle)
                narration = middle[:ref_match.end()] if ref_match else middle
                ref = ref_match.group(0) if ref_match else None
                
                current = {
                    "date": date,
                    "narration": narration,
                    "cheque": ref,
                    "amount": amount,
                    "balance": balance,
                    "type": None
                }
                rows.append(current)
                continue
            
            # If we have a current transaction, append to narration
            if current and line and not line.startswith("MOHIT"):
                current["narration"] += " " + line
            
    return rows
