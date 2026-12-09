import subprocess
import sys

import pytest
from vaultutil import Remote, git

from knowledge_vault_mcp.config import Settings
from knowledge_vault_mcp.vault import GitError, Vault


def make_vault(tmp_path, remote_url):
    settings = Settings(_env_file=None, vault_repo_url=remote_url, vault_path=tmp_path / "clone")
    vault = Vault(settings)
    vault.open()
    return vault


def test_clone_and_sync_reports_changes(tmp_path):
    remote = Remote(tmp_path, {"a.md": "# A", "docs/b.md": "# B", ".obsidian/app.json": "{}"})
    vault = make_vault(tmp_path, remote.url)
    assert vault.files() == ["a.md", "docs/b.md"]
    head = vault.repo.head()

    remote.commit({"a.md": "# A2", "c.md": "# C", "docs/b.md": None})
    result = vault.sync()
    assert result.changed and result.old == head
    changes = {(c.status, c.path) for c in vault.changes(result.old, result.new)}
    assert changes == {("M", "a.md"), ("A", "c.md"), ("D", "docs/b.md")}
    assert vault.read_text("a.md") == "# A2"
    times = vault.repo.last_commit_times()
    assert set(times) >= {"a.md", "c.md"}


def test_clone_of_empty_remote(tmp_path):
    remote = Remote(tmp_path)
    vault = make_vault(tmp_path, remote.url)
    assert vault.repo.head() is None
    assert vault.sync().changed is False


def test_local_repository_without_remote(tmp_path):
    vault = make_vault(tmp_path, None)
    assert (tmp_path / "clone" / ".git").is_dir()
    assert vault.sync().changed is False


def test_abspath_rejects_escape(tmp_path):
    vault = make_vault(tmp_path, None)
    (tmp_path / "secret.md").write_text("x")
    (vault.root / "link.md").symlink_to(tmp_path / "secret.md")
    with pytest.raises(PermissionError):
        vault.read_text("link.md")


def test_rewritten_history_requires_full_rescan(tmp_path):
    remote = Remote(tmp_path, {"a.md": "1"})
    vault = make_vault(tmp_path, remote.url)
    assert vault.changes("0" * 40, vault.repo.head()) is None


def test_pull_conflict_raises_and_leaves_clone_clean(tmp_path):
    remote = Remote(tmp_path, {"a.md": "base"})
    vault = make_vault(tmp_path, remote.url)
    (vault.root / "a.md").write_text("local")
    vault.repo.commit(["a.md"], "local edit")
    local_head = vault.repo.head()
    remote.commit({"a.md": "remote"})
    with pytest.raises(GitError):
        vault.sync()
    assert vault.repo.head() == local_head
    assert vault.read_text("a.md") == "local"


def test_git_runs_auto_maintenance_in_foreground(tmp_path):
    vault = make_vault(tmp_path, None)
    assert vault.repo.run("config", "--get", "gc.autoDetach").strip() == "false"
    assert vault.repo.run("config", "--get", "maintenance.autoDetach").strip() == "false"


_ZOMBIE_PROBE = """
import ctypes, os, sys, time
from pathlib import Path
from knowledge_vault_mcp.config import Settings
from knowledge_vault_mcp.vault import Vault

ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER: orphans land here, like PID 1
remote_url, clone = sys.argv[1], Path(sys.argv[2])
vault = Vault(Settings(_env_file=None, vault_repo_url=remote_url, vault_path=clone))
vault.open()
for i in range(3):
    (vault.root / "b.md").write_text(str(i))
    vault.repo.commit(["b.md"], "edit")
    vault.repo.push()
    vault.sync()
time.sleep(1)
zombies = 0
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    except OSError:
        continue
    zombies += fields[0] == "Z" and int(fields[1]) == os.getpid()
print(zombies)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs prctl and /proc")
def test_git_leaves_no_orphaned_processes(tmp_path):
    """Regression: detached auto maintenance (git >= 2.47) leaked zombies under `kvault serve` as PID 1."""
    remote = Remote(tmp_path, {"a.md": "0"})  # created here: only the vault's git runs in the probe
    # A local-path push runs receive-pack (and its auto gc) here; in production that is the server's job.
    git(remote.bare, "config", "receive.autoGc", "false")
    out = subprocess.run(
        [sys.executable, "-c", _ZOMBIE_PROBE, remote.url, str(tmp_path / "clone")],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert out.stdout.strip() == "0"
