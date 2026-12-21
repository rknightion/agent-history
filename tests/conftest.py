"""Hermetic telemetry environment for the whole suite.

The shell that runs the tests may export OpenTelemetry settings (an OTLP endpoint, headers, a service
name). Left in place they would make every subprocess and every in-process `telemetry.setup` start real
exporters against whatever the shell points at, slow down shutdown and change diagnostics.

Every `OTEL_*` variable is therefore removed when pytest loads this file, before any test module is
imported or any subprocess is started, and again around each test. A test that covers telemetry sets its
own variables with `monkeypatch.setenv`, pointing at a loopback receiver it started itself.
"""

import os

import pytest
import sharding

_PREFIX = "OTEL_"


def _scrub(environ) -> list[str]:
    names = [name for name in environ if name.upper().startswith(_PREFIX)]
    for name in names:
        del environ[name]
    return names


# Inherited variables are dropped here so that subprocesses spawned with the default environment, and
# collection-time imports, never see them.
_scrub(os.environ)


@pytest.fixture(autouse=True)
def _isolated_telemetry_environment(monkeypatch):
    for name in [name for name in os.environ if name.upper().startswith(_PREFIX)]:
        monkeypatch.delenv(name)
    yield


def pytest_addoption(parser):
    parser.addoption(
        "--shard",
        metavar="I/N",
        default=None,
        help="run only shard I of N (1 <= I <= N): whole test files, balanced by recorded run time",
    )


def pytest_collection_modifyitems(config, items):
    text = config.getoption("--shard")
    if text is None:
        return
    try:
        shard = sharding.parse_shard(text)
        weights = sharding.load_weights()
    except (ValueError, OSError) as error:
        raise pytest.UsageError(f"--shard: {error}") from error
    kept, dropped = sharding.select(items, lambda item: item.nodeid, shard, weights)
    items[:] = kept
    config.hook.pytest_deselected(items=dropped)


def pytest_report_header(config):
    text = config.getoption("--shard")
    return (
        None if text is None else f"shard {text}: whole test files, balanced by recorded run time"
    )
