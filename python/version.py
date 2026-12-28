"""What is running: "aiui v1.0.3 · 1a2b3c4". Read once, when the app starts.

The version is the file VERSION beside python/; release.sh refuses another one. The
commit is AIUI_COMMIT (cloudbuild.yaml sets it), else what git says about this
folder, else "local": the image has no git, and neither has an unpacked download.
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_COMMIT = "AIUI_COMMIT"


def read_version(root=ROOT):
    try:
        return (Path(root) / "VERSION").read_text().strip() or "unknown"
    except OSError:         # no reason to keep the app from starting
        return "unknown"


def read_commit(root=ROOT):
    given = os.environ.get(ENV_COMMIT, "").strip()
    if given:
        return given
    try:
        said = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "local"
    return (said.stdout.strip() if said.returncode == 0 else "") or "local"


VERSION = read_version()
COMMIT = read_commit()
LINE = f"aiui v{VERSION} · {COMMIT}"
