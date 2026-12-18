#!/usr/bin/env bash
# End-to-end test on a disposable Linux CI runner with Docker and Compose.
set -euo pipefail
source_image="${1:-test-build}"
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
workdir="$(mktemp -d)"
registry="pallas-quickstart-registry-$$"
compose_env="./pallas-bot/config/compose.env"
export COMPOSE_PROJECT_NAME=pallas-quickstart-ci
phase=registry

cleanup() {
  result=$?
  if [ -f "$compose_env" ]; then
    if [ "$result" -ne 0 ]; then
      echo "Quickstart Docker smoke test failed in phase: $phase" >&2
      docker compose --env-file "$compose_env" ps --all >&2 || true
    fi
    docker compose --env-file "$compose_env" down --remove-orphans >/dev/null 2>&1 || true
  fi
  docker rm -fv "$registry" >/dev/null 2>&1 || true
  # The working directory contains the generated password and the initial console key.
  # Remove it when permissions allow; do not upload it or print the raw logs.
  cd "$repo_root"
  rm -rf -- "$workdir" 2>/dev/null || true
  exit "$result"
}
trap cleanup EXIT
cd "$workdir"

docker run -d --name "$registry" -p 127.0.0.1::5000 registry:3 >/dev/null
registry_addr="$(docker port "$registry" 5000/tcp)"
curl --noproxy '*' --fail --silent --show-error --retry 15 --retry-connrefused \
  "http://$registry_addr/v2/" >/dev/null
export PALLAS_BOT_IMAGE="$registry_addr/pallas-bot:smoke"
docker tag "$source_image" "$PALLAS_BOT_IMAGE"
docker push "$PALLAS_BOT_IMAGE" >/dev/null

phase=initial-deployment
bash "$repo_root/deploy/docker/quickstart.sh" --superusers 123456789 --port 18088 \
  >quickstart.log 2>&1
grep -q '^首次登录密钥：.' quickstart.log
curl --noproxy '*' --fail --silent --show-error http://127.0.0.1:18088/pallas/api/health >/dev/null
original_image="$(docker inspect -f '{{.Image}}' pallasbot)"
original_database="$(docker inspect -f '{{.Id}}' pallasbot_postgres)"
printf '%s\n' 'persisted' > pallas-bot/data/docker-smoke-marker

phase=host-update
docker build --network none -t pallas-bot:smoke-updated - <<EOF_IMAGE
FROM $source_image
LABEL org.opencontainers.image.revision="quickstart-ci-update"
EOF_IMAGE
updated_image="$(docker image inspect -f '{{.Id}}' pallas-bot:smoke-updated)"
test "$updated_image" != "$original_image"
docker tag pallas-bot:smoke-updated "$PALLAS_BOT_IMAGE"
docker push "$PALLAS_BOT_IMAGE" >/dev/null
# Move the local tag back so success requires update.sh to pull the new registry image.
docker tag "$source_image" "$PALLAS_BOT_IMAGE"
bash ./update.sh --once >update-smoke.log 2>&1
test "$(docker inspect -f '{{.Image}}' pallasbot)" = "$updated_image"
test "$(docker inspect -f '{{.Image}}' pallasbot_work)" = "$updated_image"
test "$(docker inspect -f '{{.Id}}' pallasbot_postgres)" = "$original_database"
docker compose --env-file "$compose_env" exec -T pallasbot grep -q '^persisted$' /app/data/docker-smoke-marker
curl --noproxy '*' --fail --silent --show-error http://127.0.0.1:18088/pallas/api/health >/dev/null
printf '%s\n' 'Compose quickstart and host update passed.'
