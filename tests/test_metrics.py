"""Metric collection contract with synthetic collectors, no transcript content."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import ClassVar

import pytest

from agent_history.config import ConfigError, parse_config
from agent_history.metrics import Family, Sample
from agent_history.metrics.archive import ArchiveCollector
from agent_history.metrics.catalogue import RunCollector
from agent_history.metrics.collection import Collection, State, exposition


class StubEfficiency:
    name = "efficiency"

    def collect(self):
        return [
            Family(
                "agent_efficiency_llm_calls_total",
                "counter",
                "LLM calls.",
                (Sample((("agent", "pi"),), 7),),
            )
        ]


def test_stub_efficiency_collection_restart(tmp_path):
    state = State(tmp_path)
    output = Collection([StubEfficiency()], state).metrics()
    assert "# TYPE agent_efficiency_llm_calls_total counter" in output
    assert 'agent_efficiency_llm_calls_total{agent="pi"} 7' in output
    assert state.value("agent_efficiency_llm_calls_total", (("agent", "pi"),)) == 7
    assert State(tmp_path).value("agent_efficiency_llm_calls_total", (("agent", "pi"),)) == 7


def test_archive_receipt_and_bounded_tiers(tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    hot.mkdir()
    (hot / "sample.jsonl").write_text("sample")
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt").write_text("ok")
    families = {family.name: family for family in ArchiveCollector(hot, cold, None, None).collect()}
    assert families["agent_sessions_archive_files"].samples[0] == Sample((("tier", "hot"),), 1)
    assert families["agent_history_cold_tier_available"].samples[0].value == 1
    assert all(
        "sample" not in str(sample.labels)
        for family in families.values()
        for sample in family.samples
    )


def test_archive_private_family_contract(tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    for root in (hot, cold):
        (root / "pi-personal").mkdir(parents=True)
    (hot / "pi-personal" / "one.jsonl").write_bytes(b"abc")
    (cold / ".archive-receipts").mkdir()
    (cold / ".archive-receipts" / "20260929T000000.000Z.json").write_text(
        json.dumps({"jsonl_files": 1, "jsonl_bytes": 3})
    )
    (cold / ".versions" / "snapshot").mkdir(parents=True)
    (cold / ".versions" / "snapshot" / "old.jsonl").write_bytes(b"ab")
    families = {
        f.name: f for f in ArchiveCollector(hot, cold, None, None, retention_days=0).collect()
    }
    expected = {
        "agent_sessions_storage_root_available": ("tier",),
        "agent_sessions_filesystem_bytes": ("kind", "tier"),
        "agent_sessions_filesystem_inodes": ("kind", "tier"),
        "agent_sessions_storage_files": ("agent", "machine", "namespace", "profile", "tier"),
        "agent_sessions_storage_bytes": ("agent", "machine", "namespace", "profile", "tier"),
        "agent_sessions_storage_oldest_mtime_seconds": (
            "agent",
            "machine",
            "namespace",
            "profile",
            "tier",
        ),
        "agent_sessions_storage_newest_mtime_seconds": (
            "agent",
            "machine",
            "namespace",
            "profile",
            "tier",
        ),
        "agent_sessions_archive_pending_files": (),
        "agent_sessions_archive_pending_bytes": (),
        "agent_sessions_hot_retention_eligible_files": (),
        "agent_sessions_hot_retention_eligible_bytes": (),
        "agent_sessions_hot_retention_overdue_seconds": (),
        "agent_sessions_cold_nfs_mounted": (),
        "agent_sessions_archive_receipts": (),
        "agent_sessions_archive_last_success_timestamp_seconds": (),
        "agent_sessions_archive_receipt_jsonl_files": (),
        "agent_sessions_archive_receipt_jsonl_bytes": (),
        "agent_sessions_archive_version_snapshots": (),
        "agent_sessions_archive_version_files": (),
        "agent_sessions_archive_version_bytes": (),
        "agent_sessions_archive_version_newest_mtime_seconds": (),
    }
    assert set(expected.items()) <= {
        (name, tuple(k for k, _ in f.samples[0].labels))
        for name, f in families.items()
        if f.samples
    }
    assert families["agent_sessions_archive_pending_files"].samples[0].value == 1
    assert families["agent_sessions_archive_receipt_jsonl_bytes"].samples[0].value == 3
    assert all("one.jsonl" not in str(f.samples) for f in families.values())


def test_archive_pending_bytes_retention_and_newest_archive_receipt(tmp_path):
    import os
    import time

    hot, cold = tmp_path / "hot", tmp_path / "cold"
    hot_file = hot / "codex-local" / "sessions" / "one.jsonl"
    cold_file = cold / "codex-local" / "sessions" / "one.jsonl"
    for path, text in ((hot_file, "longer\n"), (cold_file, "old\n")):
        path.parent.mkdir(parents=True)
        path.write_text(text)
    old = time.time() - 91 * 86400
    os.utime(hot_file, (old, old))
    receipts = cold / ".archive-receipts"
    receipts.mkdir()
    (receipts / "20260919T230510.000000001Z.json").write_text(
        '{"jsonl_files":3,"jsonl_bytes":30}\n'
    )
    archive = receipts / "20260920T230510.071133649Z.json"
    archive.write_text('{"jsonl_files":7,"jsonl_bytes":70}\n')
    # A one-off audit receipt sorts after the stamp-named archive receipts and is newer, but is not an archive run.
    other = receipts / "retired-20260921T092249.974091678Z.json"
    other.write_text('{"archived_at":"x"}\n')
    os.utime(archive, (2000, 2000))
    os.utime(other, (3000, 3000))
    families = {
        f.name: f for f in ArchiveCollector(hot, cold, None, None, retention_days=90).collect()
    }
    gauge = lambda name: families[name].samples[0].value
    assert gauge("agent_sessions_archive_pending_files") == 1
    assert gauge("agent_sessions_archive_pending_bytes") == 3  # only the bytes beyond the cold copy
    assert gauge("agent_sessions_hot_retention_eligible_files") == 1
    assert 86300 <= gauge("agent_sessions_hot_retention_overdue_seconds") <= 86500
    assert gauge("agent_sessions_archive_receipts") == 3
    assert gauge("agent_sessions_archive_last_success_timestamp_seconds") == 2000
    assert gauge("agent_sessions_archive_receipt_jsonl_files") == 7


def test_exposition_escapes_label_values(tmp_path):
    families = [
        Family("example_metric", "gauge", "Example.", (Sample((("value", 'a"b\\c\nd'),), 1),))
    ]
    assert 'example_metric{value="a\\"b\\\\c\\nd"} 1' in exposition(
        families, State(tmp_path / "state")
    )


def test_archive_namespace_cardinality_is_bounded(tmp_path):
    hot = tmp_path / "hot"
    hot.mkdir()
    for number in range(70):
        (hot / f"pi-fixture{number}").mkdir()
    families = {f.name: f for f in ArchiveCollector(hot, None, None, None).collect()}
    assert len(families["agent_sessions_storage_files"].samples) <= 128  # two storage tiers


def test_worker_run_and_gc_families_bounded(tmp_path):
    (tmp_path / "agent-history.prom").write_text(
        'agent_history_run_success 1\nagent_history_run_files{result="parsed"} 2\n'
        'agent_history_run_files{result="/secret"} 3\n'
    )
    (tmp_path / "agent-history-embed.prom").write_text(
        'agent_history_embed_run_success 1\nagent_history_embed_run_skipped{reason="none"} 1\n'
        'agent_history_embed_gc_deleted 4\nagent_history_embed_gc_skipped{reason="none"} 1\n'
    )
    families = {f.name: f for f in RunCollector(tmp_path).collect()}
    assert families["agent_history_run_files"].samples == (Sample((("result", "parsed"),), 2),)
    assert families["agent_history_embed_run_success"].samples[0].value == 1
    assert families["agent_history_embed_gc_deleted"].samples[0].value == 4
    assert all("secret" not in str(f.samples) for f in families.values())


def test_periodic_index_writes_worker_snapshot(monkeypatch, tmp_path):
    from agent_history import cli, load

    class StopLoop(Exception):
        pass

    class Connection:
        def close(self):
            pass

    recorded = []

    def refresh(conn, *args, **kwargs):
        recorded.append(args[4])  # textfile destination in the public refresh contract
        return SimpleNamespace(lock_held=True, errors=0)

    monkeypatch.setattr(load, "connect", lambda dsn: Connection())
    monkeypatch.setattr(load, "refresh", refresh)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: (_ for _ in ()).throw(StopLoop()))
    with __import__("pytest").raises(StopLoop):
        cli.main(["--config", str(tmp_path / "missing.toml"), "index", "--every", "1"])
    assert recorded == [
        __import__("pathlib").Path("/var/lib/alloy/textfile-agent-history/agent-history.prom")
    ]
    assert load.refresh is refresh


def test_exporter_config_rejects_unknown_collector():
    with __import__("pytest").raises(ConfigError, match="collectors"):
        parse_config({"exporter": {"collectors": ["unspecified"]}})


def test_exporter_retention_config_and_exclusions(tmp_path):
    import os
    import time

    import pytest

    cfg = parse_config(
        {
            "exporter": {
                "retention_days": 7,
                "retention_exclude_namespaces": ["pi-archive", "pi-archive"],
            }
        }
    )
    assert cfg.exporter.retention_days == 7
    assert cfg.exporter.retention_exclude_namespaces == ("pi-archive",)
    for bad in (0, -1, 366, True, "7", 7.5):
        with pytest.raises(ConfigError) as exc:
            parse_config({"exporter": {"retention_days": bad}})
        assert exc.value.key == "exporter.retention_days"
    for bad in ("pi-archive", ["bad"], [123]):
        with pytest.raises(ConfigError) as exc:
            parse_config({"exporter": {"retention_exclude_namespaces": bad}})
        assert exc.value.key == "exporter.retention_exclude_namespaces"

    hot = tmp_path / "hot"
    retained = hot / "pi-archive" / "sessions" / "old.jsonl"
    fresh = hot / "claude-personal" / "projects" / "p" / "fresh.jsonl"
    for path, body in ((retained, "retained\n"), (fresh, "fresh\n")):
        path.parent.mkdir(parents=True)
        path.write_text(body)
    now = time.time()
    os.utime(retained, (now - 100 * 86400, now - 100 * 86400))
    os.utime(fresh, (now - 3 * 86400, now - 3 * 86400))

    families = {
        f.name: f
        for f in ArchiveCollector(
            hot,
            None,
            None,
            None,
            retention_days=7,
            retention_exclude_namespaces=("pi-archive",),
        ).collect()
    }
    assert families["agent_sessions_hot_retention_eligible_files"].samples[0].value == 0
    assert families["agent_sessions_hot_retention_eligible_bytes"].samples[0].value == 0
    assert families["agent_sessions_hot_retention_overdue_seconds"].samples[0].value == 0.0

    overdue = hot / "claude-personal" / "projects" / "p" / "overdue.jsonl"
    overdue.write_text("overdue\n")
    os.utime(overdue, (now - 9 * 86400, now - 9 * 86400))
    families = {
        f.name: f
        for f in ArchiveCollector(
            hot,
            None,
            None,
            None,
            retention_days=7,
            retention_exclude_namespaces=("pi-archive",),
        ).collect()
    }
    assert families["agent_sessions_hot_retention_eligible_files"].samples[0].value == 1
    assert families["agent_sessions_hot_retention_eligible_bytes"].samples[0].value == len(
        "overdue\n"
    )
    assert (
        2 * 86400 - 60
        <= families["agent_sessions_hot_retention_overdue_seconds"].samples[0].value
        <= 2 * 86400 + 60
    )


def test_cli_start_collection_forwards_exporter_retention_settings(monkeypatch, tmp_path):
    from agent_history import cli
    from agent_history.metrics import archive as archive_module
    from agent_history.metrics import otlp as otlp_module

    captured = {}

    class RecordingArchiveCollector:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        def collect(self):
            return ()

    class DummyRefresher:
        def __init__(self, collection):
            self.collection = collection

        def start(self):
            pass

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[exporter]\nstate_dir = "{tmp_path / "state"}"\ncollectors = ["archive"]\n'
        'retention_days = 7\nretention_exclude_namespaces = ["pi-archive"]\n'
    )
    monkeypatch.setattr(otlp_module.Bridge, "create", classmethod(lambda cls: object()))
    monkeypatch.setattr(archive_module, "ArchiveCollector", RecordingArchiveCollector)
    monkeypatch.setattr(otlp_module, "Refresher", DummyRefresher)

    args = SimpleNamespace(config=cfg_path, dsn=None)
    assert cli._start_collection(args, tmp_path) is not None
    assert captured["kwargs"]["retention_days"] == 7
    assert captured["kwargs"]["retention_exclude_namespaces"] == ("pi-archive",)


def test_efficiency_histogram_keeps_family_metadata_and_samples(tmp_path):
    from agent_history.metrics.efficiency import _Series

    series = _Series()
    for bound, value in (("60", 1), ("300", 2), ("+Inf", 2)):
        series.add(
            "agent_efficiency_first_spawn_seconds_bucket",
            value,
            {"agent": "pi", "le": bound},
            help_text="First spawn.",
            metric_type="histogram",
            family="agent_efficiency_first_spawn_seconds",
        )
    series.add(
        "agent_efficiency_first_spawn_seconds_sum",
        250,
        {"agent": "pi"},
        help_text="First spawn.",
        metric_type="histogram",
        family="agent_efficiency_first_spawn_seconds",
    )
    series.add(
        "agent_efficiency_first_spawn_seconds_count",
        2,
        {"agent": "pi"},
        help_text="First spawn.",
        metric_type="histogram",
        family="agent_efficiency_first_spawn_seconds",
    )
    families = series.families()
    assert len(families) == 1
    assert families[0].name == "agent_efficiency_first_spawn_seconds"
    assert families[0].type == "histogram"
    output = exposition(list(families), State(tmp_path))
    assert "# TYPE agent_efficiency_first_spawn_seconds histogram" in output
    assert output.index('le="60"') < output.index('le="300"') < output.index('le="+Inf"')
    assert 'agent_efficiency_first_spawn_seconds_sum{agent="pi"} 250' in output
    assert 'agent_efficiency_first_spawn_seconds_count{agent="pi"} 2' in output
    assert exposition(list(families), State(tmp_path)) == output


def test_rounded_restored_raw_is_not_a_reset(tmp_path):
    # A raw recorded at 12 significant digits can exceed the lossless source by a rounding step;
    # counting that as a reset doubled every such counter at the loop6 cutover.
    key = State.key("agent_example_seconds_total", (("loop", "a"),))
    (tmp_path / "counters.json").write_text(
        json.dumps({key: {"raw": 6462.96199942, "value": 6462.96199942}})
    )

    def render(raw):
        family = Family(
            "agent_example_seconds_total", "counter", "Example.", (Sample((("loop", "a"),), raw),)
        )
        return exposition([family], State(tmp_path))

    assert 'agent_example_seconds_total{loop="a"} 6462.96199942' in render(6462.961999416351)
    assert 'agent_example_seconds_total{loop="a"} 6472.96199942' in render(6472.961999416351)
    assert 'agent_example_seconds_total{loop="a"} 6475.96199942' in render(
        3
    )  # A real reset still counts.


def test_pruned_loop_leaves_exposition_and_state(tmp_path):
    # The efficiency collector drops a loop's series after its retention window, as the legacy
    # textfile did; retained counter state must not keep carrying that loop forever.
    def family(*samples):
        return Family("agent_example_total", "counter", "Example.", tuple(samples))

    both = family(
        Sample((("loop", "a"), ("model", "m")), 4),
        Sample((("loop", "b"), ("model", "m")), 5),
        Sample((("loop", "b"), ("model", "n")), 6),
    )
    output = exposition([both], State(tmp_path))
    assert 'loop="a"' in output
    pruned = exposition([family(Sample((("loop", "b"), ("model", "m")), 5))], State(tmp_path))
    assert 'loop="a"' in pruned  # Absence alone is not retirement.
    pruned = exposition([], State(tmp_path), retired_loops={"agent_example_total": {"a"}})
    assert 'loop="a"' not in pruned
    assert "a" not in {
        dict(json.loads(key)[1]).get("loop")
        for key in json.loads((tmp_path / "counters.json").read_text())
    }
    # A source that disappears while its loop is still emitted keeps its counted value.
    assert 'agent_example_total{loop="b",model="other"} 11' in exposition(
        [family()], State(tmp_path)
    )
    # An empty family is not proof that every loop ended.
    assert 'agent_example_total{loop="b",model="other"} 11' in exposition(
        [family()], State(tmp_path)
    )


def test_counter_never_falls_after_source_resets(tmp_path):
    state = State(tmp_path)
    assert "agent_example_total 9" in exposition(
        [Family("agent_example_total", "counter", "Example.", (Sample((), 9),))], state
    )
    restarted = State(tmp_path)
    assert "agent_example_total 11" in exposition(
        [Family("agent_example_total", "counter", "Example.", (Sample((), 2),))], restarted
    )
    assert "agent_example_total 14" in exposition(
        [Family("agent_example_total", "counter", "Example.", (Sample((), 5),))], restarted
    )


def test_omitted_loop_preserves_offset(tmp_path):
    def render(**raws):
        return exposition(
            [
                Family(
                    "agent_example_total",
                    "counter",
                    "Example.",
                    tuple(Sample((("loop", loop),), raw) for loop, raw in raws.items()),
                )
            ],
            State(tmp_path),
        )

    render(a=100, b=5)
    render(b=5)
    assert 'agent_example_total{loop="a"} 102' in render(a=2, b=5)


@pytest.mark.parametrize(
    "raw,lower",
    [
        (1000000000, 999999999),
        (1000000000000000, 999999999999999),
        (6462.961999416351, 6462.961999416),
    ],
)
def test_near_value_resets_and_current_state_compatibility(tmp_path, raw, lower):
    # Existing live state needs no retirement metadata or migration.
    key = State.key("agent_example_total", ())
    (tmp_path / "counters.json").write_text(json.dumps({key: {"raw": raw, "value": raw + 10}}))
    state = State(tmp_path)
    assert state.observe("agent_example_total", (), raw) == raw + 10
    # Each drop is a reset, not a generic relative-tolerance rounding allowance.
    assert state.observe("agent_example_total", (), lower) == raw + 10 + lower


def test_actual_collector_partial_cache_and_retirement(tmp_path, monkeypatch):
    from agent_history.efficiency import parser as rules
    from agent_history.metrics.efficiency import EfficiencyCollector

    clock = [2000000000.0]
    monkeypatch.setattr("agent_history.metrics.efficiency.time.time", lambda: clock[0])
    directory = tmp_path / "collector"
    directory.mkdir()
    path = directory / "efficiency-state.json"
    metric = "agent_efficiency_llm_calls_total"

    def cache(**raws):
        state = rules.read_efficiency_state(path, clock[0])
        state["loops"] = {loop: clock[0] for loop in raws}
        state["totals"] = {
            metric: {"pi\tpi-local\tsolo\tuser\t" + loop: raw for loop, raw in raws.items()}
        }
        path.write_text(json.dumps(state))

    collector = EfficiencyCollector(parse_config({}), directory)
    offsets = State(tmp_path / "exporter")
    collection = Collection([collector], offsets, refresh=0)
    cache(a=100, b=5)
    collection.metrics()
    clock[0] += 10
    cache(b=5)
    assert 'loop="a"' in collection.metrics()
    cache(a=2, b=5)
    assert 'loop="a",namespace="pi-local",role="solo",trigger="user"} 102' in collection.metrics()
    # A partial cache may also omit whole families previously emitted for this loop.
    offsets.observe("agent_efficiency_first_spawn_seconds_sum", (("loop", "a"),), 10)
    # The actual collector's retention decision removes persisted exporter offsets too.
    clock[0] += rules.EFFICIENCY_LOOP_RETAIN_SECONDS + 1
    assert 'loop="a"' not in collection.metrics()
    # Only the unlooped parser-health counter keeps an offset; every loop series is gone.
    assert {json.loads(key)[0] for key in offsets.counters} <= {
        "agent_efficiency_malformed_records_total"
    }


def test_failed_collector_does_not_apply_stale_retirement(tmp_path):
    class Failed:
        name = "efficiency"
        retired_loops: ClassVar[dict[str, set[str]]] = {"agent_example_total": {"a"}}

        def collect(self):
            raise OSError("unavailable")

    state = State(tmp_path)
    state.observe("agent_example_total", (("loop", "a"),), 100)
    collection = Collection([Failed()], state)
    collection.metrics()
    assert state.value("agent_example_total", (("loop", "a"),)) == 100


def test_retirement_replays_after_collector_restart(tmp_path, monkeypatch):
    from agent_history.efficiency import parser as rules
    from agent_history.metrics.efficiency import EfficiencyCollector

    now = 2000000000.0
    monkeypatch.setattr("agent_history.metrics.efficiency.time.time", lambda: now)
    directory = tmp_path / "collector"
    directory.mkdir()
    path = directory / "efficiency-state.json"
    state = rules.read_efficiency_state(path, now)
    metric = "agent_efficiency_llm_calls_total"
    state["loops"] = {"a": now - rules.EFFICIENCY_LOOP_RETAIN_SECONDS - 1}
    state["totals"] = {metric: {"pi\tpi-local\tsolo\tuser\ta": 100}}
    path.write_text(json.dumps(state))
    offsets = State(tmp_path / "exporter")
    offsets.observe(metric, (("loop", "a"),), 100)
    config = parse_config({})
    # Simulate the process dying after collector persistence, before exporter persistence.
    EfficiencyCollector(config, directory).collect()
    collection = Collection([EfficiencyCollector(config, directory)], offsets)
    collection.metrics()
    assert {json.loads(key)[0] for key in offsets.counters} <= {
        "agent_efficiency_malformed_records_total"
    }
    assert json.loads(path.read_text())["retired_loops"] == {}


def test_render_batches_counter_state_saves(tmp_path, monkeypatch):
    state = State(tmp_path)
    saves = 0
    original = state._save

    def counting_save():
        nonlocal saves
        saves += 1
        original()

    monkeypatch.setattr(state, "_save", counting_save)
    families = [
        Family(
            "agent_example_total",
            "counter",
            "Example.",
            tuple(Sample((("loop", f"loop{n}"),), n + 1) for n in range(10)),
        )
    ]
    exposition(families, state)
    assert saves == 1
    exposition(families, state)
    assert saves == 1
    exposition([], state, retired_loops={"agent_example_total": {"loop0", "loop1"}})
    assert saves == 2


def test_archive_caches_cold_and_versions_walks_until_age_or_new_receipt(tmp_path, monkeypatch):
    from agent_history.metrics import archive as archive_module

    hot, cold = tmp_path / "hot", tmp_path / "cold"
    (hot / "pi-personal").mkdir(parents=True)
    (hot / "pi-personal" / "one.jsonl").write_bytes(b"hot")
    (cold / "pi-personal").mkdir(parents=True)
    (cold / "pi-personal" / "one.jsonl").write_bytes(b"cold")
    (cold / ".versions" / "snap-1").mkdir(parents=True)
    (cold / ".versions" / "snap-1" / "old.jsonl").write_bytes(b"ver")
    receipts = cold / ".archive-receipts"
    receipts.mkdir()
    (receipts / "20260920T000000.000Z.json").write_text('{"jsonl_files":1,"jsonl_bytes":4}\n')

    clock = [1000.0]
    monkeypatch.setattr(archive_module.time, "monotonic", lambda: clock[0])

    walks: list[str] = []
    statvfs_calls: list[str] = []
    real_scandir = archive_module.os.scandir
    real_statvfs = archive_module.os.statvfs

    def spy_scandir(path):
        target = str(path)
        if target == str(hot / "pi-personal"):
            walks.append("hot")
        elif target == str(cold / "pi-personal"):
            walks.append("cold")
        elif target == str(cold / ".versions"):
            walks.append("versions")
        return real_scandir(path)

    def spy_statvfs(path):
        if str(path) == str(cold):
            statvfs_calls.append("cold")
        return real_statvfs(path)

    monkeypatch.setattr(archive_module.os, "scandir", spy_scandir)
    monkeypatch.setattr(archive_module.os, "statvfs", spy_statvfs)

    collector = ArchiveCollector(hot, cold, None, None)
    collector.collect()
    assert "hot" in walks and "cold" in walks and "versions" in walks
    assert len(statvfs_calls) == 1

    # Within cache age and with the same receipt: hot and statvfs still run, cold and .versions do not.
    walks.clear()
    clock[0] += 15.0
    collector.collect()
    assert walks == ["hot"]
    assert len(statvfs_calls) == 2

    # Past cache age (5 minutes): cold and .versions are walked again.
    walks.clear()
    clock[0] += 300.0
    collector.collect()
    assert "hot" in walks and "cold" in walks and "versions" in walks
    assert len(statvfs_calls) == 3

    # Within cache age, a new receipt invalidates the cache early.
    walks.clear()
    clock[0] += 15.0
    (receipts / "20260920T000500.000Z.json").write_text('{"jsonl_files":1,"jsonl_bytes":4}\n')
    collector.collect()
    assert "hot" in walks and "cold" in walks and "versions" in walks
    assert len(statvfs_calls) == 4


def test_archive_unavailable_cold_root_drops_cache_and_publishes_no_cached_counts(
    tmp_path, monkeypatch
):
    from agent_history.metrics import archive as archive_module

    def by_labels(family):
        return {s.labels: s.value for s in family.samples}

    hot, cold = tmp_path / "hot", tmp_path / "cold"
    (hot / "pi-personal").mkdir(parents=True)
    (hot / "pi-personal" / "one.jsonl").write_bytes(b"hot")
    (cold / "pi-personal").mkdir(parents=True)
    (cold / "pi-personal" / "one.jsonl").write_bytes(b"cold")
    (cold / ".versions" / "snap-1").mkdir(parents=True)
    (cold / ".versions" / "snap-1" / "old.jsonl").write_bytes(b"ver")
    receipts = cold / ".archive-receipts"
    receipts.mkdir()
    (receipts / "20260920T000000.000Z.json").write_text('{"jsonl_files":1,"jsonl_bytes":4}\n')

    clock = [1000.0]
    monkeypatch.setattr(archive_module.time, "monotonic", lambda: clock[0])

    collector = ArchiveCollector(hot, cold, None, None)
    initial = {f.name: f for f in collector.collect()}
    assert by_labels(initial["agent_sessions_archive_files"])[(("tier", "cold"),)] == 1

    # Cold root becomes unavailable within the cache window: no cached cold counts are published.
    away = tmp_path / "cold-away"
    cold.rename(away)
    clock[0] += 15.0
    unavailable = {f.name: f for f in collector.collect()}
    assert by_labels(unavailable["agent_sessions_storage_root_available"])[(("tier", "cold"),)] == 0
    assert by_labels(unavailable["agent_sessions_archive_available"])[(("tier", "cold"),)] == 0
    assert by_labels(unavailable["agent_sessions_archive_files"])[(("tier", "cold"),)] == 0
    assert by_labels(unavailable["agent_sessions_archive_bytes"])[(("tier", "cold"),)] == 0
    cold_storage_files = [
        s.value
        for s in unavailable["agent_sessions_storage_files"].samples
        if ("tier", "cold") in s.labels
    ]
    assert all(v == 0 for v in cold_storage_files)
    assert unavailable["agent_sessions_archive_version_snapshots"].samples[0].value == 0
    assert unavailable["agent_sessions_archive_version_files"].samples[0].value == 0
    assert unavailable["agent_sessions_archive_version_bytes"].samples[0].value == 0
    assert unavailable["agent_sessions_archive_receipts"].samples[0].value == 0
    assert unavailable["agent_history_cold_tier_available"].samples[0].value == 0
    assert unavailable["agent_sessions_archive_pending_files"].samples[0].value == 1

    # Restoring the cold root after unavailability does not reuse the pre-unmount cache.
    (away / "pi-personal" / "two.jsonl").write_bytes(b"more")
    (away / ".versions" / "snap-2").mkdir()
    away.rename(cold)
    clock[0] += 15.0
    restored = {f.name: f for f in collector.collect()}
    assert by_labels(restored["agent_sessions_archive_files"])[(("tier", "cold"),)] == 2
    assert restored["agent_sessions_archive_version_snapshots"].samples[0].value == 2

    # A failing storage check/walk also drops the cache.
    (cold / "pi-personal" / "three.jsonl").write_bytes(b"new")
    real_statvfs = archive_module.os.statvfs
    fail_cold = [True]

    def failing_statvfs(path):
        if fail_cold[0] and str(path) == str(cold):
            raise OSError("synthetic cold failure")
        return real_statvfs(path)

    monkeypatch.setattr(archive_module.os, "statvfs", failing_statvfs)
    clock[0] += 15.0
    collector.collect()
    assert collector.section_health["storage"][1] is True

    fail_cold[0] = False
    clock[0] += 15.0
    recovered = {f.name: f for f in collector.collect()}
    assert by_labels(recovered["agent_sessions_archive_files"])[(("tier", "cold"),)] == 3


def test_archive_cached_and_uncached_families_match(tmp_path, monkeypatch):
    from agent_history.metrics import archive as archive_module

    hot, cold = tmp_path / "hot", tmp_path / "cold"
    incoming, conflicts = tmp_path / "incoming", tmp_path / "conflicts"
    (hot / "pi-personal").mkdir(parents=True)
    (hot / "pi-personal" / "one.jsonl").write_bytes(b"hot-one")
    (hot / "pi-personal" / "note.txt").write_text("ignored")
    (cold / "pi-personal").mkdir(parents=True)
    (cold / "pi-personal" / "one.jsonl").write_bytes(b"cold")
    (cold / "claude-local" / "sub").mkdir(parents=True)
    (cold / "claude-local" / "sub" / "two.jsonl").write_bytes(b"two")
    (cold / "codex-empty").mkdir()
    (cold / "root.jsonl").write_bytes(b"root")
    (cold / ".versions" / "snap-1").mkdir(parents=True)
    (cold / ".versions" / "snap-1" / "v.jsonl").write_bytes(b"version")
    receipts = cold / ".archive-receipts"
    receipts.mkdir()
    (receipts / "20260920T000000.000Z.json").write_text('{"jsonl_files":3,"jsonl_bytes":12}\n')
    (receipts / "retired-20260921T000000.000Z.json").write_text('{"archived_at":"x"}\n')
    incoming.mkdir()
    (incoming / "in.jsonl").write_bytes(b"in")
    conflicts.mkdir()

    clock = [1000.0]
    monkeypatch.setattr(archive_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(archive_module.time, "time", lambda: 1790000000.0)
    # Free space moves between collections on a busy disk; this compares the cached walks.
    space = os.statvfs(tmp_path)
    monkeypatch.setattr(archive_module.os, "statvfs", lambda _root: space)

    collector = ArchiveCollector(
        hot,
        cold,
        incoming,
        conflicts,
        retention_days=90,
        namespaces=("pi-personal", "codex-configured"),
    )
    uncached = collector.collect()
    clock[0] += 15.0
    cached = collector.collect()
    fresh = ArchiveCollector(
        hot,
        cold,
        incoming,
        conflicts,
        retention_days=90,
        namespaces=("pi-personal", "codex-configured"),
    ).collect()
    assert cached == uncached
    assert cached == fresh


def test_render_decodes_each_counter_key_at_most_once(tmp_path, monkeypatch):
    from agent_history.metrics import collection as collection_module
    from agent_history.metrics.collection import render

    families = [
        Family(
            f"agent_example_{idx}_total",
            "counter",
            "Example.",
            tuple(Sample((("loop", f"loop{n}"),), idx + n + 1) for n in range(6)),
        )
        for idx in range(5)
    ]
    families.append(
        Family(
            "agent_example_latency_seconds",
            "histogram",
            "Latency.",
            (
                Sample((("le", "1"), ("loop", "loop1")), 1, "agent_example_latency_seconds_bucket"),
                Sample(
                    (("le", "+Inf"), ("loop", "loop1")), 1, "agent_example_latency_seconds_bucket"
                ),
                Sample((("loop", "loop1"),), 0.5, "agent_example_latency_seconds_sum"),
                Sample((("loop", "loop1"),), 1, "agent_example_latency_seconds_count"),
            ),
        )
    )
    seed_dir = tmp_path / "seed"
    render(families, State(seed_dir))
    counters_json = (seed_dir / "counters.json").read_text()

    expected_dir = tmp_path / "expected"
    expected_dir.mkdir()
    (expected_dir / "counters.json").write_text(counters_json)
    actual_dir = tmp_path / "actual"
    actual_dir.mkdir()
    (actual_dir / "counters.json").write_text(counters_json)

    retired = {f"agent_example_{idx}_total": {"loop0"} for idx in range(5)}
    expected = render(families, State(expected_dir), retired_loops=retired)

    actual_state = State(actual_dir)
    initial_keys = len(actual_state.counters)
    decodes = 0
    real_loads = collection_module.json.loads

    def counting_loads(payload, *args, **kwargs):
        nonlocal decodes
        decodes += 1
        return real_loads(payload, *args, **kwargs)

    monkeypatch.setattr(collection_module.json, "loads", counting_loads)
    actual = render(families, actual_state, retired_loops=retired)

    assert actual == expected
    assert decodes <= initial_keys


def test_archive_transient_walk_oserror_is_not_cached(tmp_path, monkeypatch):
    from agent_history.metrics import archive as archive_module

    def by_labels(family):
        return {s.labels: s.value for s in family.samples}

    hot, cold = tmp_path / "hot", tmp_path / "cold"
    (hot / "pi-personal").mkdir(parents=True)
    (hot / "pi-personal" / "one.jsonl").write_bytes(b"hot")
    (cold / "pi-personal").mkdir(parents=True)
    (cold / "pi-personal" / "one.jsonl").write_bytes(b"cold")
    (cold / ".versions" / "snap-1").mkdir(parents=True)
    (cold / ".versions" / "snap-1" / "old.jsonl").write_bytes(b"ver")
    receipts = cold / ".archive-receipts"
    receipts.mkdir()
    (receipts / "20260920T000000.000Z.json").write_text('{"jsonl_files":1,"jsonl_bytes":4}\n')

    clock = [1000.0]
    monkeypatch.setattr(archive_module.time, "monotonic", lambda: clock[0])

    real_scandir = archive_module.os.scandir
    fail_paths = {str(cold / "pi-personal"), str(cold / ".versions" / "snap-1")}
    walks: list[str] = []

    def spy_scandir(path):
        target = str(path)
        if target in fail_paths:
            raise OSError("transient nfs error")
        if target == str(cold / "pi-personal"):
            walks.append("cold")
        elif target == str(cold / ".versions"):
            walks.append("versions")
        return real_scandir(path)

    monkeypatch.setattr(archive_module.os, "scandir", spy_scandir)

    collector = ArchiveCollector(hot, cold, None, None)
    partial = {f.name: f for f in collector.collect()}
    assert collector.section_health["storage"][1] is False
    assert collector.section_health["archive"][1] is False
    assert by_labels(partial["agent_sessions_archive_files"])[(("tier", "cold"),)] == 0
    assert partial["agent_sessions_archive_version_files"].samples[0].value == 0

    # After the transient error clears, neither incomplete walk was cached.
    fail_paths.clear()
    walks.clear()
    clock[0] += 15.0
    recovered = {f.name: f for f in collector.collect()}
    assert by_labels(recovered["agent_sessions_archive_files"])[(("tier", "cold"),)] == 1
    assert recovered["agent_sessions_archive_version_files"].samples[0].value == 1
    assert "cold" in walks and "versions" in walks

    # The now-complete walks are cached on the following scrape.
    walks.clear()
    clock[0] += 15.0
    collector.collect()
    assert walks == []
