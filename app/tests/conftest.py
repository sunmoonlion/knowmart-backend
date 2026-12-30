import os
import runpy
from pathlib import Path

import pytest


@pytest.fixture
def celery_probe_config(tmp_path, monkeypatch):
    """Load the shared deployment policy only for opt-in real broker tests."""
    if os.environ.get("CELERY_PROBE_TEST_BROKER_URL"):
        backend = Path(__file__).resolve().parents[2]
        probe = (
            backend.parents[1] / "sunmoonun/scripts/local-integration/broker_probe.py"
        )
        runpy.run_path(str(probe))["configure"](backend, tmp_path, monkeypatch)
