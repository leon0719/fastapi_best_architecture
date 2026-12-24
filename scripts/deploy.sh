#!/usr/bin/env bash
# 正式部署:備份 → build → migrate → up → 等 /health/ready;沒過就換回上一版 image。
# 由 `make prod-deploy` 呼叫(CD 也走這裡)。任何失敗都以非 0 結束,包含「已成功回退」。
#
# 可以直接換回舊 image,是因為 migration 規定 expand/contract:舊程式碼本來就能跑在新 schema 上
# (migrate 完、換容器之前就是這個狀態)。所以只換 image,不倒退 migration。
set -euo pipefail
cd "$(dirname "$0")/.."

: "${COMPOSE:?請用 make prod-deploy 執行}"
HEALTH_RETRIES="${HEALTH_RETRIES:-30}" # 每次間隔 5 秒
WEB=app
SERVICES="app" # 用應用程式 image 的服務

# 同一台主機一次只跑一個部署(CD 與人手動可能撞在一起)。macOS 沒有 flock,略過。
if command -v flock > /dev/null; then
  exec 9< .
  flock -n 9 || { echo "另一個部署正在進行,中止"; exit 1; }
fi

wait_ready() {
  local i addr
  for ((i = 1; i <= HEALTH_RETRIES; i++)); do
    if addr=$($COMPOSE port "$WEB" 8000 2> /dev/null) \
      && curl -fs -o /dev/null --max-time 5 "http://$addr/health/ready"; then
      return 0
    fi
    sleep 5
  done
  return 1
}

# 把 :latest 指回上一版,之後有人跑 make prod-up 才不會啟動失敗的那一版
restore_images() {
  local name
  for name in $previous; do docker tag "$name:previous" "$name:latest"; done
}

echo "==> 備份"
make prod-backup

# build 會覆蓋 :latest,先把執行中的 image 標成 :previous。以容器實際使用的 image 為準,不是 tag。
previous=""
for service in $SERVICES; do
  container=$($COMPOSE ps -aq "$service" | head -n 1)
  [ -n "$container" ] || continue
  name=$(docker inspect -f '{{.Config.Image}}' "$container")
  docker tag "$(docker inspect -f '{{.Image}}' "$container")" "$name:previous"
  previous="$previous $name"
done

echo "==> build"
$COMPOSE build || { restore_images; echo "build 失敗,執行中的服務沒有變動"; exit 1; }

echo "==> migrate(舊容器照常服務)"
$COMPOSE run --rm -T app alembic upgrade head \
  || { restore_images; echo "migration 失敗,執行中的容器沒有換掉;請檢查 DB 停在哪個 migration"; exit 1; }

echo "==> up"
if $COMPOSE up -d && wait_ready; then
  echo "部署成功"
  exit 0
fi

echo "==> 新版沒有通過 /health/ready"
$COMPOSE ps -a || true
$COMPOSE logs --no-color --tail 100 $SERVICES || true

if [ -z "$previous" ]; then
  echo "沒有上一版可以回退(首次部署),服務目前不可用"
  exit 1
fi

echo "==> 換回上一版 image"
restore_images
if $COMPOSE up -d --no-build && wait_ready; then
  echo "部署失敗,已回退到上一版(migration 沒有倒退)"
else
  echo "部署失敗,回退後仍未通過 /health/ready,需要人工處理"
fi
exit 1
