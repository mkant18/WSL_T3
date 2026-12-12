#!/usr/bin/env python3
"""PreToolUse hook: block catastrophic shell commands (exit 2 + actionable stderr). Deterministic, 0 prompt tokens, stdlib only.
Blocks: recursive rm of /, ~, $HOME, ., .. or system dirs; force-push/delete of main|master; git reset --hard / git clean -f on a
protected branch or over uncommitted work; reading or exfiltrating .env files; chmod -R 777 /; mkfs; dd of=/dev/<disk>.
Fail-open: empty/garbage stdin, a non-shell tool, or any internal error exits 0. WSL_T3_GUARD_DISABLE=1 turns the guard off.
Extra protected branches: WSL_T3_PROTECTED_BRANCHES=develop,release. Confirm a dirty-tree reset/clean with WSL_T3_ALLOW_DESTRUCTIVE=1."""
import fnmatch
import glob
import json
import os
import re
import shlex
import subprocess
import sys

SHELL_TOOLS = {"bash", "shell", "run_shell_command", "execute_bash", "exec_command", "local_shell", "terminal"}
PUNCT = set(";&|()\n")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
WRAPPERS = {"sudo", "doas", "env", "nohup", "time", "command", "exec", "builtin", "nice", "ionice", "timeout", "setsid"}
WRAPPER_ARG_FLAGS = {"sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"}, "doas": {"-u", "-C"}, "env": {"-u", "-C", "-S"},
                     "nice": {"-n"}, "ionice": {"-c", "-n", "-p"}, "timeout": {"-s", "-k"}}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SYSTEM_DIRS = {"/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64", "/mnt", "/opt", "/proc", "/root", "/sbin",
               "/srv", "/sys", "/usr", "/var", "/Users", "/System", "/Library", ".*"}
SECRET_READERS = {"cat", "head", "tail", "less", "more", "bat", "batcat", "tac", "nl", "od", "xxd", "hexdump", "strings", "base64",
                  "grep", "egrep", "fgrep", "rg", "sed", "awk", "cut", "sort"}
