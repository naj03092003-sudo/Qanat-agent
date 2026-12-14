import re

def parse(pages):
    rows = []
    first_date = re.compile(r"^\d{2}-\d{2}-\d{4}")
    amount_pat = re.compile(r"^[\d,]+\.?\d*[\d\.]$")
    curr = None
    
    # Known footer/header triggers to reset context
    reset_keywords = {"opening balance", "closing balance", "total credits", "total debits", 
                      "date transaction id", "statement summary", "period"}
    
    for p in pages:
        # Check if page has tables with transaction data (unlikely based on prompt, but good practice)
        # The prompt says "DO NOT USE TABLES", so we skip them and use text.
        
        text = p.get("layout_text", p.get("text", ""))
        lines = text.splitlines()
        
        for line in lines:
            l = line.strip()
            if not l:
                continue
            
            # Reset if we hit a header/footer line that clearly isn't a transaction
            if any(kw in l.lower() for kw in reset_keywords) or l.startswith("Date Transaction"):
                curr = None
                continue
            
            # Check for new transaction line: Date Amount Balance pattern
            # Format: DD-MM-YYYY [Narration] [Amount] [Balance]
            # Opening Balance line: Date Opening Balance Amount
            # Simple line with just Amount and Balance (no date) is continuation
            
            m = first_date.match(l)
            if m:
                # New transaction found.
                # Pattern: Date [Particulars] Amount Balance
                # We need to extract the last two numbers.
                parts = l.split()
                if len(parts) >= 3:
                    # Candidates for amount and balance are the last two
                    cand_bal = parts[-1]
                    cand_amt = parts[-2]
                    
                    # Verify they look like money
                    # Remove commas for checking
                    def clean(money_str):
                        return money_str.replace(',', '').replace('.', '').strip()
                    
                    # Heuristic: Balance usually has 2 decimals, Amount might or might not.
                    # But in this layout they are integers or X.XX.
                    # Logic: If the last two tokens are numbers, use them.
                    
                    # Special case: "Opening Balance" has no description, just "Opening Balance 49715.28"
                    if "opening" in l.lower():
                        narr = "Opening Balance"
                    else:
                        # Extract narration: everything between Date and Amount
                        # Remove Date from start
                        rest = l[m.end():]
                        # Split rest
                        rest_parts = rest.split()
                        # We expect: Narration Words ... Narration Words Amount Balance
                        # We know last two are Amount, Balance.
                        # So narration is everything before last two.
                        if len(rest_parts) >= 2:
                            # Clean last two
                            bal_clean = clean(cand_bal)
                            amt_clean = clean(cand_amt)
                            
                            # Sanity check: if last token is not a number, shift window?
                            # Usually strict.
                            # If cand_bal is not a float-able number, try shift? 
                            # Assuming standard format from example.
                            if float(amt_clean) > 0 or float(amt_clean.replace('.', '')).replace(',', ''): 
                                amt = cand_amt
                                bal = cand_bal
                                narr = ' '.join(rest_parts[:-2]).strip()
                                if not narr:
                                    narr = "No Particulars"
                        else:
                            narr = rest
                            amt = rest_parts[-1] if len(rest_parts)>1 else "0.00"
                            bal = rest_parts[-2] if len(rest_parts)>2 else "0.00"

                    curr = {
                        "date": m.group(0),
                        "narration": narr,
                        "cheque": None,
                        "amount": amt,
                        "balance": bal,
                        "type": None
                    }
                    rows.append(curr)
                    curr = None # Reset after capturing the row, unless we need to merge lines immediately?
                    # Prompt says: "Stop appending (set current=None ...) at balance brought/carried forward".
                    # But here we just found a balanced line. Do we merge next line?
                    # Example: "01-07-2023 VPA ... 30.00 49685.28"
                    # Next line might be "07 AGAINST RRN ..."
                    # The prompt says: "A row may be cut by a page break. ... Append wrapped lines to the current transaction."
                    # But also "Stop appending ... at balance brought".
                    # If the next line does NOT start with a date, it belongs to current.
                    # However, my logic above sets curr=None immediately. I should check if next line is continuation.
                    # Actually, the prompt says: "If extraction glued two transactions onto one line, split...".
                    # It implies rows are distinct lines starting with dates.
                    # BUT the sample shows narrations split over lines.
                    # "01-07-2023 VPA 9898143588@YBL 30.00 49685.28"
                    # Next line: "07 AGAINST RRN..." -> This is continuation.
                    # My logic above would start a NEW transaction on "07 AGAINST..." if it didn't start with date? 
                    # No, "07" doesn't start with date regex.
                    # So I can't set curr=None immediately. I must wait for the NEXT DATE.
                    
                    # REVISED: Do not set curr=None here. Set it only when a NEW date line is found OR footer.
                    # But I need to capture the amount/balance from the FIRST line of the transaction.
                    # The line we are on has the Date, Amount, Balance.
                    # So curr is created. We do NOT set curr=None.
                    # We only set curr=None when we encounter a NEW transaction line (date match) or reset keyword.
                    # Wait, if I encounter a NEW date line, I create a NEW curr. The old one stays in rows.
                    # So the logic is:
                    # 1. If Date Match: Create new curr, append to rows. Old curr (if any) is already appended.
                    #    Wait, if I don't set curr=None, the old curr is still 'current'. 
                    #    When next date comes, I append current to rows? 
                    #    Yes. So if I find a date, I append the CLOSING narration (if any)?? 
                    #    No, the line WITH the date is the start.
                    #    So: If Date Match -> Create NEW entry. Append to rows. 
                    #    The previous entry (if any) was created by the PREVIOUS date line.
                    #    So we just keep appending to the CURRENT entry's narration IF the next line is NOT a date.
                    
                    pass 
                else:
                    curr = None
            else:
                # Not a date line.
                # If curr exists, append to narration.
                if curr:
                    if curr["narration"]:
                        curr["narration"] += " " + l
                    else:
                        curr["narration"] = l
                else:
                    # No active transaction. This line is header/footer noise.
                    curr = None
        
        # End of page loop.
        # If we ended with a curr, it means the page ended with a transaction line?
        # Usually pages end with footer. But if a transaction was cut, we might need to process.
        # However, the prompt says "Stop appending ... at balance brought".
        # And "A transaction starts at a line beginning with a date".
        # So if we are at end of page and curr exists, it means the last line was a date line?
        # If the last line was a date line, it was added to rows.
        # If the last line was NOT a date line, and curr exists, then curr was started by a previous date line
        # and NOT closed? 
        # But "Stop appending ... at balance brought". 
        # The balance brought line DOESN'T start with a date.
        # So if we hit "Balance: X", we should stop appending to curr.
        # My code does: if not date match -> append to curr.
        # "Balance: X" does not match date. So it appends "Balance: X" to narration. BAD.
        # We need to detect "Balance:" or similar.
        
        # Fix: Check if line contains "Balance:" or is a summary line.
        # Or simply: if line doesn't look like a transaction part (has no amount/balance at end matching pattern), stop?
        # Simpler: The prompt says "Stop appending ... at balance brought/carried forward, total, and page header/footer".
        # Let's check for "balance" in lowercase or specific keywords.
        
        # Re-evaluating the "Balance:" line: "31-12-2023 Closing Balance 8779.52"
        # This line STARTS with a date. So it is a Date Match.
        # It will create a NEW transaction.
        # But "Closing Balance" is not a transaction.
        # So inside the Date Match block:
        # If "closing" or "opening" in narration (which is "Closing Balance"), we should NOT append to rows?
        # Or set curr = None?
        # "01-07-2023 Opening Balance 49715.28" -> This IS added in my logic.
        # "31-12-2023 Closing Balance 8779.52" -> This should NOT be added.
        # So check content.
        
        if "closing" in l.lower():
            curr = None
            # Do not append if it's just closing balance.
            # My logic above: if Date Match -> create curr -> append.
            # So I need to filter the appended one or not create it.
            # Let's modify: create curr, but only append if not closing/opening.
            pass

    # Refine logic:
    # Only append if it's not a summary line.
    # Summary: "Closing Balance", "Opening Balance" (maybe skip), "Total Credits".
    # But "Opening Balance" IS a transaction in this bank's logic (it's the initial state).
    # Wait, the prompt says: "01-07-2023 Opening Balance 49715.28" is a sample transaction line.
    # So we DO include it.
    # "31-12-2023 Closing Balance 8779.52" is NOT a transaction.
    # So we skip if "Closing" is in the line.
    
    # Re-run logic mentally:
    # Line: "31-12-2023 Closing Balance 8779.52"
    # Date Match: True.
    # Content: "Closing Balance".
    # Action: Create curr? No. Skip.
    
    # Corrected Flow:
    rows = []
    curr = None
    
    for p in pages:
        text = p.get("layout_text", p.get("text", ""))
        lines = text.splitlines()
        for l in lines:
            l = l.strip()
            if not l: continue
            
            # Check for reset keywords
            if any(k in l.lower() for k in ["date transaction", "statement summary", "total credits", "total debits", "closing balance", "opening balance"]):
                # But wait, "Opening Balance" line IS a transaction.
                # So we only reset on "Closing Balance", "Total Credits", etc.
                if "closing" in l.lower() or "total" in l.lower() or "summary" in l.lower():
                    curr = None
                    continue
            
            m = first_date.match(l)
            if m:
                # Potential transaction line
                # Check if it's "Closing Balance"
                if "closing" in l.lower():
                    curr = None
                    continue
                
                # Parse Amount and Balance from end
                parts = l.split()
                if len(parts) >= 3:
                    # Last two are usually Amount and Balance
                    # Extract them safely
                    amt_str = parts[-2].strip()
                    bal_str = parts[-1].strip()
                    
                    # Check if they are numbers
                    # Simple check: replace comma/dot and see if it's digits
                    def is_num(s): return bool(re.match(r'^[\d,]+\.?\d*$', s))
                    
                    if is_num(amt_str) and is_num(bal_str):
                        curr = {
                            "date": m.group(0),
                            "narration": " ".join(parts[1:-2]).strip() or m.group(0),
                            "cheque": None,
                            "amount": amt_str,
                            "balance": bal_str,
                            "type": None
                        }
                        rows.append(curr)
                        # curr is now the active transaction. 
                        # We do NOT set curr=None. We continue to next line to append narration.
                        # EXCEPT: if the narration part is empty, we might want to stop? No.
                    else:
                        # Fallback if parsing fails, maybe skip?
                        # Or try to find numbers elsewhere?
                        # Given the strict format, this might not happen often.
                        pass
                else:
                    curr = None
            else:
                # Not a date line.
                # If curr exists, append.
                # But check if this line is a footer/summary line?
                # "PAYMENT MADE VIA UPI TO" -> Append.
                # "PH3070121234227" -> Append.
                # "07" -> Append.
                # "AGAINST RRN..." -> Append.
                # What stops it?
                # The prompt says: "Stop appending ... at balance brought/carried forward".
                # "Balance brought" usually means a line like "Balance b/d: 0.00".
                # Or if the next line starts with a Date.
                # But we are in the "else" (not a date).
                # So we just append?
                # Wait, if the next line is a Date, we will start a NEW transaction.
                # The old curr will be appended to rows when the NEW curr is created?
                # No! In my logic above: `rows.append(curr)` happens ONLY when a NEW debt is found.
                # So if I have:
                # Line A (Date) -> Creates Curr1, Appends Curr1? NO.
                # My code: `curr = {...}; rows.append(curr)`.
                # So Line A appends the transaction starting at Line A.
                # Then Line B (Not Date) -> Appends to `curr["narration"]`.
                # Line C (Date) -> `curr` (Line A's tx) is left with appended narr.
                # Then we create Curr2.
                # We DO NOT append Curr1 again.
                # So Curr1 stays in rows. Curr2 is new.
                # This works!
                # BUT: What if Line A was "Closing Balance"?
                # My code checks `if "closing" in l.lower(): curr = None; continue`.
                # So it works.
                
                if curr:
                    curr["narration"] += " " + l
                else:
                    curr = None # No active tx
                    
    return rows
