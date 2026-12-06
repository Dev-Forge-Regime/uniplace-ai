#!/usr/bin/env bash
# Run with the project's Python environment active and Docker Compose available.
set -euo pipefail

cd "$(dirname "$0")/.."
project="uniplace-storage-test-$(openssl rand -hex 8)"
export MINIO_ROOT_PASSWORD MILVUS_STORAGE_PASSWORD MILVUS_HOST_PORT=0
MINIO_ROOT_PASSWORD=$(openssl rand -hex 32)
MILVUS_STORAGE_PASSWORD=$(openssl rand -hex 32)

compose() {
    docker compose --env-file /dev/null -f docker-compose.yml -p "$project" "$@"
}
storage_client() {
    compose run --rm -T --no-deps "$@" --entrypoint /bin/sh minio-init -es
}
for required in MINIO_ROOT_PASSWORD MILVUS_STORAGE_PASSWORD; do
    if (unset "$required"; compose config --quiet >/dev/null 2>&1); then
        echo "Compose accepted a missing $required" >&2
        exit 1
    fi
done
trap 'compose down --volumes --remove-orphans' EXIT
compose up -d --wait --wait-timeout 180

for service in etcd minio; do
    test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$(compose ps -q "$service")")" = 0
done
test "$(docker inspect --format '{{len .HostConfig.PortBindings}}' "$(compose ps -q milvus)")" = 1
endpoint=$(compose port milvus 19530)
[[ $endpoint =~ ^127\.0\.0\.1:[0-9]+$ ]]

storage_client <<'SH'
mc alias set admin http://minio:9000 uniplace-storage-admin "$MINIO_ROOT_PASSWORD"
mc mb admin/private-fixture
printf other | mc pipe admin/private-fixture/proof
mc alias set app http://minio:9000 uniplace-milvus "$MILVUS_STORAGE_PASSWORD"
printf persisted | mc pipe app/a-bucket/proof
if mc cat app/private-fixture/proof; then exit 1; fi
if mc admin info app; then exit 1; fi
SH

compose down
export PREVIOUS_STORAGE_PASSWORD="$MILVUS_STORAGE_PASSWORD"
MINIO_ROOT_PASSWORD=$(openssl rand -hex 32)
MILVUS_STORAGE_PASSWORD=$(openssl rand -hex 32)
compose up -d --wait --wait-timeout 180
storage_client -e PREVIOUS_STORAGE_PASSWORD <<'SH'
mc alias set app http://minio:9000 uniplace-milvus "$MILVUS_STORAGE_PASSWORD"
test "$(mc cat app/a-bucket/proof)" = persisted
if mc alias set previous http://minio:9000 uniplace-milvus "$PREVIOUS_STORAGE_PASSWORD" && mc cat previous/a-bucket/proof; then
    exit 1
fi
SH

export UNIPLACE_RAG_TEST_MILVUS_URI="http://$(compose port milvus 19530)"
export no_proxy="${no_proxy:+$no_proxy,}127.0.0.1,localhost"
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost"
"${PYTHON:-python}" -m unittest discover -s tests -p 'test_rag_*.py'
