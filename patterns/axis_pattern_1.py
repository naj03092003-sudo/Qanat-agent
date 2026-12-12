import re

def parse(pages):
    rows = []
    for page in pages:
        tables = page.get("tables", [])
        for table in tables:
            if not table or len(table) < 1:
                continue
            header = table[0]
            # Normalize header cells: remove newlines and strip whitespace
            norm_header = [h.replace('\n', ' ').replace('-', '').strip() if h else '' for h in header]
            
            # Find column indices based on normalized header
            idx_date = -1
            idx_part = -1
            idx_amt = -1
            idx_bal = -1
            idx_cr = -1
            idx_chq = -1
            
            for i, h in enumerate(norm_header):
                h_upper = h.upper()
                if 'DATE' in h_upper and 'VALUE' not in h_upper:
                    idx_date = i
                elif 'PARTICULARS' in h_upper or 'DETAILS' in h_upper:
                    idx_part = i
                elif 'AMOUNT' in h_upper:
                    idx_amt = i
                elif 'BALANCE' in h_upper:
                    idx_bal = i
                elif 'CREDIT' in h_upper or ('DEBIT' in h_upper and 'CREDIT' in h_upper):
                    # If both exist, usually it's one cell with "DR", another with "CR", or one split.
                    # Based on sample: header has 'Debit/Credit'. So just match Debit/Credit.
                    if 'DEBIT/CREDIT' in h_upper or ('DEBIT' in h_upper and 'CREDIT' in h_upper):
                        idx_cr = i
                    elif 'DEBIT' in h_upper:
                        # Fallback if split into two columns, pick the one present
                        if idx_cr == -1:
                            idx_cr = i
                elif 'CHEQUE' in h_upper:
                    idx_chq = i
            
            if idx_date == -1 or idx_part == -1 or idx_amt == -1 or idx_bal == -1:
                continue

            # Iterate data rows (skip header)
            for i in range(1, len(table)):
                row = table[i]
                if len(row) <= max(idx_date, idx_part, idx_amt, idx_bal, idx_cr, idx_chq):
                    continue
                
                d = row[idx_date]
                # Check if cell looks like a date (dd/mm/yyyy)
                if not d or not re.search(r'\d{2}/\d{2}/\d{4}', d):
                    continue
                
                p = row[idx_part] if idx_part < len(row) else ''
                a = row[idx_amt] if idx_amt < len(row) else ''
                b = row[idx_bal] if idx_bal < len(row) else ''
                
                # Handle Debit/Credit column
                c = None
                if idx_cr < len(row):
                    cr_val = row[idx_cr].strip().upper()
                    if cr_val in ('DR', 'DEBIT', 'CR', 'CREDIT', 'DEBIT', 'CR/DEBIT'):
                        c = cr_val.split()[0] if cr_val.split() else cr_val
                        if c.upper() == 'DR': c='DR'
                        elif c.upper() == 'CR': c='CR'
                    elif cr_val:
                        # Sometimes "DR" and "CR" are separate columns or formatted weirdly
                        # If the cell contains "DR", take it. If "CR", take it.
                        if 'DR' in cr_val: c='DR'
                        elif 'CR' in cr_val: c='CR'
                
                q = row[idx_chq] if idx_chq < len(row) else None
                
                rows.append({
                    "date": d,
                    "narration": p,
                    "cheque": q,
                    "amount": a,
                    "balance": b,
                    "type": c
                })
    
    return rows
