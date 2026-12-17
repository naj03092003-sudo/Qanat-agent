#!/usr/bin/env python3
"""HTTP service for the extraction agent. Default port 9696."""
import hmac
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, jsonify, request

from agent import (AgentError, LLM_BASE_URL, LLM_MODEL, PDFReadError, ROOT, append_agent_event,
                   append_file_log, extract_statement, save_run_artifacts)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
API_KEY = os.getenv("AGENT_API_KEY")
log = logging.getLogger(__name__)


@app.get("/health")
def health():
    patterns_dir = ROOT / "patterns"
    pattern_count = len(list(patterns_dir.glob("*_pattern_*.py"))) if patterns_dir.exists() else 0
    return jsonify(status="ok", llm=LLM_BASE_URL, model=LLM_MODEL, patterns=pattern_count)


def _failure(source_name, error_msg, status_code, client_error=None):
    append_file_log(source_name, f"FAILED: {error_msg}")
    append_agent_event(source_name, {"event": "run_failed", "error": error_msg,
                                     "finished_at": datetime.now(timezone.utc).isoformat()})
    save_run_artifacts(source_name, "failed", error=error_msg)
    return jsonify(error=client_error or error_msg), status_code


@app.post("/extract")
def extract():
    if API_KEY and not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(),
                                           API_KEY.encode()):
        return jsonify(error="invalid API key"), 401
    file, bank = request.files.get("file"), request.form.get("bank", "")
    if not file or not (file.filename or "").strip():
        return jsonify(error="send form field 'file' (PDF)"), 400
    source_name = Path(file.filename).name
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "statement.pdf"
        file.save(pdf)
        try:
            data, warnings, pattern = extract_statement(
                pdf, bank, request.form.get("password"),
                api_key=os.getenv("LLM_API_KEY", "EMPTY"), source_name=source_name)
        except PDFReadError as e:
            return _failure(source_name, str(e), 400)
        except AgentError as e:
            return _failure(source_name, str(e), 422)
        except requests.RequestException as e:
            return _failure(source_name, f"LLM request: {e}", 502,
                            f"cannot reach the LLM server: {e}")
        except Exception as e:
            app.logger.exception("extraction failed")
            return _failure(source_name, f"{type(e).__name__}: {e}", 500,
                            f"internal extraction error: {type(e).__name__}")
    return jsonify(xnsTransactions=data["xnsTransactions"], pattern=pattern, warnings=warnings,
                   timings=data.get("_timings", {}))


if __name__ == "__main__":
    host = os.getenv("AGENT_HOST", "0.0.0.0")
    port = int(os.getenv("AGENT_PORT", "9696"))
    if not API_KEY and host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("AGENT_API_KEY is not set; /extract is unauthenticated on %s:%s", host, port)
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=int(os.getenv("AGENT_THREADS", "4")))
    except ImportError:
        app.run(host=host, port=port, threaded=True)
