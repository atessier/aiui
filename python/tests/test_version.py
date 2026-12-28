"""The version line: where its two halves come from, and who sees it where.

    .venv/bin/python -m pytest python/tests/test_version.py -q
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import version          # noqa: E402
from test_account import account, ran      # noqa: E402,F401  (fixture re-export)
from test_session_cache import fs          # noqa: E402,F401  (fixture re-export)
from test_theme import rules_at            # noqa: E402
from test_ui_mode import HUB, VISITOR, dev_env, run, signed_in_as      # noqa: E402,F401

APP = version.ROOT


def test_the_version_is_the_file_and_the_changelog_has_it():
    assert re.fullmatch(r"\d+\.\d+\.\d+\n", (APP / "VERSION").read_text())
    assert version.VERSION == (APP / "VERSION").read_text().strip()
    assert version.LINE == f"aiui v{version.VERSION} · {version.COMMIT}"
    assert f"## v{version.VERSION}" in (APP / "CHANGELOG.md").read_text()


def test_the_deployed_commit_comes_first(monkeypatch):
    monkeypatch.setenv("AIUI_COMMIT", "1a2b3c4")
    assert version.read_commit() == "1a2b3c4"


def test_without_it_git_says_the_commit_or_it_is_local(monkeypatch, tmp_path):
    monkeypatch.setenv("AIUI_COMMIT", "")           # a build without a trigger has no SHORT_SHA
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert version.read_commit(tmp_path) == "local"             # not a repository

    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@example.com",
                               *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    assert version.read_commit(tmp_path) == "local"             # no commit yet
    git("commit", "-q", "--allow-empty", "-m", "x")
    assert version.read_commit(tmp_path) == git("rev-parse", "--short", "HEAD")
    monkeypatch.setenv("PATH", "")
    assert version.read_commit(tmp_path) == "local"             # no git


def test_the_image_has_the_version(tmp_path):
    """What the Dockerfile copies, laid out as it does, without git or AIUI_COMMIT."""
    copies = re.findall(r"^COPY (\S+) \./(\S*)$", (APP / "Dockerfile").read_text(), re.M)
    assert ("VERSION", "") in copies and ("python/", "python/") in copies
    (tmp_path / "python").mkdir()
    shutil.copy(APP / "VERSION", tmp_path)
    shutil.copy(APP / "python" / "version.py", tmp_path / "python")
    said = subprocess.run([sys.executable, "-c", "import version; print(version.LINE)"], text=True,
                          cwd=tmp_path / "python", env={"PATH": "", "PYTHONUTF8": "1"},
                          capture_output=True, check=True).stdout
    assert said == f"aiui v{version.VERSION} · local\n"


def lines(block):
    return [c.value for c in block.caption].count(version.LINE)


def test_the_account_page_ends_with_it(account):       # noqa: F811
    at = account()
    assert lines(at.main) == 1
    assert list(at.main)[-1].value == version.LINE


@pytest.mark.parametrize("email, times", [(VISITOR, 0), ("boss@x.example", 1)])
def test_the_sidebar_has_it_for_owners_only(dev_env, email, times):        # noqa: F811
    dev_env.delenv("AIUI_DEV_LOCAL")
    dev_env.setenv("AIUI_OWNERS", "boss@x.example")
    signed_in_as(dev_env, email)
    at = run(HUB)
    assert lines(at.sidebar) == times
    # an owner sees both on the Account page, a visitor the page's own
    at.switch_page("account/app_account.py")
    ran(at)
    assert (lines(at.main), lines(at.sidebar)) == (1, times)


def test_it_looks_like_the_technical_lines():
    rule = rules_at(1440)['[class*="st-key-aiui_version_"] [data-testid="stCaptionContainer"] p']
    assert "JetBrains Mono" in rule["font"] and rule["color"] == "#8A94A6"
