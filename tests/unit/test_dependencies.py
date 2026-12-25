"""Two installs of LakeStream give the same versions."""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).parents[2]
LINES = [Requirement(line) for line in (ROOT / "requirements.txt").read_text().splitlines()
         if re.match(r"\w", line)]


def test_every_version_is_pinned():
    assert len(LINES) > 100  # what the packages need themselves is in it too
    assert not [str(r) for r in LINES if not re.fullmatch(r"==[^*,]+", str(r.specifier))]


def test_the_list_fits_what_the_project_asks_for():
    """Whoever changes pyproject.toml has to make requirements.txt again."""
    pinned = {re.sub(r"[-_.]+", "-", r.name).lower(): str(r.specifier)[2:] for r in LINES}
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    wrong = [r for r in map(Requirement, project["dependencies"])
             if not r.specifier.contains(pinned.get(r.name.lower(), "0"))]
    assert not wrong


def test_the_images_install_nothing_else():
    for path in ROOT.glob("Dockerfile*"):
        asked = re.findall(r"pip install (.+?)(?: \\)?$", path.read_text(), re.MULTILINE)
        assert asked and all(
            re.sub(r"--no-cache-dir ?", "", a) in ("--upgrade pip", "-r requirements.txt")
            for a in asked), path.name
