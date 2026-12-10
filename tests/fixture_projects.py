"""Hermetic fixture repos (real git repos, recent commits): python tests/fixture_projects.py DIR. Used by pytest and scripts/verify.sh."""
import os
import subprocess
import sys
from pathlib import Path

REPOS = {
    "contract-redliner": ("py", "# contract-redliner\n\nCompares contract drafts and flags changed clauses for attorney review. Legal contract redline tool for counsel."),
    "brief-assistant": ("py", "# brief-assistant\n\nDrafts litigation briefs from court filings and statute citations. Helps a lawyer with case law research."),
    "nda-triage": ("node", "# nda-triage\n\nTriage incoming NDA documents against compliance rules; legal clause checklist for counsel."),
    "storefront": ("node", "# storefront\n\nReact frontend for an online shop with Tailwind components and a checkout page."),
    "infra-kit": ("py", "# infra-kit\n\nTerraform and Docker deploy pipeline helpers for cloud servers."),
}
MARK = {"py": ("pyproject.toml", '[project]\nname = "x"\n'), "node": ("package.json", "{}\n")}


def build(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for name, (stack, readme) in REPOS.items():
        d = root / name
        d.mkdir(exist_ok=True)
        (d / "README.md").write_text(readme + "\n")
        f, body = MARK[stack]
        (d / f).write_text(body)
        for c in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
            subprocess.run(c, cwd=d, env=env, check=True, capture_output=True)
    return root


if __name__ == "__main__":
    build(Path(sys.argv[1]))
