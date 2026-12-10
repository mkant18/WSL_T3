"""Config: config.yaml + optional .env. State/staged dirs overridable via env for tests."""
import os
from pathlib import Path

ROOT = Path(os.environ.get("WSL_T3_HOME") or Path(__file__).resolve().parents[2])


def _load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def load():
    import yaml
    _load_env()
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    p = cfg["paths"]
    for k, v in list(p.items()):
        if k == "skill_hosts" or isinstance(v, list):
            p[k] = [Path(x).expanduser() for x in v]
        else:
            q = Path(v).expanduser()
            p[k] = q if q.is_absolute() else ROOT / q
    if os.environ.get("WSL_T3_PROJECTS_ROOT"):
        p["projects_root"] = Path(os.environ["WSL_T3_PROJECTS_ROOT"])
    if os.environ.get("WSL_T3_STATE_DIR"):
        p["state_dir"] = Path(os.environ["WSL_T3_STATE_DIR"])
    if os.environ.get("WSL_T3_STAGED_DIR"):
        p["staged_dir"] = Path(os.environ["WSL_T3_STAGED_DIR"])
    if os.environ.get("WSL_T3_COOKIES_BROWSER") is not None:
        cfg["acquire"]["cookies_browser"] = os.environ["WSL_T3_COOKIES_BROWSER"]
    p["state_dir"].mkdir(parents=True, exist_ok=True)
    cfg["root"] = ROOT
    return cfg
