import re

def parse(pages):
    cols = None
    rows = []
    for page in pages:
        for table in page.get("tables", []):
            if not isinstance(table, list) or len(table) < 2:
                continue
            hdr = table[0]
            if cols is None and "Txn Date" in hdr:
                cols = {k: i for i, k in enumerate(hdr)}
            if cols is None:
                continue
            for r in table[1:]:
                if not isinstance(r, list) or len(r) < 8:
                    continue
                d = r[cols["Txn Date"]]
                if not d or not isinstance(d, str):
                    continue
                if d.startswith("-"):
                    continue
                curr = {
                    "date": d,
                    "narration": r[cols["Description"]],
                    "cheque": r[cols["Cheque No."]],
                    "amount": r[cols["Debit"]] or r[cols["Credit"]],
                    "balance": r[cols["Balance"]],
                    "type": "DR" if r[cols["Debit"]] else ("CR" if r[cols["Credit"]] else None)
                }
                rows.append(curr)
    return rows
