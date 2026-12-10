"""Instagram login for WSL: a dedicated Windows Chrome profile (logged in once) -> Netscape cookies.txt.
Windows Chrome's own cookie DB is locked and app-bound encrypted, so we never read it; instead we drive a
separate Chrome profile through its DevTools port (Windows loopback, reached via powershell.exe)."""
import json
import subprocess
import time
from pathlib import Path

from .config import ROOT

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PORT = 9333


def _ps(cmd, timeout=60):
    return subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=timeout)


def profile_dir(cfg):
    r = _ps("Write-Output $env:LOCALAPPDATA")
    return r.stdout.strip() + r"\wsl_t3\chrome-profile"


def _launch(cfg, headless):
    args = [f"'--remote-debugging-port={PORT}'", f"'--user-data-dir={profile_dir(cfg)}'", "'--no-first-run'"]
    args += ["'--headless=new'", "'about:blank'"] if headless else ["'https://www.instagram.com/accounts/login/'"]
    _ps(f"Start-Process '{CHROME}' -ArgumentList {','.join(args)}")


def _stop():
    _ps("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | Where-Object { $_.CommandLine -like '*wsl_t3*chrome-profile*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")


def login(cfg):
    """Open a visible Chrome on the dedicated profile; user logs in to Instagram once, then closes it."""
    _stop()
    script = subprocess.run(["wslpath", "-w", str(ROOT / "scripts" / "login_chrome.ps1")], capture_output=True, text=True).stdout.strip()
    subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script], capture_output=True, text=True, timeout=60)
    return "Chrome window opened (dedicated wsl_t3 profile). Log in to Instagram, then run: wsl-t3 cookies"


def export(cfg, out=None):
    out = Path(out or cfg["acquire"]["cookies_file"]).expanduser()
    _stop()
    _launch(cfg, headless=True)
    script = subprocess.run(["wslpath", "-w", str(ROOT / "scripts" / "cdp_cookies.ps1")], capture_output=True, text=True).stdout.strip()
    raw = None
    for _ in range(10):
        time.sleep(1.5)
        r = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, "-Port", str(PORT)], capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and r.stdout.strip().startswith("{"):
            raw = r.stdout
            break
    _stop()
    if not raw:
        raise RuntimeError("could not read cookies from the dedicated Chrome profile")
    ck = json.loads(raw)["result"]["cookies"]
    ig = [c for c in ck if "instagram.com" in c["domain"]]
    names = {c["name"] for c in ig}
    if "sessionid" not in names:
        raise RuntimeError("no Instagram sessionid in the dedicated profile; run: wsl-t3 cookies --login")
    lines = ["# Netscape HTTP Cookie File"]
    for c in ig:
        d = c["domain"]
        exp = int(c["expires"]) if c.get("expires", -1) > 0 else 0
        lines.append("\t".join([d, "TRUE" if d.startswith(".") else "FALSE", c.get("path", "/"),
                               "TRUE" if c.get("secure") else "FALSE", str(exp), c["name"], c["value"]]))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    out.chmod(0o600)
    return {"file": str(out), "cookies": len(ig)}
