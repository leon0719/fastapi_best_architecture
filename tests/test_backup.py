"""db_backup/backup.sh:只有備份成功才 ping heartbeat,且失敗時 log 不外洩 URL。"""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[1] / "db_backup" / "backup.sh"
URL = "https://heartbeat.test/secret-token"


def _run(tmp_path: Path, *, upload_ok: bool = True, ping_ok: bool = True) -> tuple[str, str]:
    pings = tmp_path / "pings"
    fakes = {
        "pg_dump": "exit 0",
        "aws": f"exit {0 if upload_ok else 1}",
        "wget": f'echo "$@" >> "{pings}"; echo "failed: {URL}" >&2; exit {0 if ping_ok else 1}',
        "sleep": "kill $PPID",  # 跑完第一輪就結束
    }
    for name, body in fakes.items():
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
        "PGDATABASE": "app",
        "BACKUP_S3_URI": "s3://bucket/db",
        "BACKUP_HEARTBEAT_URL": URL,
    }
    result = subprocess.run(  # noqa: S603  # 固定的腳本路徑,環境由測試控制
        ["/bin/sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=20, check=False
    )
    return result.stdout + result.stderr, pings.read_text() if pings.exists() else ""


def test_heartbeat_after_successful_upload(tmp_path):
    output, pings = _run(tmp_path)
    assert "backup uploaded" in output
    assert URL in pings


def test_no_heartbeat_when_backup_fails(tmp_path):
    output, pings = _run(tmp_path, upload_ok=False)
    assert "backup FAILED" in output
    assert pings == ""


def test_failed_ping_does_not_leak_url(tmp_path):
    output, _ = _run(tmp_path, ping_ok=False)
    assert "heartbeat ping failed" in output
    assert URL not in output
