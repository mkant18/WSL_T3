"""plugins.yaml -> native host plugin managers. Hermetic: a recording runner stands in for git/codex/agy."""
import json
import subprocess

import pytest
import yaml

from wsl_t3 import plugins

SHA = "a" * 40


def _cfg(tmp_path, spec=None, codex_toml=""):
    root = tmp_path / "root"
    (root / "harness").mkdir(parents=True)
    spec = spec or {"p": {"repo": "o/r", "ref": SHA, "claude": "p@m", "codex": "p@m", "antigravity": "p"}}
    (root / "harness/plugins.yaml").write_text(yaml.safe_dump({"plugins": spec}))
    (tmp_path / "config.toml").write_text(codex_toml)
    return {"root": root, "paths": {"codex_config": tmp_path / "config.toml"}}


class Runner:
    def __init__(self, agy_plugins=(), fail=None):
        self.calls, self.agy_plugins, self.fail = [], list(agy_plugins), fail

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if argv[:3] == ["agy", "plugin", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"name": n} for n in self.agy_plugins]), "")
        if self.fail and argv[0] == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "boom\nlast line")
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_real_manifest_is_valid_and_pinned():
    from pathlib import Path
    got = plugins.load({"root": Path(__file__).resolve().parents[1]})
    assert set(got) == {"egm", "agent-skills", "chrome-devtools-mcp"}
    assert all(len(v["ref"]) == 40 and set(v["hosts"]) == {"claude", "codex", "antigravity"} for v in got.values())


@pytest.mark.parametrize("bad", [{"repo": "o/r"}, {"repo": "o/r", "ref": "main"}, {"repo": "not a repo", "ref": SHA}])
def test_load_rejects_unpinned_or_malformed(tmp_path, bad):
    with pytest.raises(ValueError):
        plugins.load(_cfg(tmp_path, {"p": bad}))


def test_status_and_dry_run_change_nothing(tmp_path):
    r = Runner()
    out = plugins.run_plugins(_cfg(tmp_path), run=r, which=lambda b: "/bin/" + b)
    assert r.calls == [["agy", "plugin", "list", "--json"]]
    assert any("manual: claude plugin marketplace add o/r && claude plugin install p@m" in x for x in out)
    assert any("codex" in x and "missing: codex plugin marketplace add o/r --ref " + SHA in x for x in out)


def test_install_codex_pins_ref_and_antigravity_installs_pinned_checkout(tmp_path):
    r = Runner()
    out = plugins.run_plugins(_cfg(tmp_path), apply=True, run=r, which=lambda b: "/bin/" + b)
    assert ["codex", "plugin", "marketplace", "add", "o/r", "--ref", SHA] in r.calls and ["codex", "plugin", "add", "p@m"] in r.calls
    fetch = next(c for c in r.calls if c[:2] == ["git", "-C"] and "fetch" in c)
    assert fetch[-2:] == ["https://github.com/o/r.git", SHA]
    agy = next(c for c in r.calls if c[:3] == ["agy", "plugin", "install"])
    assert agy[3].endswith("/p") and not agy[3].startswith("<")
    assert not any(c[0] == "claude" for c in r.calls), "claude must stay print-only"
    assert sum("installed now" in x for x in out) == 2


def test_already_installed_is_skipped_and_idempotent(tmp_path):
    r = Runner(agy_plugins=["p"])
    out = plugins.run_plugins(_cfg(tmp_path, codex_toml='[plugins."p@m"]\nenabled = true\n'), apply=True, run=r, which=lambda b: "/bin/" + b)
    assert r.calls == [["agy", "plugin", "list", "--json"]]
    assert sum(x.endswith("installed") for x in out) == 2


def test_missing_host_binary_is_skipped_not_failed(tmp_path):
    out = plugins.run_plugins(_cfg(tmp_path), apply=True, run=Runner(), which=lambda b: None if b == "codex" else "/bin/" + b)
    assert any("codex" in x and "skipped (codex not installed)" in x for x in out)


def test_failed_install_reports_last_line_and_continues(tmp_path):
    out = plugins.run_plugins(_cfg(tmp_path), apply=True, run=Runner(fail="codex"), which=lambda b: "/bin/" + b)
    assert any("codex" in x and "FAILED: last line" in x for x in out)
    assert any("antigravity" in x and "installed now" in x for x in out)


def test_only_filter_and_unknown_name(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(ValueError):
        plugins.run_plugins(cfg, only="nope")
    assert plugins.run_plugins(cfg, only="p", host="claude")[0].count("manual") == 1
