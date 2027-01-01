"""One metric collection with durable monotonic counters, published over OTLP.

`Collection` runs every configured collector, adjusts counters through `State`, applies the public
label policy and renders one immutable public snapshot. The snapshot feeds the OTLP bridge; the same
samples also render as Prometheus text 0.0.4, which is kept as an in-process proof format for tests
and parity checks. Nothing here serves HTTP.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, cast

from agent_history import telemetry
from agent_history.config import MetricsLabels

from . import Collector, Family, Sample

NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
LABEL = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_DEFAULT_LABELS = MetricsLabels()

# Explicit public identifiers from the pricing seed and supported model references.
# Never accept prefixes: a vendor-looking prefix can still contain private text.
PUBLIC_MODELS = frozenset(
    {
        "auto",  # Fireworks Nexus Auto, a router with no single list price
        "gpt-6.2-sol",
        "gpt-6.2-sol-fast",
        "gpt-6.2-astra-fast",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.3-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6-astra",
        "gpt-5.6-sol",
        "gpt-daybreak-blue-latest",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "codex-auto-review",
        "gpt-5.5",
        "claude-opus-5-6",
        "claude-opus-5-5",
        "claude-opus-5-5-medium",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-opus-4-5",
        "claude-opus-4-5-20251101",
        "claude-opus-4-1",
        "claude-opus-4-1-20250805",
        "claude-opus-4-20250514",
        "claude-sonnet-5-6",
        "claude-sonnet-5-5",
        "claude-sonnet-5",
        "claude-sonnet-4-6",
        "claude-sonnet-4-5",
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-20250514",
        "claude-3-7-sonnet-20250219",
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-haiku-5-5",
        "claude-haiku-4-5",
        "claude-haiku-4-5-20251001",
        "claude-3-5-haiku-20241022",
        "claude-3-haiku-20240307",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-hydrogen-tiered-high",
        "gemini-4-hydrogen-tiered-xhigh",
        "gemini-helium-high",
        "gemini-helium-medium",
        "gemini-helium-tiered-xhigh",
        "deepseek/deepseek-flash",
        "deepseek-flash",
        "deepseek-v4p1-flash-1214",
        "deepseek-v4p1-flash-1214-ultrafast",
        "accounts/fireworks/models/kimi-k3p1-pro",
        "accounts/fireworks/routers/deepseek-flash-latest",
    }
)


def public_model(value: str, trusted: frozenset[str] = frozenset()) -> str:
    """The one model-label policy: an explicit public or operator-trusted identifier, else `other`."""
    return (
        value
        if value in PUBLIC_MODELS or value in trusted
        else "unknown"
        if not value or value == "unknown"
        else "other"
    )


def _public_labels(
    labels: tuple[tuple[str, str], ...], trusted: MetricsLabels = _DEFAULT_LABELS
) -> tuple[tuple[str, str], ...]:
    return tuple(
        (key, public_model(value, trusted.models)) if key == "model" else (key, value)
        for key, value in labels
    )


def _source_samples(family: Family) -> tuple[Sample, ...]:
    values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for sample in family.samples:
        if tuple(sorted(sample.labels)) != sample.labels or len(dict(sample.labels)) != len(
            sample.labels
        ):
            raise ValueError("labels must be sorted and unique")
        if not all(LABEL.fullmatch(k) for k, _ in sample.labels):
            raise ValueError("invalid label name")
        raw = float(sample.value)
        if not math.isfinite(raw) or (family.type != "gauge" and raw < 0):
            raise ValueError("invalid sample value")
        name = sample.name or family.name
        if family.type == "histogram":
            if name not in (family.name + "_bucket", family.name + "_sum", family.name + "_count"):
                raise ValueError("invalid histogram sample name")
        elif name != family.name:
            raise ValueError("non-histogram sample name differs from family")
        key = (name, sample.labels)
        values[key] = values.get(key, 0.0) + raw
    return tuple(Sample(labels, value, name) for (name, labels), value in values.items())


def _public_samples(
    samples: tuple[Sample, ...], trusted: MetricsLabels = _DEFAULT_LABELS
) -> tuple[Sample, ...]:
    values: dict[tuple[str | None, tuple[tuple[str, str], ...]], float] = {}
    for sample in samples:
        key = (sample.name, _public_labels(sample.labels, trusted))
        values[key] = values.get(key, 0.0) + sample.value
    # Each histogram component and bucket bound is aggregated independently.
    return tuple(Sample(labels, value, name) for (name, labels), value in values.items())


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class State:
    """Persist offsets by original source identity; expose only privacy-mapped totals.

    Local state is sensitive. Original keys also preserve pre-privacy counter offsets
    without resetting or summing their raw values before independent reset adjustment.
    """

    def __init__(self, directory: Path, labels: MetricsLabels = _DEFAULT_LABELS):
        self.labels = labels
        self.directory = directory
        self.file = directory / "counters.json"
        self.lock = threading.RLock()
        self._batch_depth = 0
        self._dirty = False
        self._parsed: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {}
        self._by_name: dict[str, set[str]] = {}
        try:
            self.counters = json.loads(self.file.read_text())
        except FileNotFoundError:
            self.counters = {}
        if not isinstance(self.counters, dict):
            raise ValueError("invalid counter state")  # noqa: TRY004 - Invalid persisted data, not a caller type error.

    @staticmethod
    def key(name: str, labels: tuple[tuple[str, str], ...]) -> str:
        return json.dumps([name, labels], separators=(",", ":"))

    def _ensure_index(self) -> None:
        if self._parsed.keys() == self.counters.keys():
            return
        for stale in self._parsed.keys() - self.counters.keys():
            name, _ = self._parsed.pop(stale)
            bucket = self._by_name.get(name)
            if bucket is not None:
                bucket.discard(stale)
                if not bucket:
                    del self._by_name[name]
        for key in self.counters.keys() - self._parsed.keys():
            name, raw_labels = json.loads(key)
            labels = tuple((k, v) for k, v in raw_labels)
            self._parsed[key] = (name, labels)
            self._by_name.setdefault(name, set()).add(key)

    def public_samples(self, names: set[str]) -> tuple[Sample, ...]:
        with self.lock:
            self._ensure_index()
            samples = [
                Sample(self._parsed[key][1], self.counters[key]["value"], name)
                for name in names
                for key in self._by_name.get(name, ())
            ]
            # Retain already-counted sources even when absent from the current scrape.
            return _public_samples(tuple(samples), self.labels)

    def value(self, name: str, labels: tuple[tuple[str, str], ...]) -> float:
        public = _public_labels(labels, self.labels)
        for sample in self.public_samples({name}):
            if sample.labels == public:
                return sample.value
        raise KeyError(self.key(name, labels))

    def observe(self, name: str, labels: tuple[tuple[str, str], ...], raw: float) -> float:
        key = self.key(name, labels)
        with self.lock:
            prev = self.counters.get(key)
            if prev is None:
                value = raw
            elif raw >= prev["raw"]:
                value = prev["value"] + raw - prev["raw"]
            elif not float(prev["raw"]).is_integer() and prev["raw"] == float(format(raw, ".12g")):
                # Only the exact legacy non-integer rendering is a rounding alias.
                value = prev["value"]
            else:
                value = prev["value"] + raw
            if prev is None or prev["raw"] != raw:
                self.counters[key] = {"raw": raw, "value": value}
                if prev is None:
                    self._parsed[key] = (name, labels)
                    self._by_name.setdefault(name, set()).add(key)
                self._persist()
            return value

    def forget_ended_loops(self, names: set[str], loops: set[str]) -> None:
        """Drop only loops positively retired by the collector's retention policy."""
        with self.lock:
            self._ensure_index()
            ended = [
                key
                for name in names
                for key in self._by_name.get(name, ())
                if (loop := dict(self._parsed[key][1]).get("loop")) is not None and loop in loops
            ]
            for key in ended:
                del self.counters[key]
                name, _ = self._parsed.pop(key)
                bucket = self._by_name.get(name)
                if bucket is not None:
                    bucket.discard(key)
                    if not bucket:
                        del self._by_name[name]
            if ended:
                self._persist()

    @contextmanager
    def batch(self):
        """Defer disk writes across multiple mutations until the outermost batch exits."""
        with self.lock:
            self._batch_depth += 1
            try:
                yield self
            finally:
                self._batch_depth -= 1
                if self._batch_depth == 0 and self._dirty:
                    self._save()
                    self._dirty = False

    def _persist(self) -> None:
        if self._batch_depth > 0:
            self._dirty = True
        else:
            self._save()
            self._dirty = False

    def _save(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.file.with_suffix(".tmp")
        with temporary.open("w") as out:
            json.dump(self.counters, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, self.file)


def exposition(
    families: list[Family], state: State, *, retired_loops: dict[str, set[str]] | None = None
) -> str:
    return render(families, state, retired_loops=retired_loops)[0]


def render(
    families: list[Family], state: State, *, retired_loops: dict[str, set[str]] | None = None
) -> tuple[str, tuple[Family, ...]]:
    """The Prometheus text and the immutable public snapshot of the very same samples.

    Counters pass through `State.observe` exactly once here; the snapshot is what the text renders, so
    any other consumer (the OTLP bridge) sees the same adjusted, label-mapped, aggregated values.
    """
    lines: list[str] = []
    snapshot: list[Family] = []
    seen: set[str] = set()
    with state.batch():
        # Retirement is independent of family presence: the last loop may retire too.
        for name, loops in (retired_loops or {}).items():
            state.forget_ended_loops({name}, loops)
        for family in families:
            if not NAME.fullmatch(family.name) or family.type not in (
                "counter",
                "gauge",
                "histogram",
            ):
                raise ValueError("invalid metric name or type")
            if family.name in seen:
                raise ValueError("duplicate metric family")
            seen.add(family.name)
            lines.extend(
                (
                    f"# HELP {family.name} {_escape(family.help)}",
                    f"# TYPE {family.name} {family.type}",
                )
            )

            def sample_order(sample: Sample, metric_type: str = family.type):
                if metric_type != "histogram":
                    return (sample.labels, 0, 0.0)
                labels = tuple((key, value) for key, value in sample.labels if key != "le")
                name = sample.name or ""
                suffix = next(
                    (suffix for suffix in ("_bucket", "_sum", "_count") if name.endswith(suffix)),
                    "",
                )
                bound = dict(sample.labels).get("le", "0")
                return (
                    labels,
                    {"_bucket": 0, "_sum": 1, "_count": 2}.get(suffix, 3),
                    float("inf") if bound == "+Inf" else float(bound),
                )

            sources = _source_samples(family)
            if family.type == "gauge":
                public = _public_samples(sources, state.labels)
            else:
                # Adjust each ORIGINAL source independently before public-label summation.
                for sample in sources:
                    # _source_samples supplies a validated name for every sample.
                    state.observe(cast(str, sample.name), sample.labels, sample.value)
                names = (
                    {family.name + suffix for suffix in ("_bucket", "_sum", "_count")}
                    if family.type == "histogram"
                    else {family.name}
                )
                public = state.public_samples(names)
            ordered = sorted(public, key=sample_order)
            snapshot.append(
                Family(
                    family.name,
                    family.type,
                    family.help,
                    tuple(
                        Sample(sample.labels, float(sample.value), sample.name or family.name)
                        for sample in ordered
                    ),
                )
            )
            for sample in ordered:
                name = sample.name or family.name
                if family.type == "histogram":
                    if name not in (
                        family.name + "_bucket",
                        family.name + "_sum",
                        family.name + "_count",
                    ):
                        raise ValueError("invalid histogram sample name")
                elif name != family.name:
                    raise ValueError("non-histogram sample name differs from family")
                raw = float(sample.value)
                if not math.isfinite(raw) or (family.type != "gauge" and raw < 0):
                    raise ValueError("invalid sample value")
                value = raw
                labels = (
                    "{" + ",".join(f'{key}="{_escape(v)}"' for key, v in sample.labels) + "}"
                    if sample.labels
                    else ""
                )
                # The legacy textfile format: integers exact, everything else to 12 significant digits.
                rendered = str(int(value)) if value.is_integer() else format(value, ".12g")
                lines.append(f"{name}{labels} {rendered}")
    return "\n".join(lines) + "\n", tuple(snapshot)


class _RetirementCollector(Protocol):
    def acknowledge_retired_loops(self) -> None: ...


class Collection:
    """Cached collection over a set of collectors, refreshed at most once per `refresh` seconds."""

    def __init__(
        self,
        collectors: list[Collector],
        state: State,
        refresh: float = 15,
        bridge=None,
    ):
        self.collectors = collectors
        self.state = state
        self.refresh = refresh
        self.bridge = (
            bridge  # optional OTLP bridge fed from the same collection; None changes nothing
        )
        self.snapshot = ""
        self.updated: float | None = None
        self.snapshot_lock = threading.Lock()

    def seconds_until_refresh(self) -> float:
        """Time left before the cached collection is stale; zero or less means collect now."""
        updated = self.updated
        return 0.0 if updated is None else self.refresh - (time.monotonic() - updated)

    def quiesce(self) -> None:
        """Wait for any collection in flight."""
        with self.snapshot_lock:
            pass

    def metrics(self) -> str:
        with self.snapshot_lock:
            if self.updated is None or time.monotonic() - self.updated >= self.refresh:
                # One span per real refresh, never per cache hit.
                with telemetry.operation("metrics.collect") as span:
                    self._refresh(span)
            return self.snapshot

    def _refresh(self, span) -> None:
        from .self import SelfCollector

        self_collector = next((c for c in self.collectors if isinstance(c, SelfCollector)), None)
        families = []
        retired_loops: dict[str, set[str]] = {}
        retirement_collectors: list[_RetirementCollector] = []
        run_started = time.monotonic()
        failed = False
        for collector in self.collectors:
            if collector is self_collector:
                continue
            start = time.monotonic()
            try:
                # Materialize before adding: a generator may fail after yielding.
                with telemetry.operation(
                    "metrics.collector", {"agent_history.collector": collector.name}
                ):
                    collected = list(collector.collect())
                families.extend(collected)
                for name, loops in getattr(collector, "retired_loops", {}).items():
                    retired_loops.setdefault(name, set()).update(loops)
                if getattr(collector, "retired_loops", {}) and hasattr(
                    collector, "acknowledge_retired_loops"
                ):
                    retirement_collectors.append(cast(_RetirementCollector, collector))
                if self_collector:
                    self_collector.record(collector.name, time.monotonic() - start, False)
            except Exception:  # noqa: BLE001 - A collector's opaque failure must not stop healthy collectors.
                failed = True
                if self_collector:
                    self_collector.record(collector.name, time.monotonic() - start, True)
                # Isolate unavailable sources while retaining healthy families.
            finally:
                if self_collector:
                    for name, (duration, section_failed) in getattr(
                        collector, "section_health", {}
                    ).items():
                        self_collector.record(name, duration, section_failed)
                        if section_failed and name != "loops":
                            failed = True
        if self_collector:
            self_collector.complete(time.monotonic() - run_started, failed)
            families.extend(self_collector.collect())
        rendered, public = render(families, self.state, retired_loops=retired_loops)
        if self.bridge is not None:
            # The same completed samples, published atomically; the bridge never collects or observes.
            self.bridge.publish(public)
        for collector in retirement_collectors:
            try:
                collector.acknowledge_retired_loops()
            except OSError:
                # Replay is safe: the collector keeps its durable pending signal.
                pass
        if failed:
            telemetry.fail(span)
        else:
            span.set_attributes({"agent_history.outcome": "success"})
        self.snapshot = rendered
        self.updated = time.monotonic()
