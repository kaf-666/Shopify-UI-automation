"""CLI forwarding and inventory guard for transport/reduction experiments."""

from __future__ import annotations

import pytest

from scripts import run_website_smoke_v1 as cli


def test_transport_experiment_requires_traffic_inventory(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "ARTIFACT_ROOT", tmp_path)
    with pytest.raises(SystemExit) as error:
        cli.main([
            "--site", "mondressy",
            "--viewport", "desktop",
            "--transport-experiment", "static-cache-v1",
        ])
    assert error.value.code == 2


def test_cli_forwards_transport_and_reduction_experiments(monkeypatch, tmp_path):
    captured = {}

    def fake_run_viewport(viewport, artifact_dir, **kwargs):
        captured.update({"viewport": viewport, **kwargs})
        raise RuntimeError("STOP_AFTER_CAPTURE")

    monkeypatch.setattr(cli, "ARTIFACT_ROOT", tmp_path)
    monkeypatch.setattr(cli, "run_viewport", fake_run_viewport)

    code = cli.main([
        "--site", "mondressy",
        "--viewport", "desktop",
        "--traffic-inventory",
        "--transport-experiment", "static-cache-v1",
        "--traffic-reduction", "telemetry-v1",
    ])

    assert code == 1
    assert captured["viewport"] == "desktop"
    assert captured["transport_experiment"] == "static-cache-v1"
    assert captured["traffic_reduction"] is not None
    assert captured["traffic_inventory"] is not None
