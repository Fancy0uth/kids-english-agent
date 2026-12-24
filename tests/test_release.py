"""The release guard must check staged data without exposing the suspected value."""

import os
import subprocess

import pytest

from scripts import check_release


@pytest.mark.parametrize("path", [
    ".env", ".env.local", "safe/.env.example", "state.db-wal", "backup.sqlite3-shm",
    "sample.WAV", "recordings/speech.PCM", ".cache/sessions/a.txt", "output/report.pdf",
    "credentials.key", "old.bundle",
])
def test_private_files_stay_out_of_snapshots(path):
    assert check_release.inspect_file(path, b"")


def test_clean_example_and_fake_credentials():
    template = (check_release.ROOT / ".env.example").read_bytes()
    assert not check_release.inspect_file(".env.example", template)
    for suffix in (b"\nMOCK_MODE=false", b"\nDASHSCOPE_API_KEY=not-a-key",
                   b"\nTOY_DEVICE_TOKENS={nonempty}"):
        assert check_release.inspect_file(".env.example", template + suffix)
    assert check_release.inspect_file("example.md", b"sk-" + b"x" * 30)
    assert check_release.inspect_file("example.md", b"\xff")
    assert not check_release.inspect_file("docs/intro.md", "中文项目说明".encode())


def test_scan_reads_index_not_worktree(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_release, "ROOT", tmp_path)
    # Some CI jobs export Git metadata, which must not redirect this temporary repo.
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    staged = "sk-" + os.urandom(18).hex()
    sample = tmp_path / "说明.md"
    sample.write_text(staged, encoding="utf-8")
    subprocess.run([*git, "add", "--", sample.name], check=True)
    sample.write_text("clean working copy", encoding="utf-8")
    assert dict(check_release.index_files())[sample.name] == staged.encode()
    with pytest.raises(SystemExit) as failed:
        check_release.main()
    assert failed.value.code == 1
    logs = capsys.readouterr().out
    assert "credential-like" in logs and staged not in logs
