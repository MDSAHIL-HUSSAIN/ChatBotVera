"""Identify deployed application bytes independently of the release label."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def build_info() -> dict:
    digest = hashlib.sha256()
    files = [*(ROOT / "app").glob("*.py"), ROOT / "requirements.txt"]
    for path in sorted(files):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        digest.update(b"\0")
    source = digest.hexdigest()
    manifest = ROOT / ".vera-build.json"
    data = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    verified = data.get("source_sha256") == source
    commit = (data.get("git_commit") if verified else "") or os.getenv("RENDER_GIT_COMMIT", "")
    return {"git_commit": commit.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", commit or "") else None,
            "source_sha256": source, "built_at": data.get("built_at") if verified else None}


if __name__ == "__main__":
    record = build_info()
    commit = os.getenv("VERA_BUILD_GIT_SHA") or os.getenv("RENDER_GIT_COMMIT", "")
    record["git_commit"] = commit if re.fullmatch(r"[0-9a-fA-F]{40}", commit) else None
    record["built_at"] = datetime.now(timezone.utc).isoformat()
    (ROOT / ".vera-build.json").write_text(json.dumps(record), encoding="utf-8")
