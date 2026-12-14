import re

def parse(pages):
    # Global column indices found from the first page's header
    col_idx = {}
    header_found = False
    
    transactions = []
    
    for page in pages:
        # If tables are present in the page data, we prioritize them as per instructions
        if "tables" in page and page["tables"]:
            table = page["tables"][0]
            if not header_found:
                # Identify columns from the first row of the table
                # Expected: ['Date', 'Details', 'Ref No./Cheque\nNo', 'Debit', 'Credit', 'Balance']
                if len(table) > 0 and isinstance(table[0], list):
                    h = table[0]
                    col_idx['date'] = 0
                    col_idx['details'] = 1
                    col_idx['ref'] = 2
                    col_idx['debit'] = 3
                    col_idx['credit'] = 4
                    col_idx['balance'] = 5
                    header_found = True
            
            # Process rows in the table
            for row in table:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                
                # Skip header row (already processed)
                if row[0] == 'Date':
                    continue
                
                date = row[col_idx['date']]
                details = row[col_idx['details']]
                ref = row[col_idx['ref']]
                debit = row[col_idx['debit']]
                credit = row[col_idx['credit']]
                balance = row[col_idx['balance']]
                
                # Determine Type and Amount
                amount = None
                trans_type = None
                
                if debit and debit != '-':
                    amount = debit
                    trans_type = "DR"
                elif credit and credit != '-':
                    amount = credit
                    trans_type = "CR"
                
                # Extract Ref/Cheque number
                cheque = None
                if ref and ref != '':
                    r_str = ref.replace('\n', ' ').strip()
                    if r_str and re.match(r'^[A-Z0-9]+$', r_str):
                        cheque = r_str
                
                if not cheque:
                    # Search in details for a long alphanumeric string that looks like a ref
                    # Filter for length > 10 to avoid short words like "SBI", "UPI"
                    matches = re.findall(r'[A-Z0-9]{10,}', details)
                    if matches:
                        cheque = matches[0]

                # Clean details for narration (replace newlines with spaces)
                narration = details.replace('\n', ' ').replace('\r', ' ').strip()
                
                # Build the transaction dict
                t = {
                    "date": date,
                    "narration": narration,
                    "cheque": cheque,
                    "amount": amount,
                    "balance": balance,
                    "type": trans_type
                }
                transactions.append(t)
                
    return transactions
