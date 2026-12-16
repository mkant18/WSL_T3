"""Exercise public CLI -> real process -> disk state -> evidence -> freshness gate."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "fixtures/integration_journey/cli_app.py"
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "GIT_AUTHOR_NAME": "test",
       "GIT_COMMITTER_NAME": "test", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_EMAIL": "t@t"}


def cli(repo, *args, extra=None):
    return subprocess.run([sys.executable, "-m", "wsl_t3.cli", "journey", *map(str, args)],
                          cwd=repo, env={**ENV, **(extra or {})}, text=True, capture_output=True, timeout=20)


@pytest.fixture
def case(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_bytes(APP.read_bytes())
    (repo / ".gitignore").write_text(".evidence/\n__pycache__/\n")
    contract = {"tier": "tier1", "stage": "PR/internal merge", "reason": "customer import",
                "mode": "refactor", "journeys": [{"id": "import", "requirements": ["R1"],
                "actor": "CLI customer", "initial_state": "empty store", "entrypoint": "python app.py",
                "actions": ["write", "restart and read", "reject missing input"],
                "boundaries": ["CLI", "disk"], "test": "app.py", "mocks": [], "gaps": [],
                "assertions": [{"id": "persist", "outcome": "happy", "expect": "record read after restart"},
                               {"id": "reject", "outcome": "negative", "expect": "missing record rejected"}]}]}
    (repo / "contract.json").write_text(json.dumps(contract))
    for args in [("init", "-q"), ("add", "."), ("commit", "-qm", "base")]:
        subprocess.run(["git", *args], cwd=repo, env=ENV, check=True, capture_output=True)
    return repo, repo / ".evidence/receipt.json", contract


def run(case, phase="green", extra=None, command=None, timeout=5, base=None):
    repo, receipt, _ = case
    return cli(repo, "run", "--contract", "contract.json", "--receipt", receipt, "--phase", phase,
               "--timeout", timeout, *(["--base", base] if base else []),
               "--", *(command or [sys.executable, "app.py"]), extra=extra)


def proof(case):
    assert run(case, "base").returncode == 0
    assert run(case, "sensitivity", extra={"BROKEN_JOURNEY": "1"}).returncode == 1
    assert run(case).returncode == 0


def test_real_disk_journey_proof_and_untracked_staleness(case):
    proof(case)
    repo, receipt, _ = case
    good = cli(repo, "check", "--receipt", receipt)
    assert good.returncode == 0, good.stdout + good.stderr
    d = json.loads(receipt.read_text())
    assert [r["exit_code"] for r in d["runs"]] == [0, 1, 0]
    assert "persisted record: True" in Path(d["runs"][-1]["stdout"]["path"]).read_text()
    (repo / "new_test.py").write_text("assert False\n")
    stale = cli(repo, "check", "--receipt", receipt)
    assert stale.returncode == 1 and "stale" in stale.stdout


def test_changed_source_and_artifact_tampering(case):
    proof(case)
    repo, receipt, _ = case
    d = json.loads(receipt.read_text())
    Path(d["runs"][-1]["stdout"]["path"]).write_text("forged")
    assert cli(repo, "check", "--receipt", receipt).returncode == 1
    (repo / "app.py").write_text("raise SystemExit(0)\n")
    assert cli(repo, "check", "--receipt", receipt).returncode == 1


def test_green_without_sensitivity_is_incomplete(case):
    assert run(case).returncode == 0
    assert cli(case[0], "check", "--receipt", case[1]).returncode == 1


@pytest.mark.parametrize("edit", [
    lambda c: c["journeys"][0].update(assertions=[]),
    lambda c: c["journeys"][0].update(mocks=["disk"]),
    lambda c: c["journeys"][0].update(gaps=["not run"]),
    lambda c: c.update(tier="tier2"),  # release identity required
])
def test_invalid_contract_blocks_before_running(case, edit):
    repo, _, contract = case
    edit(contract)
    (repo / "contract.json").write_text(json.dumps(contract))
    r = run(case)
    assert r.returncode == 2, r.stdout + r.stderr


def test_exit_zero_and_empty_results_do_not_prove_journey(case):
    assert run(case, command=[sys.executable, "-c", "print('success')"]).returncode == 1
    assert cli(case[0], "check", "--receipt", case[1]).returncode == 1


def test_timeout_and_missing_command_are_blocked_receipts(case):
    assert run(case, command=[sys.executable, "-c", "import time; time.sleep(20)"], timeout=.1).returncode == 2
    assert json.loads(case[1].read_text())["runs"][-1]["status"] == "blocked"
    assert run(case, command=["no-such-journey-command-abc"]).returncode == 2


def test_large_logs_bounded_and_reported(case):
    r = run(case, command=[sys.executable, "-c", "print('x'*2000000)"])
    assert r.returncode == 1
    d = json.loads(case[1].read_text())["runs"][-1]
    assert d["stdout"]["truncated"] and Path(d["stdout"]["path"]).stat().st_size <= 1048576


def test_inputs_changing_during_run_invalidate_receipt(case):
    command = [sys.executable, "-c", "from pathlib import Path; Path('new.py').write_text('x')"]
    assert run(case, command=command).returncode == 1
    assert cli(case[0], "check", "--receipt", case[1]).returncode == 1


def test_evidence_must_be_ignored_or_external(case):
    repo, _, _ = case
    r = cli(repo, "run", "--contract", "contract.json", "--receipt", "receipt.json", "--", sys.executable, "app.py")
    assert r.returncode == 2 and not (repo / "receipt.json").exists()


def test_stop_hook_opt_in_validates_clean_tree_and_keeps_cap(case, tmp_path):
    proof(case)
    repo, receipt, _ = case
    hook = ROOT / "harness/hooks/stop_verify.py"
    env = {**ENV, "WSL_T3_JOURNEY_RECEIPT": str(receipt),
           "WSL_T3_STOP_VERIFY_STATE_DIR": str(tmp_path / "hook-state")}
    env.pop("WSL_T3_STOP_VERIFY_CMD", None)
    payload = json.dumps({"cwd": str(repo), "session_id": "journey-test"})

    def stop():
        return subprocess.run([sys.executable, str(hook)], input=payload, env=env,
                              capture_output=True, text=True, timeout=10)

    assert stop().returncode == 0
    (repo / "untracked_test.py").write_text("assert False")
    assert [stop().returncode for _ in range(4)] == [2, 2, 2, 0]


def test_base_is_actual_requested_commit_and_change_red_green(case):
    repo, receipt, contract = case
    # New assertion runner is carried into base, while actual product code stays old.
    (repo / "product.py").write_text("VALUE = 'old'\n")
    subprocess.run(["git", "add", "."], cwd=repo, env=ENV, check=True)
    subprocess.run(["git", "commit", "-qm", "old product"], cwd=repo, env=ENV, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "product.py").write_text("VALUE = 'new'\n")
    (repo / "probe.py").write_text(
        "import json, os\nfrom pathlib import Path\nfrom product import VALUE\n"
        "ok = VALUE == 'new'\nPath(os.environ['WSL_T3_JOURNEY_RESULTS']).write_text(json.dumps({"
        "'cleanup':'pass','assertions':[{'id':'persist','status':'pass' if ok else 'fail'},"
        "{'id':'reject','status':'pass'}]}))\nraise SystemExit(0 if ok else 1)\n")
    contract.update(mode="change", test_files=["probe.py"])
    (repo / "contract.json").write_text(json.dumps(contract))
    command = [sys.executable, "probe.py"]
    subprocess.run(["git", "add", "."], cwd=repo, env=ENV, check=True)
    subprocess.run(["git", "commit", "-qm", "new product and test"], cwd=repo, env=ENV, check=True)
    assert run(case, "red", command=command, base=base).returncode == 1
    assert run(case, command=command).returncode == 0
    assert cli(repo, "check", "--receipt", receipt).returncode == 0
    d = json.loads(receipt.read_text())
    assert d["runs"][0]["execution_head"] == base
    assert not Path(d["runs"][0]["execution_cwd"]).exists()


def test_declared_environment_change_invalidates(case):
    repo, receipt, contract = case
    contract["env_names"] = ["JOURNEY_TEST_CONTEXT"]
    (repo / "contract.json").write_text(json.dumps(contract))
    proof(case)
    r = cli(repo, "check", "--receipt", receipt, extra={"JOURNEY_TEST_CONTEXT": "different"})
    assert r.returncode == 1 and "stale" in r.stdout


def test_timeout_check_is_blocked_not_pass(case):
    assert run(case, command=[sys.executable, "-c", "import time;time.sleep(20)"], timeout=.1).returncode == 2
    assert cli(case[0], "check", "--receipt", case[1]).returncode == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group ownership")
def test_timeout_kills_owned_descendant(case):
    repo, receipt, _ = case
    command = [sys.executable, "-c", "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',"
               "\"import time; from pathlib import Path; time.sleep(1);Path('.evidence/leaked').write_text('bad')\"]);time.sleep(20)"]
    assert run(case, command=command, timeout=.1).returncode == 2
    # A real wait belongs here: the descendant's observable consequence would happen after 1s.
    import time
    time.sleep(1.2)
    assert not (repo / ".evidence/leaked").exists()


def test_concurrent_receipt_writers_are_blocked(case):
    repo, receipt, _ = case
    receipt.parent.mkdir(parents=True)
    receipt.with_name(receipt.name + ".lock").write_text("another-writer")
    r = run(case)
    assert r.returncode == 2 and "already in use" in r.stdout
    assert not receipt.exists()


def test_tier2_requires_correct_tier_and_release_identity(case):
    proof(case)
    repo, receipt, contract = case
    too_low = cli(repo, "check", "--receipt", receipt, "--tier", "tier2")
    assert too_low.returncode == 1 and "below required tier" in too_low.stdout
    contract.update(tier="tier2", stage="shipping/production/exposed", release_build="synthetic-release-v1")
    (repo / "contract.json").write_text(json.dumps(contract))
    case = (repo, receipt.with_name("tier2.json"), contract)
    proof(case)
    assert cli(repo, "check", "--receipt", case[1], "--tier", "tier2").returncode == 0


def test_stop_receipt_does_not_bypass_explicit_verification(case, tmp_path):
    repo, receipt, _ = case
    (repo / "app.py").write_text((repo / "app.py").read_text() + "\n# changed\n")
    proof(case)
    env = {**ENV, "WSL_T3_JOURNEY_RECEIPT": str(receipt), "WSL_T3_STOP_VERIFY_CMD": "exit 1",
           "WSL_T3_STOP_VERIFY_STATE_DIR": str(tmp_path / "state")}
    r = subprocess.run([sys.executable, str(ROOT / "harness/hooks/stop_verify.py")],
                       input=json.dumps({"cwd": str(repo), "session_id": "explicit-verify"}), env=env,
                       text=True, capture_output=True, timeout=10)
    assert r.returncode == 2 and "failed (exit 1)" in r.stderr
