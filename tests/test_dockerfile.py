from pathlib import Path


def test_image_installs_from_the_lock():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "uv.lock" in dockerfile
    assert "uv sync --locked" in dockerfile
    assert "pip --python" not in dockerfile
