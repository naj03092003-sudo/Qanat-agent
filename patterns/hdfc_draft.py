import re

def parse(pages):
    rows = []
    in_transaction_table = False
    header = None

    for page in pages:
        tables = page.get("tables", [])
        
        for table in tables:
            if not table:
                continue
            
            if table[0] == "TRANSACTIONS":
                in_transaction_table = True
                header = table[1]
                continue
            
            if not in_transaction_table or not header:
                continue
            
            # Verify header has expected columns
            try:
                idx_date = header.index("Value Date")
                idx_narr = header.index("Narration")
                idx_type = header.index("Type")
                idx_amt = header.index("Amount")
                idx_bal = header.index("Current Balance")
            except ValueError:
                continue
            
            # Process data rows
            for row in table[2:]:
                if not row:
                    continue
                
                # Ensure row is long enough to access all columns
                max_len = max(idx_date, idx_narr, idx_type, idx_amt, idx_bal)
                if len(row) <= max_len:
                    continue
                
                date = row[idx_date]
                if not date:
                    continue
                
                narration = row[idx_narr]
                type_val = row[idx_type]
                amount = row[idx_amt]
                balance = row[idx_bal]
                
                # Extract cheque/ref from narration
                ref_match = re.search(r"([A-Z]{3,}-?\d{6,})", narration)
                cheque = ref_match.group(1) if ref_match else None
                
                rows.append({
                    "date": date,
                    "narration": narration,
                    "cheque": cheque,
                    "amount": amount,
                    "balance": balance,
                    "type": type_val
                })
            
            in_transaction_table = False
            header = None
    
    return rows
