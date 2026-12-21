"""Write tests/shard_weights.json from a pytest JUnit XML report of a full serial run.

    PYTEST_ADDOPTS=--junitxml=junit.xml just pg-test
    python3 scripts/shard_weights.py junit.xml

The table only balances the shards of `pytest --shard I/N`; coverage never depends on it.
"""

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "tests" / "shard_weights.json"


def per_file_seconds(report: Path) -> dict[str, float]:
    totals: dict[str, float] = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        module = case.get("classname", "").split(".")
        # classname is a dotted module path, plus a class name for tests inside a class; the
        # file is the longest prefix that exists under tests/.
        while module:
            candidate = "tests/" + "/".join(module[1:] if module[0] == "tests" else module) + ".py"
            if (OUT.parents[1] / candidate).is_file():
                break
            module.pop()
        else:
            continue
        totals[candidate] = totals.get(candidate, 0.0) + float(case.get("time", "0"))
    return totals


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    totals = per_file_seconds(Path(sys.argv[1]))
    if not totals:
        print("no test cases matched a file under tests/", file=sys.stderr)
        return 1
    table = {name: round(max(seconds, 0.01), 2) for name, seconds in sorted(totals.items())}
    OUT.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    print(f"{len(table)} files, {sum(table.values()):.0f} s recorded -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
