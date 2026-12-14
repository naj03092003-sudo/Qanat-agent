# Bank statement extraction agent

Extracts transactions from bank and loan statement PDFs into validated JSON.

1. The bank/institution is detected from `--bank` / form `bank` (if provided), IFSC code, or printed institution name.
2. Saved `patterns/<bank>_pattern_<n>.py` parsers are tried first; the first that passes arithmetic validation is used.
3. If no saved pattern passes, the LLM (`LLM_MODEL`) generates and iteratively repairs a new `patterns/<bank>_pattern_<n>.py` within the configured attempt/time/stall budget (`MAX_ATTEMPTS`, `MAX_SECONDS`, `MAX_STALL`).
4. If pattern generation fails or the LLM server is unreachable, built-in deterministic readers (`generic_reader`, `typed_reader`, `table_reader`, `balance_reader`) are tried as a fallback so extraction can still pass validation.

## Folders

- Put statement PDFs in `pdfs/`.
- Transaction result files go to `output/json/<pdf-name>.json`.
- Each PDF gets its own run log in `logs/<pdf-name>.log`.
- Each PDF gets streamed attempt events in `agent_json/<pdf-name>.jsonl` and a run summary in `agent_json/<pdf-name>.json`.
- Reusable bank parsers stay in `patterns/`.

## CLI Usage

Run the CLI on every PDF in `pdfs/`:

    python agent.py

Pass one PDF explicitly:

    python agent.py pdfs/Axis.pdf

Override or supply the bank name when needed:

    python agent.py pdfs/Singapore_statement.pdf --bank DBS

## HTTP Upload API (port 9696)

Install dependencies and start the server (uses `waitress` when installed):

    pip install -r requirements.txt
    python server.py
    curl -X POST http://localhost:9696/extract -H "X-API-Key: KEY" -F "file=@statement.pdf"

Endpoints:
- `GET /health` — returns service status, LLM endpoint/model, and saved pattern count.
- `POST /extract` — multipart form upload with `file` (PDF), optional `bank`, and optional `password`. Returns `xnsTransactions`, `pattern`, and `warnings`.

## Tests

Run unit & API tests:

    python -m unittest test_suite.py -v

Record and run PDF regression checks (`tests/`):

    python regress.py --add pdfs/*.pdf
    python regress.py

## Settings (environment variables)

- `AGENT_API_KEY`: API key required in `X-API-Key` header for `/extract` (set this in production).
- `AGENT_HOST`, `AGENT_PORT`, `AGENT_THREADS`, `MAX_UPLOAD_BYTES`: server binding, Waitress thread count, and upload size limit (default 25 MiB).
- `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_THINKING=1`: OpenAI-compatible vLLM endpoint and model settings.
- `MAX_ATTEMPTS` (default `50`), `MAX_SECONDS` (default `3600`), `MAX_STALL` (default `15`): repair loop budget.
- `PDF_PASSWORD`: optional default PDF password for CLI/regression runs.

The agent runs LLM-generated Python when learning new layouts: run inside a container with network restrictions.
