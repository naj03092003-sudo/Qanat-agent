# Bank statement extraction agent

Qwen writes every bank pattern; none are included.

1. The bank is detected from the IFSC code.
2. Saved `patterns/<bank>_pattern_<n>.py` files are tried; the first that passes the checks is used.
3. If none passes, Qwen writes a new one (up to 8 attempts) and it is saved with the next number.

The retry strategy is learned across banks in `patterns/agent_rl_policy.json`. Each bank still
gets its own generated parser; only the choice of generic correction strategy is shared. Compact
feedback events are appended to `patterns/agent_rl_events.jsonl` (bank, failure class, action,
reward, and accepted row count; no statement text). A reward means the next generated attempt
passed the current validator, so it is a useful retry signal rather than proof of perfect output.

Run (port 9696):

    pip install -r requirements.txt
    python server.py
    curl -X POST http://localhost:9696/extract -H "X-API-Key: KEY" -F "file=@statement.pdf"

Settings (environment variables): `AGENT_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`,
`LLM_THINKING=1` (slower, may write better code).

The agent runs code written by the model: use a firewall and a container.
