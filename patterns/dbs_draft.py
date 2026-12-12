import re

def parse(pages):
    rows = []
    for page in pages:
        if not page or "tables" not in page:
            continue
        for table in page["tables"]:
            if not table or len(table) < 2:
                continue
            # Detect if this table contains transaction data based on row content
            # Heuristic: Look for a row where col 0 is a date (DD/MM/YYYY) and col -2 or -1 are amounts
            header = table[0]
            has_valid_date = False
            amount_idx = -2
            balance_idx = -1
            
            # Scan first 5 rows to identify structure
            for i in range(min(5, len(table))):
                r = table[i]
                if r is None or len(r) == 0:
                    continue
                if isinstance(r[0], str) and re.match(r"^\d{2}/\d{2}/\d{4}", r[0]):
                    has_valid_date = True
                    break
            
            if not has_valid_date:
                continue
                
            # Validate amount column exists and has numeric content in a data row
            # Assume last non-empty column before balance is amount, or fixed index if pattern holds
            # Based on layout: ['Date', 'Narration', 'Amount', 'Dr/Cr', 'Balance']
            # We'll try indexes -2 and -1 for Amount and Balance
            
            for r in table[1:]:
                if r is None or len(r) == 0:
                    continue
                d = r[0]
                if not isinstance(d, str):
                    continue
                if not re.match(r"^\d{2}/\d{2}/\d{4}", d):
                    continue
                
                # Determine amount index: usually the column with currency digits before balance
                # Try standard positions: -2 and -1
                found_amount = False
                for a_idx in [-2, -1]:
                    if a_idx < 0:
                        a_val = r[a_idx]
                        if isinstance(a_val, str) and re.match(r"^\d{1,4}(,\d{3})*(\.\d{2})?$", a_val):
                            # Verify balance is next to it or it is the last col
                            if a_idx == len(r) - 1:
                                continue # Balance is here, look for amount before
                            # Check if next col is balance
                            b_val = r[a_idx+1]
                            if isinstance(b_val, str) and re.match(r"^\d{1,4}(,\d{3})*(\.\d{2})?$", b_val):
                                amount_idx = a_idx
                                balance_idx = a_idx + 1
                                found_amount = True
                                break
                
                if not found_amount:
                    # Fallback: try -2 and -1 specifically
                    a_val = r[-2] if len(r) > 1 else None
                    b_val = r[-1] if len(r) > 1 else None
                    
                    if isinstance(a_val, str) and isinstance(b_val, str):
                        amt_match = re.match(r"^\d{1,4}(,\d{3})*(\.\d{2})?$", a_val)
                        bal_match = re.match(r"^\d{1,4}(,\d{3})*(\.\d{2})?$", b_val)
                        if amt_match and bal_match:
                            amount_idx = -2
                            balance_idx = -1
                            found_amount = True
                            
                if not found_amount:
                    continue

                d_str = str(d)
                a_str = str(r[amount_idx])
                b_str = str(r[balance_idx])
                
                rows.append({
                    "date": d_str,
                    "narration": str(r[1]) if len(r) > 1 else "",
                    "cheque": None,
                    "amount": a_str.strip(),
                    "balance": b_str.strip(),
                    "type": None
                })
    return rows
