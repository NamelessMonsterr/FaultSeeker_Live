"""A deployment that already shares a short access code can keep it, but only by saying so explicitly."""
import importlib

import pytest

from faultseeker.server import settings


def _reload(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(settings)


def test_a_short_code_is_a_startup_problem_by_default(monkeypatch):
    s = _reload(monkeypatch, FAULTSEEKER_ACCESS_CODE="abc123", RENDER="true")
    problems = s.startup_problems()
    assert any("at least 12 characters" in p for p in problems), problems


def test_the_opt_in_keeps_an_already_shared_short_code(monkeypatch):
    s = _reload(monkeypatch, FAULTSEEKER_ACCESS_CODE="abc123", FAULTSEEKER_ALLOW_SHORT_ACCESS_CODE="1", RENDER="true")
    assert not any("at least 12 characters" in p for p in s.startup_problems())
