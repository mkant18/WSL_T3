import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import fixture_projects  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("WSL_T3_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("WSL_T3_STAGED_DIR", str(tmp_path / "staged"))
    monkeypatch.setenv("WSL_T3_PROJECTS_ROOT", str(fixture_projects.build(tmp_path / "projects")))
    from wsl_t3 import config
    return config.load()


@pytest.fixture(autouse=True)
def _no_shim_log(monkeypatch):
    """Keep host-payload tests from appending to the real $STATE/shim_inject.jsonl."""
    monkeypatch.setenv("WSL_T3_SHIM_NO_LOG", "1")


@pytest.fixture(autouse=True)
def _all_hints(monkeypatch):
    """Shim tests use synthetic hint names; real runs drop hints for skills that are not installed."""
    monkeypatch.setenv("WSL_T3_SHIM_ALL_HINTS", "1")


@pytest.fixture(autouse=True)
def _hermetic_jev_budget(tmp_path, monkeypatch):
    """Never let a test read or write the real ~/.agents/cache/jev-budget ledger."""
    monkeypatch.setenv("JEV_BUDGET_PATH", str(tmp_path / "jev-budget-test.sqlite3"))


@pytest.fixture(autouse=True)
def _hermetic_feedback_log(tmp_path, monkeypatch):
    """Never let a test append to the real ~/.agents/cache/skillroute-feedback.jsonl."""
    monkeypatch.setenv("SKILLROUTE_FEEDBACK_PATH", str(tmp_path / "feedback-test.jsonl"))
