import subprocess

import pytest


@pytest.fixture
def engine_db(tmp_path, monkeypatch):
    """A throwaway engine database (never the real data/osc.db)."""
    from osc import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "osc.db")
    db.init()
    return db


@pytest.fixture
def git_repo(tmp_path):
    d = tmp_path / "clone"
    d.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=d, check=True, capture_output=True, text=True).stdout  # noqa: E731
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (d / "README.md").write_text("fake lib\n")
    run("add", "-A")
    run("commit", "-qm", "base")
    return d, run