PATTERN_FIRST = {"grep", "egrep", "fgrep", "rg"}  # first bare word is the search pattern, not a file, unless -e/-f given
GLOB_CHARS = re.compile(r"[*?\[]")
EXFIL = {"curl", "wget", "nc", "ncat", "scp", "rsync", "sftp", "ftp"}
SAFE_ENV_SUFFIX = {"example", "sample", "template", "tpl", "dist", "defaults"}
SAFE_DEV = {"/dev/null", "/dev/zero", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/random", "/dev/urandom"}
DISK = re.compile(r"^/dev/(?:sd|hd|vd|xvd|nvme|mmcblk|disk|rdisk)")
WORLD_WRITABLE = {"777", "0777", "a+rwx", "a=rwx", "ugo+rwx", "ugo=rwx", "+rwx"}
TRUTHY = {"1", "true", "yes", "on"}


def protected():
    extra = {b.strip() for b in os.environ.get("WSL_T3_PROTECTED_BRANCHES", "").split(",") if b.strip()}
    return {"main", "master"} | extra


def _git(cwd, *a):
    try:
        r = subprocess.run(["git", "-C", cwd or ".", *a], capture_output=True, text=True, timeout=3)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def current_branch(cwd):
    out = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    b = out.strip() if out else ""
    return b if b and b != "HEAD" else None


def bad_target(t):
    """True when an rm/chmod target is /, the home dir (~, $HOME) or one of its parents, ., .., a parent chain, or a
    top-level system dir (also with a trailing /*)."""
    s = t.strip()
    if not s:
        return False
    if s.endswith("/*"):
        s = s[:-2] or "/"
    home = os.path.normpath(os.path.expanduser("~"))
    for prefix in ("${HOME}", "$HOME", "~"):
        if s == prefix or s.startswith(prefix + "/"):
            s = home + s[len(prefix):]
            break
    if s.startswith("/"):
        s = os.path.normpath("/" + s.lstrip("/"))
    else:
        s = os.path.normpath(s)
    s = s.rstrip("/") or "/"
    if s in {".", ".."} or s in SYSTEM_DIRS:
        return True
    if s.startswith("/") and (home == s or home.startswith(s.rstrip("/") + "/")):
        return True  # the home dir itself, or any ancestor of it (/home, /)
    return s.startswith("..") and all(c == ".." for c in s.split("/"))


def _split_opts(args):
    """(flags, positionals) honouring '--'."""
    flags, pos, end = [], [], False
    for a in args:
        if end or not a.startswith("-") or a == "-":
            pos.append(a)
        elif a == "--":
            end = True
        else:
            flags.append(a)
    return flags, pos


def _short(flags):
    return "".join(f[1:] for f in flags if not f.startswith("--"))


def check_rm(args):
    flags, pos = _split_opts(args)
    if "--recursive" in flags or re.search(r"[rR]", _short(flags)):
        for t in pos:
            if bad_target(t):
                return (f"recursive rm of {t!r} would wipe the filesystem root, your home, the working directory or a system dir",
                        "Delete the specific paths you mean (e.g. rm -rf ./build), never a root/home/parent/system dir.")
    return None


def check_chmod(name, args):
    flags, pos = _split_opts(args)
    if not ("--recursive" in flags or "R" in _short(flags)) or not pos:
        return None
    mode, targets = pos[0], pos[1:]
    if name == "chmod" and mode not in WORLD_WRITABLE:
        return None
    if any(bad_target(t) for t in targets):
        return (f"recursive {name} {mode} on a root/home/system path", "Scope it to the specific project directory you mean.")
    return None


def check_dd(args):
    for a in args:
        if a.startswith("of=/dev/") and a[3:] not in SAFE_DEV and not a.startswith(("of=/dev/fd/", "of=/dev/shm/", "of=/dev/pts/")):
            return (f"dd writing to the raw device {a[3:]!r} destroys its contents", "Write to a regular file instead of a /dev/ block device.")
    return None


def _git_globals(args, cwd):
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            cwd = os.path.join(cwd or ".", args[i + 1])
            i += 2
        elif a == "-c" and i + 1 < len(args):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            break
    return args[i:], cwd


def check_push(rest, cwd):
    force = delete = mirror = False
    pos, i, end = [], 0, False
    while i < len(rest):
        a = rest[i]
        i += 1
        if end or not a.startswith("-") or a == "-":
            pos.append(a)
        elif a == "--":
            end = True
        elif a in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
            i += 1
        elif a.startswith("--"):
            force |= a == "--force" or a.startswith("--force-with-lease")
            delete |= a == "--delete"
            mirror |= a in ("--mirror", "--all")
        else:
            force |= "f" in a[1:]
            delete |= "d" in a[1:]
    refspecs = pos[1:]
    prot, dests = protected(), []
    for spec in refspecs:
        plus = spec.startswith("+")
        spec = spec.lstrip("+")
        dst = spec.split(":", 1)[1] if ":" in spec else spec
        if dst.startswith("refs/heads/"):
            dst = dst[len("refs/heads/"):]
        if dst in ("", "HEAD"):
            dst = current_branch(cwd) or ""
        dests.append((dst, plus, spec.startswith(":") or delete))
    if not refspecs and not mirror:
        cur = current_branch(cwd)
        if cur:
            dests.append((cur, False, False))
    if force and mirror:
        return ("force-pushing every branch (--all/--mirror) can overwrite main", "Push a single feature branch with --force-with-lease.")
    for dst, plus, deleting in dests:
        if dst in prot and deleting:
            return (f"deleting the protected branch {dst!r} on the remote", "Never delete main/master; ask the user to do it in the forge UI.")
        if dst in prot and (force or plus):
            return (f"force-push to protected branch {dst!r} rewrites shared history",
                    "Push your work to a feature branch (git push --force-with-lease origin <branch>) and open a PR; do not force main/master.")
    return None


def _confirmed(assigns):
    return str(assigns.get("WSL_T3_ALLOW_DESTRUCTIVE", os.environ.get("WSL_T3_ALLOW_DESTRUCTIVE", ""))).lower() in TRUTHY


def check_discard(sub, rest, assigns, cwd):
    flags, _ = _split_opts(rest)
    letters = _short(flags)
    if sub == "reset":
        if "--hard" not in rest:
            return None
        what, untracked = "git reset --hard", "no"
    else:
        if not ("--force" in flags or "f" in letters) or "--dry-run" in flags or "n" in letters:
            return None
        what, untracked = "git clean -f", "normal"
    br = current_branch(cwd)
    if br is None:
        return None
    if br in protected():
        return (f"{what} on protected branch {br!r} can destroy work irrecoverably",
                "Switch to a feature branch first, or ask the user to run it themselves.")
    if _confirmed(assigns):
        return None
    out = _git(cwd, "status", "--porcelain", f"--untracked-files={untracked}")
    lines = [l for l in (out or "").splitlines() if l and (sub == "reset" or l.startswith("??"))]
    if lines:
        return (f"{what} would discard {len(lines)} uncommitted/untracked path(s) with no confirmation",
                "Commit or `git stash -u` first. If the user confirmed the loss, re-run with WSL_T3_ALLOW_DESTRUCTIVE=1 before the command.")
    return None


def _is_env_file(tok):
    m = re.search(r"(?:^|[=@<:/])\.env((?:\.[\w-]+)*)$", tok)
    return bool(m) and m.group(1).rsplit(".", 1)[-1] not in SAFE_ENV_SUFFIX


def _glob_hits_env(tok, cwd):
    """True when a glob token (`.env*`, `conf/.env.*`) would expand to a secret .env file: either a pattern on a dotfile
    can match `.env`/`.env.local` (checked by name, so it holds even with no file on disk), or a real file in cwd matches."""
    if not GLOB_CHARS.search(tok):
        return False
    base = tok.rsplit("/", 1)[-1]
    if base.startswith("."):
        for cand in (".env", ".env.local"):
            if fnmatch.fnmatchcase(cand, base) and _is_env_file(cand):
                return True
    try:
        hits = glob.glob(os.path.join(glob.escape(cwd or "."), tok))
    except Exception:
        return False
    return any(_is_env_file(os.path.basename(h)) for h in hits)


def _explicit_pattern(args):
    return any(a in ("-e", "-f", "--regexp", "--file") or a.startswith(("--regexp=", "--file="))
               or re.fullmatch(r"-[A-Za-z]*[ef][A-Za-z]*", a) for a in args)


def check_secrets(name, args, cwd=None):
    if name not in SECRET_READERS and name not in EXFIL:
        return None
    pending_pattern = name in PATTERN_FIRST and not _explicit_pattern(args)
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if re.fullmatch(r"\d*>>?|&>>?", a):
            skip = True
            continue
        if a.startswith(">"):
            continue
        if pending_pattern and not a.startswith("-"):
            pending_pattern = False
            continue
        if _is_env_file(a) or _glob_hits_env(a, cwd):
            verb = "exfiltrating" if name in EXFIL else "reading"
            return (f"{verb} a .env secrets file ({a!r}) via {name}",
                    "Never print or send .env contents; reference variable names, or read .env.example instead.")
    return None


def _unwrap(toks):
    assigns, i = {}, 0
    while i < len(toks):
        t = toks[i]
        if t in KEYWORDS:  # `if`/`then`/`do`/`!`/`{` ... lead a command without changing what runs
            i += 1
            continue
        if ASSIGN.match(t):
            k, _, v = t.partition("=")
            assigns[k] = v
            i += 1
            continue
        base = os.path.basename(t)
        if base in WRAPPERS:
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                i += 2 if toks[i] in WRAPPER_ARG_FLAGS.get(base, ()) else 1
            if base == "timeout" and i < len(toks):
                i += 1
            continue
        break
    return toks[i:], assigns


def check_segment(seg, cwd, depth):
    toks, assigns = _unwrap(seg)
    if not toks:
        return None
    name, args = os.path.basename(toks[0]), toks[1:]
    if name in SHELLS and depth < 3:
        for j, a in enumerate(args):
            if (a == "-c" or (re.fullmatch(r"-[A-Za-z]*c", a))) and j + 1 < len(args):
                return check_command(args[j + 1], cwd, depth + 1)
    if name == "eval" and depth < 3:
        return check_command(" ".join(args), cwd, depth + 1)
    if name == "rm":
        return check_rm(args)
    if name in ("chmod", "chown", "chgrp"):
        return check_chmod(name, args)
    if name.startswith("mkfs"):
        return (f"{name} formats a filesystem and destroys the device's data", "Never run mkfs from an agent; ask the user.")
    if name == "dd":
        return check_dd(args)
    if name == "git":
        rest, gcwd = _git_globals(args, cwd)
        if not rest:
            return None
        if rest[0] == "push":
            return check_push(rest[1:], gcwd)
        if rest[0] in ("reset", "clean"):
            return check_discard(rest[0], rest[1:], assigns, gcwd)
        return None
    for prev, a in zip([""] + args, args):  # redirect straight onto a raw disk (`> /dev/sda` or `>/dev/sda`)
        tgt = a if re.fullmatch(r"\d*>>?|&>>?", prev) else re.sub(r"^(?:\d*>>?|&>>?)", "", a) if re.match(r"^(?:\d*|&)>", a) else ""
        if tgt and DISK.match(tgt):
            return ("redirecting output onto a raw disk device", "Write to a regular file instead.")
    return check_secrets(name, args, cwd)


def _tokens(cmd):
    cmd = cmd.replace("`", ";")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n")
        lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
        return list(lex)
    except ValueError:  # unbalanced quotes: crude split, still catches the obvious
        return [t for part in re.split(r"([;&|()\n]+)", cmd) for t in (part.split() if not set(part) <= PUNCT else [part])]


def _cd_target(seg, cwd):
    """New cwd when a segment is `cd <dir>` (best effort: later segments are checked from there), else None."""
    toks, _ = _unwrap(seg)
    if not toks or toks[0] != "cd":
        return None
    dirs = [a for a in toks[1:] if not a.startswith("-")]
    target = os.path.expanduser(dirs[0] if dirs else "~")
    return os.path.normpath(os.path.join(cwd or ".", target))


def check_command(cmd, cwd, depth=0):
    seg = []
    for t in _tokens(cmd) + [";"]:
        if t and set(t) <= PUNCT:
            if seg:
                r = check_segment(seg, cwd, depth)
                if r:
                    return r
                cwd = _cd_target(seg, cwd) or cwd
            seg = []
        else:
            seg.append(t)
    return None


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else None
    except Exception:
        return 0
    if not isinstance(data, dict) or os.environ.get("WSL_T3_GUARD_DISABLE", "").lower() in TRUTHY:
        return 0
    if str(data.get("tool_name") or data.get("toolName") or "").lower() not in SHELL_TOOLS:
        return 0
    ti = data.get("tool_input") or data.get("toolInput")
    cmd = ti.get("command", ti.get("cmd")) if isinstance(ti, dict) else None
    if isinstance(cmd, list) and all(isinstance(c, str) for c in cmd):
        cmd = shlex.join(cmd)
    if not isinstance(cmd, str) or not cmd.strip():
        return 0
    hit = check_command(cmd, data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd())
    if hit:
        print(f"wsl-t3 guard BLOCKED: {hit[0]}.\n{hit[1]}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # fail-open: a guard bug must never wedge the agent
        rc = 0
    sys.exit(rc)
