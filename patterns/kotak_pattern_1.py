import re

def parse(pages):
    transactions = []
    current_tx = None
    
    # Patterns to identify transaction lines and components
    # Date format: DD-MM-YYYY
    date_pattern = re.compile(r"^(\d{2}-\d{2}-\d{4})")
    
    # Pattern to match the end of a transaction line: Amount Balance
    # Amount: digits, optional comma, dot, two digits
    # Balance: digits, optional comma, dot, two digits, optional (Cr) or (Dr)
    end_pattern = re.compile(r"([\d,]+\.\d{2})\s+([\d,]+\.\d{2}(?:\((?:Cr|Dr)\))?)$")
    
    # Pattern to extract Cheque/Ref number from the middle part
    # Looks for patterns like UPI-XXXXXXXX or similar alphanumeric codes
    ref_pattern = re.compile(r"([A-Z0-9\-]+\d{6,})")

    for page in pages:
        text = page.get("text", "")
        lines = text.splitlines()
        
        for line in lines:
            line = line.strip()
            
            # Check if this line starts a new transaction
            if date_pattern.match(line):
                # If we have a pending transaction, save it
                if current_tx:
                    transactions.append(current_tx)
                
                # Try to match the full line structure: Date [Narration] [Ref] [Amount] [Balance]
                # We use a regex that captures Date, Middle (Narration+Ref), Amount, Balance
                # The middle part can contain spaces, so we match greedily between Date and the last two fields
                full_match = re.match(r"^(\d{2}-\d{2}-\d{4})\s+(.*?)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2}(?:\((?:Cr|Dr)\))?)$", line)
                
                if full_match:
                    date = full_match.group(1)
                    middle = full_match.group(2)
                    amount = full_match.group(3)
                    balance = full_match.group(4)
                    
                    # Extract Cheque/Ref from the middle part
                    ref_match = ref_pattern.search(middle)
                    if ref_match:
                        cheque = ref_match.group(1)
                        narration = middle[:ref_match.start()]
                    else:
                        # If no specific ref pattern found, assume the whole middle is narration
                        # or try to find the last token that looks like a ref
                        tokens = middle.split()
                        if tokens:
                            last_token = tokens[-1]
                            if re.match(r"[A-Z0-9\-]+\d{6,}", last_token):
                                cheque = last_token
                                narration = " ".join(tokens[:-1])
                            else:
                                narration = middle
                                cheque = None
                        else:
                            narration = middle
                            cheque = None
                    
                    current_tx = {
                        "date": date,
                        "narration": narration,
                        "cheque": cheque,
                        "amount": amount,
                        "balance": balance,
                        "type": None
                    }
                else:
                    # If the line starts with a date but doesn't match the expected format,
                    # it might be a header or malformed. Skip it to avoid breaking the flow.
                    # However, if it's a continuation of a previous transaction that got cut?
                    # The prompt says "A transaction starts at a line beginning with a date".
                    # So if it starts with date, it's a new transaction. If parsing fails, we skip.
                    pass
            
            elif current_tx:
                # This line belongs to the current transaction narration
                # Check if it's a footer/stop keyword or a new transaction start
                is_stop = False
                
                # Check for new transaction start (date at beginning)
                if date_pattern.match(line):
                    transactions.append(current_tx)
                    current_tx = None
                    is_stop = True
                
                # Check for common footer/summary keywords
                footer_keywords = [
                    "B/F", "Opening Balance", "Total", "Summary", 
                    "Statement Summary", "Page", "of", "Branch Address",
                    "MICR Code", "IFSC Code", "Branch Phone No.", "Currency",
                    "Account No", "Cust.Reln.No", "Period", "Nominee Registered",
                    "HARYANA,INDIA", "PANIPAT-132103", "ROYAL-II", "Date Narration"
                ]
                
                for kw in footer_keywords:
                    if kw in line:
                        is_stop = True
                        break
                
                if not is_stop and line:
                    current_tx["narration"] += " " + line
            
            else:
                # Not in a transaction, check if it's a header line
                if "Date Narration" in line or "Chq/Ref" in line:
                    pass # Just ignore headers

    # Append the last transaction
    if current_tx:
        transactions.append(current_tx)

    return transactions
