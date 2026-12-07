"""Fail if an integration module does not exceed 95% line coverage."""

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path("custom_components/electricity_price_suite")


def main() -> int:
    report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    files = {Path(path): data for path, data in report["files"].items()}
    failures = []
    for path in sorted((ROOT / PACKAGE).rglob("*.py")):
        relative = path.relative_to(ROOT)
        if relative not in files:
            failures.append(f"{relative}: missing from coverage report")
            continue
        summary = files[relative]["summary"]
        total = summary["num_statements"]
        covered = summary["covered_lines"]
        if total and covered * 100 <= total * 95:
            failures.append(f"{relative}: {covered}/{total} lines ({covered / total:.2%}); must exceed 95%")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print("Every integration module exceeds 95% line coverage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
