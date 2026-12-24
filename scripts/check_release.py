"""Inspect the Git index before sharing. Never print credential values or file contents."""

import re
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {".venv", "venv", ".cache", "__pycache__", ".pytest_cache", "output", "tmp",
            "artifacts", "data", ".idea", ".vscode"}
PRIVATE_FILE = re.compile(
    r"\.(?:db|sqlite3?)(?:-.*)?$|\.(?:env|key|pem|pfx|p12|log|wav|pcm|raw|opus|flac|mp3|m4a|"
    r"ogg|webm|pyc|pdf|tex|zip|bundle|bak)$", re.I
)
SECRET = re.compile(
    r"(?<!\w)(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{25,}|github_pat_[\w]{25,}"
    r"|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----)"
)
TEMPLATE_BLANK = {"DASHSCOPE_API_KEY", "DASHSCOPE_API_HOST", "REALTIME_API_KEY", "MEMORY_LLM_API_KEY",
                  "WEBHOOK_SECRET", "TOY_ADMIN_PASSWORD", "PUBLIC_BASE_URL", "WEBHOOK_URL"}


def inspect_file(name: str, data: bytes) -> list[str]:
    path = PurePosixPath(name.lower())
    if (EXCLUDED.intersection(path.parts) or PRIVATE_FILE.search(name) or
            (path.name.startswith(".env") and name != ".env.example")):
        return ["private or generated file"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["binary file: review before sharing"]
    problems = []
    if b"\x00" in data:
        problems.append("binary file")
    if SECRET.search(text):
        problems.append("credential-like value")
    if name == ".env.example":
        for line in text.splitlines():
            key, _, value = line.partition("=")
            key = key.strip().upper()
            if ((key in TEMPLATE_BLANK and value.strip())
                    or (key == "TOY_DEVICE_TOKENS" and value.strip() != "{}")
                    or (key == "MOCK_MODE" and value.strip().lower() != "true")):
                problems.append(f"unsafe template entry: {key}")
    return problems


def index_files():
    """Read staged bytes, so an unstaged replacement cannot hide a staged secret."""
    listing = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    entries = []
    for row in listing.split(b"\0"):
        if row:
            meta, filename = row.split(b"\t", 1)
            mode, oid, stage = meta.split()
            if mode not in {b"100644", b"100755"} or stage != b"0":
                raise RuntimeError("Only regular files and a conflict-free index are supported")
            entries.append((filename.decode("utf-8"), oid))
    if not entries:
        raise RuntimeError("No tracked files to inspect")
    result = subprocess.check_output(["git", "cat-file", "--batch"], cwd=ROOT,
                                     input=b"".join(oid + b"\n" for _, oid in entries))
    pos = 0
    for name, oid in entries:
        end = result.index(b"\n", pos)
        found, kind, size = result[pos:end].split()
        if kind != b"blob" or found != oid:
            raise RuntimeError("Unexpected Git object")
        pos = end + 1
        yield name, result[pos:pos + int(size)]
        pos += int(size) + 1


def main():
    files = dict(index_files())
    problems = [(name, msg) for name, data in files.items() for msg in inspect_file(name, data)]
    for name in ("README.md", "requirements.txt", ".gitignore", ".env.example", "docs/PROJECT.md",
                 "docs/OPERATIONS.md", "docs/PRD.md", "app/main.py", "scripts/demo.py"):
        if name not in files:
            problems.append((name, "missing required file"))
    if problems:
        for name, msg in problems:
            print(f"{name}: {msg}")
        raise SystemExit(1)
    print(f"Checked {len(files)} indexed files. No blocked paths or known credential patterns.")


if __name__ == "__main__":
    main()
