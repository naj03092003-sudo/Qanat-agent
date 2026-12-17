import re

def parse(pages):
    rows = []
    current = None
    # Regex: Date(dd/mm/yyyy) + Particulars + Amount(1,23,456.78) + Type(CR/DR) + Balance(8,90,123.45)
    # Note: Amount and Balance use Indian comma format (1,23,456.78).
    # Date format is strictly dd/mm/yyyy in the provided samples.
    TX_RE = re.compile(r"^(\d{2}/\d{2}/\d{4})\s+(.*?)\s+([\d,]+\.\d{2})\s+(CR|DR)\s+([\d,]+\.\d{2})\s*$")
    
    for page in pages:
        # Check if page has tables with data (ignoring headers)
        if page.get("tables"):
            for t in page["tables"]:
                for r in t:
                    # r is a list of cells
                    if len(r) >= 7 and r[1] and r[1].strip(): # Date column index 1
                        d = r[1].strip()
                        if not re.match(r"^\d{2}/\d{2}/\d{4}$", d): continue
                        # Amount is index 4, Type index 5, Balance index 6
                        amt = r[4].strip()
                        typ = r[5].strip()
                        bal = r[6].strip()
                        if not amt or not typ or not bal: continue
                        
                        narr = r[3].strip() if r[3] else ""
                        chk = r[7].strip() if len(r) > 7 and r[7] else None
                        
                        current = {
                            "date": d,
                            "narration": narr,
                            "cheque": chk,
                            "amount": amt,
                            "balance": bal,
                            "type": typ
                        }
                        rows.append(current)
                        current = None
        else:
            for line in page["text"].splitlines():
                line = line.strip()
                if not line: continue
                
                # Stop on headers/footers if we have a pending transaction
                if current and line.startswith(("S.NO", "Date", "Opening Balance", "To", "Statement")):
                    current = None
                    continue
                
                m = TX_RE.match(line)
                if m:
                    date, narr, amt, typ, bal = m.groups()
                    # Extract cheque number if present at end of narration (optional in regex)
                    # The sample lines show cheque number after balance? No, sample:
                    # "10 15/04/2026 ... 1,28,308.00 CR 8,05,621.51 102965 ..."
                    # The regex above stops at balance. We need to capture the rest as cheque/branch if needed,
                    # but the prompt asks for specific fields. The sample shows cheque number AFTER balance.
                    # Let's adjust regex to capture the rest as cheque if it looks like a number.
                    
                    # Re-matching to get the tail
                    tail = line[m.end():].strip()
                    chk = None
                    if tail and re.match(r"^\d{6,}$", tail):
                        chk = tail
                    
                    current = {
                        "date": date,
                        "narration": narr,
                        "cheque": chk,
                        "amount": amt,
                        "balance": bal,
                        "type": typ
                    }
                    rows.append(current)
                    current = None
                elif current and line:
                    current["narration"] += " " + line
    return rows
