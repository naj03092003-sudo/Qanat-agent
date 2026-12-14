import re

def parse(pages):
    transactions = []
    current = None
    
    # Regex to match a transaction start line: Date Description Amount Balance
    # Date: DD/MM/YYYY
    # Description: Text (may contain spaces)
    # Amount: Number (may have commas)
    # Balance: Number (may have commas)
    # Pattern: ^Date\s+Desc\s+Amount\s+Balance$
    line_pattern = re.compile(r"^(\d{2}/\d{2}/\d{4})\s+(.+?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})$")
    
    # Pattern to detect footer/summary lines to stop narration
    footer_pattern = re.compile(r"^(?:Balance\s+(?:Carried\s+)?Forward|Total\s+Balance\s+Carried\s+Forward|Transaction\s+Details\s+as\s+of|Page\s+\d+\s+of\s+\d+|CURRENCY:|Account\s+No\.|Statement\s+Summary|Opening\s+Balance|NETS|PAYNOW|OTHER|GIRO|Interest\s+Earned|SGD\s+\d+)", re.IGNORECASE)
    
    # Pattern to detect if a line is a header row (contains column names)
    header_pattern = re.compile(r"Date\s+Description\s+Withdrawal\s*\(\-\)\s+Deposit\s*\(\+\)\s+Balance", re.IGNORECASE)

    for page in pages:
        text = page.get("text", "")
        lines = text.splitlines()
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            # Check if this is a footer or summary line that resets context
            if footer_pattern.search(line):
                current = None
                continue
            
            # Check if this is a header row
            if header_pattern.search(line):
                continue
            
            # Check if this is an opening balance line (e.g., "Balance Brought Forward SGD 13,311.67")
            if line.startswith("Balance Brought Forward") or line.startswith("Balance Carried Forward"):
                current = None
                continue
            
            # Try to match transaction start
            m = line_pattern.match(line)
            if m:
                date_str = m.group(1)
                desc = m.group(2)
                amount_str = m.group(3)
                balance_str = m.group(4)
                
                # Determine Type (DR/CR)
                # In this text layout, there is no explicit DR/CR column visible in the raw text lines 
                # (unlike the table which has empty strings for the other column).
                # The instruction says "Use the printed DR/CR field...". Since it's not printed in the text lines,
                # we set it to None.
                trans_type = None
                
                # Construct the transaction
                current = {
                    "date": date_str,
                    "narration": desc,
                    "cheque": None,
                    "amount": amount_str,
                    "balance": balance_str,
                    "type": trans_type
                }
                transactions.append(current)
                
                # Check for cheque number in description
                # Pattern: [A-Z]+-\d{6,} or similar
                ref_match = re.search(r"([A-Z]+-?\d{6,})", desc)
                if ref_match:
                    current["cheque"] = ref_match.group(1)
                
            else:
                # This line is part of the narration of the current transaction
                if current is not None:
                    # Check if this line looks like a new transaction start (date)
                    # If it starts with a date, it's a new transaction.
                    # However, our main loop handles the start of a transaction via `line_pattern`.
                    # If we are here, it means `line_pattern` did NOT match.
                    # So it must be a continuation line.
                    # But we must ensure it's not a footer line that should stop narration.
                    if footer_pattern.search(line):
                        current = None
                    else:
                        current["narration"] += " " + line
                else:
                    # No active transaction, ignore
                    pass

    return transactions
