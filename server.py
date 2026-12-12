#!/usr/bin/env python3
"""HTTP service for the extraction agent. Default port 9696."""
import hmac
import os
import tempfile
import threading
from pathlib import Path

import requests
from flask import Flask, jsonify, request

from agent import AgentError, LLM_BASE_URL, LLM_MODEL, extract_statement

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024
API_KEY = os.getenv("AGENT_API_KEY")
LOCK = threading.Lock()  # one job at a time, so pattern files are not overwritten mid-run


@app.get("/health")
def health():
    return jsonify(status="ok", llm=LLM_BASE_URL, model=LLM_MODEL)


@app.post("/extract")
def extract():
    if API_KEY and not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(),
                                           API_KEY.encode()):
        return jsonify(error="invalid API key"), 401
    file, bank = request.files.get("file"), request.form.get("bank", "")
    if not file:
        return jsonify(error="send form field 'file' (PDF)"), 400
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "statement.pdf"
        file.save(pdf)
        try:
            with LOCK:
                data, _, _ = extract_statement(
                    pdf, bank, request.form.get("password"),
                    api_key=os.getenv("LLM_API_KEY", "EMPTY"))
        except AgentError as e:
            return jsonify(error=str(e)), 422
        except requests.RequestException as e:
            return jsonify(error=f"cannot reach the LLM server: {e}"), 502
        except Exception as e:
            app.logger.exception("extraction failed")
            return jsonify(error=f"could not read the PDF (check the password): {type(e).__name__}"), 400
    return jsonify(xnsTransactions=data["xnsTransactions"])


if __name__ == "__main__":
    app.run(host=os.getenv("AGENT_HOST", "0.0.0.0"), port=int(os.getenv("AGENT_PORT", "9696")),
            threaded=True)
