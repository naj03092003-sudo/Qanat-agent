# Bank statement extraction agent

Qwen generates bank-specific parser patterns as new statement layouts are encountered.

1. The bank is detected from the IFSC code.
2. Saved `patterns/<bank>_pattern_<n>.py` files are tried; the first that passes the checks is used.
3. If none passes, Qwen keeps generating and validating revisions until one passes. The best
   partial parser is kept as the base for later retries and in the draft while the run continues.

## Folders

- Put statement PDFs in `pdfs/`.
- Transaction result files go to `output/json/<pdf-name>.json`.
- Each PDF gets its own run log in `logs/<pdf-name>.log`.
- Each PDF gets streamed raw model responses and generated code in `agent_json/<pdf-name>.jsonl`;
  a small run summary is in `agent_json/<pdf-name>.json`.
- Reusable bank parsers and the shared retry policy stay in `patterns/`.

Run the CLI on every PDF in `pdfs/`:

    python agent.py

Or pass one PDF explicitly:

    python agent.py pdfs/Axis.pdf

For a statement without an IFSC code, provide its bank name:

    python agent.py pdfs/Singapore_statement.pdf --bank DBS

The retry strategy is learned across banks in `patterns/agent_rl_policy.json`. Each bank still
gets its own generated parser; only the choice of generic correction strategy is shared. Compact
feedback events are appended to `patterns/agent_rl_events.jsonl` (bank, failure class, action,
reward, outcome, and accepted row count; no statement text). Rewards distinguish a full validator
pass from partial rows and earlier failure stages. Strategies for a failure are tried before one
is reused during the same extraction. Policy values from older versions are reset because the
reward scale changed. These signals improve retry choices; they do not prove perfect output.

Run the upload API (port 9696):

    pip install -r requirements.txt
    python server.py
    curl -X POST http://localhost:9696/extract -H "X-API-Key: KEY" -F "file=@statement.pdf"

The CLI and upload API retry without a fixed limit until extraction passes. Press Ctrl+C in the
CLI to stop a run; the best draft is kept in `patterns/`.

Settings (environment variables): `AGENT_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`,
`LLM_THINKING=1` (slower, may write better code).

The agent runs code written by the model: use a firewall and a container.
