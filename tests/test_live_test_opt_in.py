"""Pytest's live-test gate must not probe egress unless explicitly enabled."""
from __future__ import annotations

import runpy
import urllib.request
from pathlib import Path


def _load_conftest():
    return runpy.run_path(str(Path(__file__).with_name("conftest.py")))


def test_live_tests_do_not_probe_network_by_default(monkeypatch):
    calls = []

    def forbidden_probe(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("pytest startup must not probe public Internet by default")

    monkeypatch.delenv("IRALENS_TEST_ALLOW_LIVE", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_probe)
    config = _load_conftest()

    assert calls == []
    assert config["NETWORK"] is False
    assert config["LIVE_TESTS_OPTED_IN"] is False


def test_live_tests_probe_only_after_explicit_opt_in(monkeypatch):
    calls = []

    class Response:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def permitted_probe(*args, **kwargs):
        calls.append((args, kwargs))
        return Response()

    monkeypatch.setenv("IRALENS_TEST_ALLOW_LIVE", "1")
    monkeypatch.setattr(urllib.request, "urlopen", permitted_probe)
    config = _load_conftest()

    assert len(calls) == 1
    assert config["NETWORK"] is True
    assert config["LIVE_TESTS_OPTED_IN"] is True
