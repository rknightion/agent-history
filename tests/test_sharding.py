"""The shard assignment covers every file exactly once and is the same for every shard."""

import pytest

import sharding


def _nodeid(item: str) -> str:
    return item


def _items(files: dict[str, int]) -> list[str]:
    return [f"tests/{name}::test_{n}" for name, tests in files.items() for n in range(tests)]


@pytest.mark.parametrize(
    "text", ["0/4", "5/4", "1/0", "1", "a/b", "1/4/2", "-1/4", " 1/4", "1/4 ", ""]
)
def test_parse_shard_rejects_malformed_values(text):
    with pytest.raises(ValueError):
        sharding.parse_shard(text)


def test_parse_shard_reads_index_and_count():
    assert sharding.parse_shard("3/4") == (3, 4)
    assert sharding.parse_shard("1/1") == (1, 1)


@pytest.mark.parametrize("count", [1, 2, 3, 4, 7, 40])
def test_shards_partition_the_collection_exactly(count):
    files = {f"test_f{n}.py": (n * 7) % 11 + 1 for n in range(25)}
    items = _items(files)
    weights = {f"tests/test_f{n}.py": float((n * 5) % 9) for n in range(0, 25, 2)}
    kept_total: list[str] = []
    for index in range(1, count + 1):
        kept, dropped = sharding.select(items, _nodeid, (index, count), weights)
        assert sorted(kept + dropped) == sorted(items)
        assert not set(kept) & set(dropped)
        kept_total += kept
    assert sorted(kept_total) == sorted(items)
    assert len(kept_total) == len(set(kept_total))


def test_a_file_is_never_split_across_shards():
    items = _items({"test_a.py": 30, "test_b.py": 30, "test_c.py": 5})
    owners: dict[str, set[int]] = {}
    for index in range(1, 4):
        kept, _ = sharding.select(items, _nodeid, (index, 3), {})
        for item in kept:
            owners.setdefault(sharding.file_of(item), set()).add(index)
    assert all(len(shards) == 1 for shards in owners.values())
    assert len(owners) == 3


def test_assignment_ignores_input_order_and_stale_weights():
    counts = {"tests/a.py": 3, "tests/b.py": 9, "tests/c.py": 1, "tests/d.py": 4}
    weights = {"tests/a.py": 30.0, "tests/gone.py": 999.0}
    forward = sharding.assign(counts, weights, 2)
    backward = sharding.assign(dict(reversed(list(counts.items()))), weights, 2)
    assert forward == backward
    assert set(forward) == set(counts)


def test_heaviest_files_are_spread_first():
    counts = {f"tests/f{n}.py": 1 for n in range(4)}
    weights = {"tests/f0.py": 100.0, "tests/f1.py": 90.0, "tests/f2.py": 10.0, "tests/f3.py": 5.0}
    assigned = sharding.assign(counts, weights, 2)
    assert assigned["tests/f0.py"] != assigned["tests/f1.py"]
    assert assigned["tests/f2.py"] == assigned["tests/f1.py"]


def test_committed_weights_are_a_table_of_positive_seconds():
    weights = sharding.load_weights()
    assert weights
    assert all(name.startswith("tests/") and name.endswith(".py") for name in weights)
    assert all(seconds > 0 for seconds in weights.values())
