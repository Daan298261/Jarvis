"""Optional synthetic Antigravity smoke through ANZU's real authenticated API."""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Send two short synthetic requests to Google.")
    if not parser.parse_args().live:
        parser.error("--live is required; this smoke uses the existing Antigravity account")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    with tempfile.TemporaryDirectory(prefix="anzu-neon-api-") as directory:
        scratch = Path(directory)
        source = scratch / "synthetic-project"
        source.mkdir()
        os.environ["JARVIS_ROOT"] = str(scratch / "instance")
        os.environ["JARVIS_PRIVATE_KEY"] = "synthetic-antigravity-smoke-owner"

        from fastapi.testclient import TestClient
        from app.main import app

        try:
            def git(*args: str) -> subprocess.CompletedProcess[bytes]:
                return subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)

            git("init", "-q")
            (source / "simple.py").write_bytes(b"def add(a, b):\n    return a - b\n")
            git("add", "simple.py")
            git("-c", "user.name=Smoke Test", "-c", "user.email=smoke@example.invalid", "commit", "-qm", "synthetic fixture")
            client = TestClient(app, headers={"X-Jarvis-Key": os.environ["JARVIS_PRIVATE_KEY"]})
            status = client.get("/api/coding/antigravity")
            assert status.json()["available"], status.json()
            text = client.post("/api/coding/antigravity/generate", json={
                "prompt": "Reply exactly ANZU_NEON_OK.", "consent_send_to_google": True,
            })
            assert text.status_code == 200 and "ANZU_NEON_OK" in text.json()["response"], text.text
            print("LIVE ANZU /generate: ANZU_NEON_OK", flush=True)
            created = client.post("/api/coding/tasks", json={"task_id": "neon-synthetic", "repo": str(source)})
            assert created.status_code == 200, created.text
            proposal = client.post("/api/coding/antigravity/propose", json={
                "task_id": "neon-synthetic", "files": ["simple.py"],
                "prompt": "Fix add(a,b) so it adds a and b. Make no other changes.",
                "consent_send_to_google": True,
            })
            assert proposal.status_code == 200, proposal.text
            response = proposal.json()
            assert not response["applied"] and len(response["edits"]) == 1, response
            edit = response["edits"][0]
            assert edit["path"] == "simple.py" and "a + b" in edit["content"], response
            assert b"a - b" in (Path(created.json()["worktree_path"]) / "simple.py").read_bytes()
            applied = client.post("/api/coding/antigravity/apply", json={
                "task_id": "neon-synthetic", "path": edit["path"], "before_sha256": edit["beforeSha256"],
                "content": edit["content"], "confirmed": True,
            })
            assert applied.status_code == 200 and applied.json()["applied"] and not applied.json()["committed"], applied.text
            assert b"a + b" in (Path(created.json()["worktree_path"]) / "simple.py").read_bytes()
            assert b"a - b" in (source / "simple.py").read_bytes()
            print("LIVE ANZU /propose + /apply: candidate changed; source unchanged; no commit", flush=True)
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()