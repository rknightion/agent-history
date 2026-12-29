"""Check the catalogue dashboard SQL that Grafana reads."""

import json
import re
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboards" / "agent-history.json"


def test_presentation_mode_requires_full_trustheader_slugs():
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    slugs = {"trustheader/docs", "trustheader/trustheader", "trustheader/website"}
    bare_names = {slug.split("/")[1] for slug in slugs}
    checked = 0
    for panel in dashboard["spec"]["elements"].values():
        for query in panel["spec"]["data"]["spec"]["queries"]:
            sql = query["spec"]["query"]["spec"].get("rawSql", "")
            if "THEN 'private repo' ELSE" not in sql:
                continue
            branches = re.findall(
                r" LIKE '%/%' THEN .*? = ANY \(ARRAY\[(.*?)\]\)"
                r" ELSE .*? = ANY \(ARRAY\[(.*?)\]\) END",
                sql,
            )
            assert len(branches) == sql.count("THEN 'private repo' ELSE")
            assert "__AH_PRIVATE_TERMS__" in sql
            for full_array, short_array in branches:
                full = set(re.findall(r"'([^']+)'", full_array))
                short = set(re.findall(r"'([^']+)'", short_array))
                assert slugs <= full
                assert {f"example-owner/{name}" for name in bare_names}.isdisjoint(full)
                assert bare_names.isdisjoint(short), (
                    "Full-slug-only repositories must not be public by bare name"
                )
                assert "unpoller" in short
                checked += 1
    assert checked, "No presentation-mode repository checks found in generated SQL"
