"""Opt-in journey evidence capture. Receipts are review aids, not attestations.

No test frameworks, shell evaluation, automatic installations or network calls.
The caller supplies a contract and a real command that writes assertion results
at WSL_T3_JOURNEY_RESULTS. See docs/INTEGRATION_JOURNEY.md for the wire format.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import threading
import tempfile
import time
import uuid

LOG_LIMIT = 1024 * 1024
TOTAL_LIMIT = 20 * LOG_LIMIT


def _git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL, timeout=10).rstrip(b"\n")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _read(path):
    if path.stat().st_size > LOG_LIMIT:
        raise ValueError(f"JSON exceeds {LOG_LIMIT} bytes: {path}")
    return json.loads(path.read_text())


def _write(path, data):
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def snapshot(root):
    """Hash names and contents of tracked + nonignored untracked inputs, bounded memory."""
    paths = sorted(set(_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")))
    h = hashlib.sha256()
    for name in paths:
        if not name:
            continue
        p = root / os.fsdecode(name)
        h.update(name + b"\0")
        if p.is_symlink():
            h.update(b"symlink\0" + os.fsencode(os.readlink(p)))
        elif p.is_file():
            h.update(str(p.stat().st_mode).encode() + b"\0")
            with p.open("rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
        elif p.is_dir():
            # Submodule contents must not silently disappear from the fingerprint.
            raise ValueError(f"directory/submodule input needs an explicit external gate: {p}")
        else:
            h.update(b"deleted")
        h.update(b"\0")
    return {"repo": str(root), "head": _git(root, "rev-parse", "HEAD").decode(), "diff_hash": h.hexdigest()}


def _contract(data):
    if not isinstance(data, dict) or data.get("tier") not in ("tier1", "tier2"):
        raise ValueError("contract requires tier1 or tier2; tier0 needs no receipt")
    if data.get("mode") not in ("change", "refactor") or not data.get("stage") or not data.get("reason"):
        raise ValueError("contract requires mode change/refactor, stage and reason")
    if data["tier"] == "tier2" and not data.get("release_build"):
        raise ValueError("tier2 requires release_build identity")
    if not isinstance(data.get("test_files", []), list) or not all(isinstance(n, str) for n in data.get("test_files", [])):
        raise ValueError("test_files must be a list of repo-relative test paths")
    journeys = data.get("journeys")
    if not isinstance(journeys, list) or not journeys:
        raise ValueError("no journeys")
    ids, journey_ids = set(), set()
    for j in journeys:
        if not isinstance(j, dict) or not all(j.get(k) for k in
                ("id", "requirements", "actor", "initial_state", "entrypoint", "actions", "boundaries", "test")):
            raise ValueError("incomplete customer journey contract")
        if j["id"] in journey_ids:
            raise ValueError("duplicate journey id")
        journey_ids.add(j["id"])
        if j.get("mocks") != [] or j.get("gaps") != []:
            raise ValueError("required journeys must declare empty mocks/gaps; narrow the claim or report blocked")
        assertions = j.get("assertions")
        if not isinstance(assertions, list) or not assertions:
            raise ValueError("no assertions")
        outcomes = set()
        for a in assertions:
            if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a["id"] or not a.get("expect"):
                raise ValueError("assertions need unique id and observable expect")
            if a["id"] in ids or a.get("outcome") not in ("happy", "negative"):
                raise ValueError("duplicate assertion or unknown outcome")
            ids.add(a["id"])
            outcomes.add(a["outcome"])
        if outcomes != {"happy", "negative"}:
            raise ValueError("each journey requires happy and negative assertions")
    return ids


def _context(root, contract):
    """Only explicitly declared environment/config inputs; never persist values."""
    names = contract.get("env_names", [])
    files = contract.get("config_files", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("env_names must be a list of names")
    if not isinstance(files, list) or not all(isinstance(n, str) for n in files):
        raise ValueError("config_files must be repo-relative paths")
    values = {n: os.environ.get(n) for n in names}
    config_hashes = {}
    for name in files:
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("missing or external config input")
        if path.stat().st_size > LOG_LIMIT:
            raise ValueError("config input exceeds 1MiB")
        config_hashes[name] = _digest(path.read_bytes())
    return _digest(json.dumps({"env": values, "config": config_hashes}, sort_keys=True).encode())


def _results(path, ids):
    report = _read(path)
    rows = report.get("assertions") if isinstance(report, dict) else None
    if not isinstance(rows, list) or not rows or report.get("cleanup") != "pass":
        raise ValueError("missing assertions or cleanup did not pass")
    if any(not isinstance(a, dict) or a.get("status") not in ("pass", "fail") for a in rows):
        raise ValueError("invalid assertion status")
    if len(rows) != len(ids) or {a.get("id") for a in rows} != ids:
        raise ValueError("assertion IDs do not match contract (no zero-test success)")
    return report


def _artifact(path, truncated=False):
    return {"path": str(path), "sha256": _digest(path.read_bytes()), "truncated": truncated}


def _verify_artifact(item):
    path = Path(item["path"])
    if path.is_symlink() or path.stat().st_size > LOG_LIMIT or _digest(path.read_bytes()) != item["sha256"]:
        raise ValueError(f"changed/oversized artifact: {path}")
    return path


def _drain(pipe, path, state):
    count = 0
    try:
        with pipe, path.open("wb") as f:
            while chunk := pipe.read(65536):
                f.write(chunk[:max(0, LOG_LIMIT - count)])
                count += len(chunk)
        state["truncated"] = count > LOG_LIMIT
    except OSError:
        state["error"] = "log capture failed"



def _stop(proc):
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def run(receipt, contract, argv, *, root=None, phase="green", timeout=300, base=None):
    """One writer per receipt; stale locks require explicit human inspection."""
    root = Path(_git(Path(root or Path.cwd()), "rev-parse", "--show-toplevel").decode()).resolve()
    receipt = Path(receipt).resolve()
    _validate_location(root, receipt)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    lock = receipt.with_name(receipt.name + ".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as e:
        raise ValueError("receipt already in use; inspect its .lock file before retrying") from e
    try:
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()) + "\n")
        return _run(receipt, contract, argv, root=root, phase=phase, timeout=timeout, base=base)
    finally:
        lock.unlink(missing_ok=True)


def _validate_location(root, receipt):
    if receipt.is_relative_to(root):
        rel = receipt.parent.relative_to(root)
        ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--", str(rel) + "/"], timeout=5)
        tracked = _git(root, "ls-files", "--", str(rel))
        if rel == Path(".") or ignored.returncode or tracked:
            raise ValueError("receipt directory must be ignored (with no tracked files) or external")


def _run(receipt, contract, argv, *, root=None, phase="green", timeout=300, base=None):
    """Run once, persist raw failure too; return CLI status plus compact summary."""
    if phase not in ("base", "red", "sensitivity", "green"):
        raise ValueError("unknown execution phase")
    if not argv or not math.isfinite(timeout) or not 0 < timeout <= 900:
        raise ValueError("command and finite timeout 0 < seconds <= 900 required")
    root = Path(_git(Path(root or Path.cwd()), "rev-parse", "--show-toplevel").decode()).resolve()
    receipt = Path(receipt).resolve()
    _validate_location(root, receipt)
    data = _read(Path(contract))
    ids = _contract(data)
    before = snapshot(root)
    before["context_hash"] = _context(root, data)
    contract_hash = _digest(json.dumps(data, sort_keys=True).encode())
    previous = _read(receipt) if receipt.exists() else None
    if previous is not None and (not isinstance(previous, dict) or previous.get("version") != 1
                                 or not isinstance(previous.get("runs"), list)):
        raise ValueError("invalid existing receipt")
    base_ref = base or (previous or {}).get("base") or "HEAD"
    base_sha = _git(root, "rev-parse", "--verify", "--end-of-options", base_ref + "^{commit}").decode()
    if previous and (previous.get("inputs") != before or previous.get("contract_hash") != contract_hash
                     or previous.get("base") != base_sha):
        raise ValueError("stale receipt: choose a new receipt path after input/base/contract changes")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    # Bound all regular data in the owned evidence tree; never prune another run.
    evidence = receipt.parent / (receipt.stem + "-runs")
    if evidence.exists() and sum(p.stat().st_size for p in evidence.rglob("*") if p.is_file()) > TOTAL_LIMIT - 3 * LOG_LIMIT:
        raise ValueError("20MiB evidence budget exhausted; archive this receipt and choose a new path")
    outdir = evidence / uuid.uuid4().hex
    outdir.mkdir(parents=True, mode=0o700)
    results = outdir / "results.json"
    started = time.time()
    baseline = None
    execution_root = root
    record = {"phase": phase, "argv": argv, "cwd": str(root), "started": started,
              "exit_code": None, "status": "blocked", "error": "", "env_names": ["WSL_T3_JOURNEY_RESULTS"]}
    stdout, stderr = outdir / "stdout.log", outdir / "stderr.log"
    stdout.touch(); stderr.touch()
    threads, states, proc = [], [{}, {}], None
    try:
        if phase in ("base", "red"):
            baseline = tempfile.TemporaryDirectory(prefix="baseline-", dir=outdir)
            execution_root = Path(baseline.name)
            subprocess.run(["git", "-C", str(root), "worktree", "add", "--quiet", "--detach",
                            str(execution_root), base_sha], check=True, capture_output=True, timeout=20)
            # Carry only explicitly named test files into the base, never runtime code.
            # Their contents also belong to the current input fingerprint.
            for name in data.get("test_files", []):
                source_path = root / name
                src = source_path.resolve()
                dst = execution_root / name
                if not src.is_relative_to(root) or Path(name).is_absolute() or ".." in Path(name).parts:
                    raise ValueError("test_files must be repo-relative files")
                if not src.is_file() or source_path.is_symlink():
                    raise ValueError("test_files must be regular files")
                if dst.is_symlink() or not dst.resolve().is_relative_to(execution_root):
                    raise ValueError("baseline test destination escapes worktree")
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
        record["execution_head"] = _git(execution_root, "rev-parse", "HEAD").decode()
        record["execution_cwd"] = str(execution_root)
        execution_env = {**os.environ, "WSL_T3_JOURNEY_RESULTS": str(results)}
        if phase in ("base", "red"):
            # Prefer baseline Python sources over an editable install of the changed tree.
            execution_env["PYTHONPATH"] = os.pathsep.join((str(execution_root / "src"), str(execution_root)))
        proc = subprocess.Popen(argv, cwd=execution_root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=os.name == "posix",
                                env=execution_env)
        for pipe, path, state in zip((proc.stdout, proc.stderr), (stdout, stderr), states):
            t = threading.Thread(target=_drain, args=(pipe, path, state), daemon=True)
            t.start(); threads.append(t)
        record["exit_code"] = proc.wait(timeout=timeout)
        record["status"] = "pass" if proc.returncode == 0 else "fail"
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        record["error"] = type(e).__name__  # no command/environment values in error text
    finally:
        if proc is not None:
            try:
                _stop(proc)  # includes descendants retaining pipes, even when parent exited
            except (OSError, subprocess.SubprocessError):
                record.update(status="blocked", error="owned process cleanup failed")
        for t in threads:
            t.join(timeout=5)
        if any(t.is_alive() for t in threads) or any(state.get("error") for state in states):
            record.update(status="blocked", error="log capture did not finish")
        if baseline is not None:
            try:
                cleaned = subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force",
                                          str(execution_root)], capture_output=True, timeout=10)
                baseline.cleanup()
                if cleaned.returncode:
                    record.update(status="blocked", error="baseline worktree cleanup failed")
            except (OSError, subprocess.SubprocessError):
                record.update(status="blocked", error="baseline worktree cleanup failed")
    record.update(finished=time.time(), duration=round(time.time() - started, 3),
                  stdout=_artifact(stdout, states[0].get("truncated", False)),
                  stderr=_artifact(stderr, states[1].get("truncated", False)))
    try:
        report = _results(results, ids)
        record["results"] = _artifact(results)
        if record["status"] == "pass" and any(a["status"] != "pass" for a in report["assertions"]):
            raise ValueError("exit zero with failed assertions")
    except (OSError, ValueError, TypeError, KeyError) as e:
        if record["status"] != "blocked":
            record.update(status="fail", error=str(e))
    try:
        after = snapshot(root)
        after["context_hash"] = _context(root, data)
        if after != before:
            record.update(status="fail", error="inputs changed during execution")
    except (OSError, ValueError, subprocess.SubprocessError):
        record.update(status="fail", error="inputs unavailable after execution")
    payload = previous or {"version": 1, "inputs": before, "base": base_sha, "contract": data,
                           "contract_hash": contract_hash, "runs": []}
    payload["runs"].append(record)
    _write(receipt, payload)
    code = {"pass": 0, "fail": 1, "blocked": 2}[record["status"]]
    return code, {"status": record["status"], "receipt": str(receipt), "exit_code": record["exit_code"], "error": record["error"]}


def check(receipt, *, root=None, tier=None):
    """Never executes receipt commands. Fail closed for evidence, not for the host."""
    try:
        d = _read(Path(receipt))
        if d.get("version") != 1:
            raise ValueError("unknown receipt version")
        contract = d["contract"]
        ids = _contract(contract)
        if tier not in (None, "tier1", "tier2"):
            raise ValueError("required tier must be tier1 or tier2")
        if tier and int(contract["tier"][-1]) < int(tier[-1]):
            raise ValueError("receipt tier is below required tier")
        root = Path(_git(Path(root or Path.cwd()), "rev-parse", "--show-toplevel").decode()).resolve()
        current = snapshot(root)
        current["context_hash"] = _context(root, contract)
        if current != d["inputs"]:
            raise ValueError("stale receipt inputs")
        if _digest(json.dumps(contract, sort_keys=True).encode()) != d["contract_hash"]:
            raise ValueError("changed contract")
        runs = d["runs"]
        if not runs:
            raise ValueError("no execution")
        if runs[-1].get("status") == "blocked":
            return 2, {"status": "blocked", "error": runs[-1].get("error") or "last execution blocked"}
        if any(r.get("phase") == "green" and r.get("status") != "pass" for r in runs[:-1]):
            raise ValueError("earlier failed green run: unresolved retry history")
        reports = []
        for r in runs:
            if r["phase"] in ("base", "red") and r.get("execution_head") != d["base"]:
                raise ValueError("baseline execution did not use requested base commit")
            _verify_artifact(r["stdout"]); _verify_artifact(r["stderr"])
            if "results" not in r:
                raise ValueError("missing assertion results")
            reports.append(_results(_verify_artifact(r["results"]), ids))
            if r["cwd"] != str(root) or r.get("error"):
                raise ValueError("run has wrong cwd or execution error")
        last = runs[-1]
        if last["phase"] != "green" or last["status"] != "pass" or last["exit_code"] != 0:
            raise ValueError("latest execution is not green")
        if any(a["status"] != "pass" for a in reports[-1]["assertions"]):
            raise ValueError("green assertions did not pass")
        # A failed command alone is not sensitivity: a named assertion must fail.
        red_phase = "red" if contract["mode"] == "change" else "sensitivity"
        if not any(r["phase"] == red_phase and r["status"] == "fail" and r["exit_code"] not in (None, 0)
                   and any(a["status"] == "fail" for a in report["assertions"])
                   for r, report in zip(runs[:-1], reports[:-1])):
            raise ValueError("missing behavioral failure-sensitivity proof")
        if contract["mode"] == "refactor" and not any(
                r["phase"] == "base" and r["status"] == "pass" and r["exit_code"] == 0
                and all(a["status"] == "pass" for a in report["assertions"])
                for r, report in zip(runs[:-1], reports[:-1])):
            raise ValueError("refactor needs passing baseline")
        return 0, {"status": "pass", "tier": contract["tier"], "journeys": len(contract["journeys"]), "receipt": str(Path(receipt).resolve())}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as e:
        return 1, {"status": "fail", "error": str(e)}
