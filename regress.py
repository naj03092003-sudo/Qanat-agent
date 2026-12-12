"""Keep solved statements solved.

  python regress.py --add pdfs/x.pdf   record the current result (check it by eye first)
  python regress.py                    re-run every recorded statement; run after ANY change
"""
import json, os, shutil, sys
from pathlib import Path
import agent

CASES = agent.ROOT / "tests"
SCRATCH = CASES / "_run"


def no_model(*args):  # a pass must come from saved patterns or built-in readers
    raise agent.AgentError("no saved pattern or built-in reader handles this any more")


def run(pdf):
    agent.OUTPUT_JSON_DIR, agent.LOG_DIR, agent.AGENT_JSON_DIR = (
        SCRATCH / "json", SCRATCH / "logs", SCRATCH / "agent")
    agent.generate_pattern = no_model
    data, _, _ = agent.extract_statement(pdf, password=os.getenv("PDF_PASSWORD"),
                                         source_name=pdf.name)
    return data["xnsTransactions"]


def main():
    CASES.mkdir(exist_ok=True)
    if sys.argv[1:2] == ["--add"]:
        for source in map(Path, sys.argv[2:]):
            rows = run(source)
            shutil.copy(source, CASES / source.name)
            (CASES / f"{source.name}.expected.json").write_text(json.dumps(rows, indent=1))
            print(f"recorded {source.name}: {len(rows)} transactions")
        return 0
    failed, cases = 0, sorted(CASES.glob("*.pdf"))
    for pdf in cases:
        try:
            expected = json.loads((CASES / f"{pdf.name}.expected.json").read_text())
            rows = run(pdf)
            assert rows == expected, f"output changed ({len(expected)} -> {len(rows)} rows)"
            print(f"OK    {pdf.name}: {len(rows)}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {pdf.name}: {e}")
    print(f"{len(cases) - failed}/{len(cases)} passed")
    return 1 if failed or not cases else 0


if __name__ == "__main__":
    sys.exit(main())
