"""On-demand skills (grill-me, wayfinder): frontmatter, token budgets, plan-only invariant. Plus fetchbench classifier."""
import re
from pathlib import Path

import pytest

from wsl_t3 import fetchbench, tokens

ROOT = Path(__file__).resolve().parents[1]
LIMITS = {"grill-me": 400, "wayfinder": 800}


@pytest.mark.parametrize("name", LIMITS)
def test_skill_shape_and_budget(name):
    t = (ROOT / "skills" / name / "SKILL.md").read_text()
    fm = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", t)
    assert fm and fm.group(1) == name, "frontmatter name must equal dir"
    assert re.match(r"Use when", fm.group(2)), "description must be a trigger"
    assert tokens.count(t) <= LIMITS[name]
    assert "mattpocock/skills" in t and "MIT" in t, "attribution required"


def test_wayfinder_is_plan_only_and_grill_me_self_contained():
    w = (ROOT / "skills/wayfinder/SKILL.md").read_text().lower()
    assert "plan, don't do" in w and "never write product code" in w
    g = (ROOT / "skills/grill-me/SKILL.md").read_text()
    assert "Call the Skill tool" not in g, "must not depend on an external skill"


def test_fetchbench_classifier():
    assert fetchbench.ok("x" * 500)
    assert not fetchbench.ok("short")
    assert not fetchbench.ok("Just a moment..." + "x" * 500)
    assert not fetchbench.ok(None)
