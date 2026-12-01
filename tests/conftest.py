import json
import subprocess

import pytest


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(name="git")
def git_fixture():
    """``git(*args, cwd=...)`` for a test."""
    return git


@pytest.fixture
def repo(tmp_path):
    """A main checkout with one committed task, and a worktree of it under .claude/worktrees/."""
    return make_repo(tmp_path / "myproject")


@pytest.fixture
def repo_under_analysis(tmp_path):
    """As ``repo``, but inside an unrelated directory that is also named ``analysis``."""
    return make_repo(tmp_path / "analysis" / "myproject")


@pytest.fixture
def repo_under_glob_characters(tmp_path):
    """As ``repo``, but inside a directory whose name reads as a glob."""
    return make_repo(tmp_path / "p[1]" / "myproject")


@pytest.fixture
def unadopted_repo(tmp_path):
    """As ``repo``, but its settings do not enable the plugin."""
    return make_repo(tmp_path / "other", adopted=False)


def make_repo(main, adopted=True):
    task = main / "analysis" / "topic" / "demo_v1"
    task.mkdir(parents=True)
    (task / "README.md").write_text("# demo_v1\n\n**Id:** 0a1b2c3d\n")
    settings = {"enabledPlugins": {"analysis-workflow@quadbio": adopted}}
    (main / ".claude").mkdir()
    (main / ".claude" / "settings.json").write_text(json.dumps(settings))
    git("init", "-b", "main", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", ".", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init", cwd=main)
    worktree = main / ".claude" / "worktrees" / "wt"
    git("worktree", "add", "-b", "wt", str(worktree), cwd=main)
    return main, worktree
