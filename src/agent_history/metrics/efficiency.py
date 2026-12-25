"""Incremental public efficiency collector over configured transcript sources."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from agent_history import telemetry
from agent_history.config import Config
from agent_history.efficiency import parser as rules
from agent_history.metrics import Family, Sample
from agent_history.metrics.archive import scan_jsonl
from agent_history.model import claude_family

type _MetricKind = Literal["counter", "gauge", "histogram"]


class _Series:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str, _MetricKind, str, tuple[tuple[str, str], ...]], float] = (
            defaultdict(float)
        )

    def add(
        self,
        name: str,
        value: float,
        labels: Mapping[str, str] | None = None,
        help_text: str = "",
        metric_type: _MetricKind = "gauge",
        family: str | None = None,
    ) -> None:
        key = (family or name, name, metric_type, help_text, tuple(sorted((labels or {}).items())))
        self.values[key] += float(value)

    def families(self) -> tuple[Family, ...]:
        collected: dict[tuple[str, _MetricKind, str], list[Sample]] = defaultdict(list)
        for (family, name, metric_type, help_text, labels), value in self.values.items():
            collected[family, metric_type, help_text].append(
                Sample(labels, value, name if name != family else None)
            )
        return tuple(
            Family(
                family,
                metric_type,
                help_text,
                tuple(sorted(samples, key=lambda item: (item.labels, item.name or family))),
            )
            for (family, metric_type, help_text), samples in sorted(collected.items())
        )


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class EfficiencyCollector:
    """One state file per collector. A complete line is the transaction boundary."""

    name = "efficiency"

    def __init__(
        self,
        config: Config,
        state_dir: Path,
        *,
        budget: float = rules.EFFICIENCY_BUDGET_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.budget = budget
        self.monotonic = monotonic
        self.state_dir = Path(state_dir)
        self.section_health: dict[str, tuple[float, bool]] = {}
        self.retired_loops: dict[str, set[str]] = {}

    def _claude_transcript(self, parts: tuple[str, ...]) -> bool:
        """Session transcripts, their direct subagents and, unless disabled, workflow agents."""
        if len(parts) < 3 or parts[0] != "projects":
            return False
        if len(parts) == 3 or (len(parts) == 5 and parts[3] == "subagents"):
            return True
        # Workflow journals only record agent state changes; they are not transcripts.
        return (
            self.config.efficiency.workflow_transcripts
            and len(parts) == 7
            and parts[3:5] == ("subagents", "workflows")
            and parts[6].startswith("agent-")
        )

    def inventory(self, *, budget=None) -> dict[str, tuple[Path, int, int]]:
        """Shared harness filters; only the optional observer path bounds discovery."""
        sources: dict[str, tuple[Path, int, int]] = {}
        for namespace, home in self.config.sources.items():
            # A missing home must not erase its offsets. Reject symlinked transcript files.
            if budget is None and not home.is_dir():
                continue
            if budget is not None and not budget.check():
                break
            # Every metrics refresh walks every home: scandir with string paths, not rglob and
            # relative_to, which cost seconds of CPU per refresh on a large archive.
            for rel_path, stat in scan_jsonl(
                str(home), prune=frozenset({"subagent-artifacts"}), budget=budget
            ):
                parts = tuple(rel_path.split("/"))
                agent = namespace.split("-", 1)[0]
                if claude_family(agent) and not self._claude_transcript(parts):
                    continue
                # archived_sessions holds moved copies of rollouts already counted from sessions/.
                if agent == "codex" and parts[0] != "sessions":
                    continue
                if agent == "pi" and (
                    parts[0] != "sessions"
                    or not (len(parts) == 3 or (len(parts) >= 6 and parts[-2].startswith("run-")))
                ):
                    continue
                # OpenCode's hooks file holds no model calls; its native export is counted instead.
                if agent == "opencode" and rel_path.endswith(rules.OPENCODE_HOOKS_SUFFIX):
                    continue
                sources[namespace + "/" + rel_path] = (
                    home / rel_path,
                    stat.st_size,
                    stat.st_mtime_ns,
                )
        # A legacy OpenCode file whose session has a native export is superseded, as in the loader:
        # counting both would count the session twice.
        for rel in [
            r
            for r in sources
            if r.startswith("opencode-") and not r.endswith(rules.OPENCODE_NATIVE_SUFFIX)
        ]:
            # The older plugin's <session>/subagents/ files belong to that session and go with it.
            session = (
                rel.split("/subagents/")[0] if "/subagents/" in rel else rel.removesuffix(".jsonl")
            )
            if session + rules.OPENCODE_NATIVE_SUFFIX in sources:
                del sources[rel]
        # The same for Antigravity: a legacy Claude-shaped file is superseded by the raw capture of
        # its conversation anywhere in the namespace. A legacy file with no raw sibling still counts.
        raw = {
            (rel.split("/", 1)[0], found[1])
            for rel in sources
            if (found := rules.efficiency_agy_conversation(rel)) and found[0] == "raw"
        }
        if raw:
            for rel in [
                r
                for r in sources
                if (found := rules.efficiency_agy_conversation(r))
                and found[0] == "legacy"
                and (r.split("/", 1)[0], found[1]) in raw
            ]:
                del sources[rel]
        return sources

    def collect(self) -> tuple[Family, ...]:
        now = time.time()
        path = self.state_dir / "efficiency-state.json"
        existed = path.is_file()
        state = rules.read_efficiency_state(path, self.config.efficiency.baseline_ts)
        before = (
            json.dumps(state, sort_keys=True, separators=(",", ":"))
            if existed and "retired_loops" in state
            else None
        )
        sources = self.inventory()
        retired = rules.efficiency_prune_loops(state, now)
        fresh_loop_map = None
        self.section_health = {}
        loop_started = time.monotonic()
        loop_failed = True  # Like the legacy optional section, no DSN means no successful fetch.
        if self.config.efficiency.loop_dsn:
            # Isolate ordinary failures of the optional catalogue, including unusable rows.
            # Leave interrupts (including mixed exception groups) untouched.
            with ExitStack() as optional_catalogue:
                optional_catalogue.push(
                    lambda _type, error, _traceback: isinstance(error, Exception)
                )
                with telemetry.db_connect(
                    self.config.efficiency.loop_dsn,
                    connect_timeout=5,
                    options="-c statement_timeout=10000 -c default_transaction_read_only=on",
                ) as db:
                    roots = db.execute(rules.LOOP_ROOTS_SQL).fetchall()
                    members = db.execute(rules.LOOP_MEMBERS_SQL).fetchall()
                fresh_loop_map = rules.build_loop_map(roots, members, now)
                loop_failed = False
        self.section_health["loops"] = (time.monotonic() - loop_started, loop_failed)
        loop_map = rules.efficiency_select_loop_map(state, fresh_loop_map, now)
        run = rules.EfficiencyRun(state, rules.LoopMap(loop_map))
        files = state["files"]
        stale_ns = int((now - self.config.efficiency.first_parse_days * 86400) * 1_000_000_000)
        for rel in list(files):
            mtime_ns = sources[rel][2] if rel in sources else int(files[rel].get("mtime_ns") or 0)
            if mtime_ns < stale_ns:
                del files[rel]
        work: list[tuple[int, str]] = []
        for rel, (file, size, mtime_ns) in sources.items():
            entry = files.get(rel)
            if entry is None:
                if mtime_ns < stale_ns:
                    continue
                skip = max(
                    self.config.efficiency.baseline_ts,
                    now - self.config.efficiency.first_parse_days * 86400,
                )
                legacy = files.get(rel.removesuffix(rules.OPENCODE_NATIVE_SUFFIX) + ".jsonl")
                if rel.endswith(rules.OPENCODE_NATIVE_SUFFIX) and legacy:
                    # What the superseded legacy file already counted is not counted again.
                    skip = max(skip, float(legacy.get("counted") or 0))
                found = rules.efficiency_agy_conversation(rel)
                if found and found[0] == "raw":
                    # What the superseded legacy file already counted is not counted again.
                    namespace = rel.split("/", 1)[0]
                    skip = max(
                        [skip]
                        + [
                            float(old.get("counted") or 0)
                            for name, old in files.items()
                            if rules.efficiency_agy_conversation(name) == ("legacy", found[1])
                            and name.split("/", 1)[0] == namespace
                        ]
                    )
                entry = files[rel] = rules.efficiency_file_state(rel, skip)
            if (entry["size"], entry["mtime_ns"]) == (size, mtime_ns) and entry["offset"] >= size:
                continue
            work.append((max(0, size - entry["offset"]), rel))
        # Smallest remaining work first, so live sessions are not starved behind one long first parse.
        # Whatever the budget leaves unread keeps its offset and resumes on the next collection.
        deadline = self.monotonic() + self.budget
        malformed: dict[str, int] = state["malformed"]
        for _, rel in sorted(work):
            if self.monotonic() > deadline:
                continue
            file, size, mtime_ns = sources[rel]
            entry = files[rel]
            snapshot = json.dumps(entry)
            try:
                _, skipped = rules.efficiency_parse_file(
                    run, file, rel, entry, size, mtime_ns, deadline, self.monotonic
                )
            except OSError:
                entry.clear()
                entry.update(json.loads(snapshot))
                run.rollback()
                continue
            run.commit()
            if skipped:
                namespace = rel.split("/", 1)[0]
                malformed[namespace] = int(malformed.get(namespace, 0)) + skipped
        rules.efficiency_close_lanes(run, files, {k: v[1:] for k, v in sources.items()}, now)
        run.commit()
        state["recent_calls"] = [
            x for x in state["recent_calls"] if x[0] >= now - rules.EFFICIENCY_ACTIVE_SECONDS
        ]
        state["recent_calls"] = state["recent_calls"][-rules.EFFICIENCY_MAX_RECENT_CALLS :]
        # A loop revived in this collection must not carry a pending retirement.
        state["retired_loops"] = {
            metric: sorted(loops - state["loops"].keys())
            for metric, loops in retired.items()
            if loops - state["loops"].keys()
        }
        after = json.dumps(state, sort_keys=True, separators=(",", ":"))
        if after != before:
            _save(path, state)
        rendered = _Series()
        rules.efficiency_emit(rendered, state, now, run)
        labels = {
            label
            for spans in (loop_map or {}).get("roots", {}).values()
            for span in spans
            for label in span[2:3]
        }
        labels.update((loop_map or {}).get("members", {}).values())
        rendered.add(
            "agent_efficiency_loop_map_loops",
            len(labels),
            help_text="Distinct loops in the catalogue loop map used for the loop label (0 when none is available).",
        )
        if loop_map:
            rendered.add(
                "agent_efficiency_loop_map_age_seconds",
                max(0, now - loop_map["fetched"]),
                help_text="Age of the catalogue loop map used for the loop label; absent while every thread reads none.",
            )
        rendered.add(
            "agent_efficiency_loop_labels",
            len(state["loops"]),
            help_text="Loop label values currently carried by the efficiency series; a loop is retired after its retention window with no counted event (excludes none).",
        )
        for namespace in sorted(self.config.sources):
            rendered.add(
                "agent_efficiency_malformed_records_total",
                state["malformed"].get(namespace, 0),
                {"agent": namespace.split("-", 1)[0], "namespace": namespace},
                help_text="Complete transcript records the efficiency parser could not read; each is skipped and consumed.",
                metric_type="counter",
            )
        families = rendered.families()
        # Publish only on success, and never retire a loop revived by this collection.
        self.retired_loops = {
            metric: set(loops) for metric, loops in state["retired_loops"].items()
        }
        return families

    def acknowledge_retired_loops(self) -> None:
        """Clear the pending signal only after collection offsets are durably removed."""
        if not self.retired_loops:
            return
        path = self.state_dir / "efficiency-state.json"
        state = rules.read_efficiency_state(path, self.config.efficiency.baseline_ts)
        pending = state.get("retired_loops", {})
        changed = False
        for metric, loops in self.retired_loops.items():
            current = set(pending.get(metric, ()))
            if not (current & loops):
                continue
            changed = True
            remaining = current - loops
            if remaining:
                pending[metric] = sorted(remaining)
            else:
                pending.pop(metric, None)
        if changed:
            _save(path, state)
        self.retired_loops = {}
