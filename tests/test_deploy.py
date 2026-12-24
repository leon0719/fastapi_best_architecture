"""scripts/deploy.sh:用假的 docker / make / curl 跑真的腳本,不碰 Docker。"""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"

FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$LOG"
case "$*" in
  "compose ps -aq "*) [ -z "$FIRST_DEPLOY" ] && echo container || true ;;
  "inspect -f {{.Config.Image}} "*) echo proj-app ;;
  "inspect -f {{.Image}} "*) echo sha256:old ;;
  "compose port "*) echo 127.0.0.1:8000 ;;
  "compose build") exit ${BUILD_EXIT:-0} ;;
  "compose run "*) exit ${MIGRATE_EXIT:-0} ;;
esac
"""
# 前 BAD_UPS 次 `compose up` 起來的版本不健康
FAKE_CURL = """#!/bin/sh
[ "$(grep -c '^compose up' "$LOG")" -gt "${BAD_UPS:-0}" ]
"""

SAVE = "tag sha256:old proj-app:previous"
RESTORE = "tag proj-app:previous proj-app:latest"
ROLLBACK_UP = "compose up -d --no-build"


def _deploy(tmp_path: Path, **env: str) -> tuple[int, str, list[str]]:
    log = tmp_path / "log"
    log.touch()
    fakes = {
        "docker": FAKE_DOCKER,
        "curl": FAKE_CURL,
        "make": "#!/bin/sh\nexit ${BACKUP_EXIT:-0}\n",
        "sleep": "#!/bin/sh\n",
        "flock": "#!/bin/sh\nexit ${LOCK_EXIT:-0}\n",
    }
    for name, body in fakes.items():
        path = tmp_path / name
        path.write_text(body)
        path.chmod(0o755)
    result = subprocess.run(  # noqa: S603  # 固定的腳本路徑,環境由測試控制
        ["/bin/bash", str(SCRIPT)],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "LOG": str(log),
            "COMPOSE": "docker compose",
            "HEALTH_RETRIES": "2",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr, log.read_text().splitlines()


def test_healthy_release_is_kept(tmp_path):
    code, output, calls = _deploy(tmp_path)

    assert code == 0, output
    assert calls.index(SAVE) < calls.index("compose build")  # build 會覆蓋 :latest,要先留住舊版
    assert RESTORE not in calls
    assert ROLLBACK_UP not in calls


def test_unhealthy_release_rolls_back_and_still_fails(tmp_path):
    code, output, calls = _deploy(tmp_path, BAD_UPS="1")

    assert code == 1
    assert "已回退到上一版" in output
    assert calls.index("compose up -d") < calls.index(RESTORE) < calls.index(ROLLBACK_UP)


def test_failed_rollback_asks_for_a_human(tmp_path):
    code, output, _ = _deploy(tmp_path, BAD_UPS="2")

    assert code == 1
    assert "需要人工處理" in output


def test_first_deploy_has_nothing_to_roll_back_to(tmp_path):
    code, output, calls = _deploy(tmp_path, FIRST_DEPLOY="1", BAD_UPS="1")

    assert code == 1
    assert "首次部署" in output
    assert ROLLBACK_UP not in calls


@pytest.mark.parametrize("failure", ["BUILD_EXIT", "MIGRATE_EXIT"])
def test_failure_before_up_leaves_running_containers_alone(tmp_path, failure):
    code, _, calls = _deploy(tmp_path, **{failure: "1"})

    assert code == 1
    assert RESTORE in calls  # :latest 指回執行中的版本
    assert not [call for call in calls if call.startswith("compose up")]


def test_failed_backup_or_running_deploy_stops_before_any_change(tmp_path):
    assert _deploy(tmp_path, BACKUP_EXIT="1")[::2] == (1, [])
    assert _deploy(tmp_path, LOCK_EXIT="1")[::2] == (1, [])
