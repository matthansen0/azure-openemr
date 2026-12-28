#!/usr/bin/env bash
set -euo pipefail
cd /opt/azure-openemr
hostname=$1
fhir_url=$2
if ! command -v docker >/dev/null; then
    apt-get update -q
    apt-get install -y ca-certificates curl
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" > /etc/apt/sources.list.d/docker.list
    apt-get update -q
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    systemctl enable --now docker
fi
mkdir -p runtime/state
chmod 700 runtime
chown 1000:1000 runtime/state
chmod 700 runtime/state
docker build -t azure-openemr-connector:local connector
docker run --rm --user 0:0 -v "$PWD/runtime:/config" azure-openemr-connector:local init --hostname "$hostname" --fhir-url "$fhir_url"
export HTTPS_BIND=0.0.0.0
compose=(docker compose --env-file runtime/.env)
"${compose[@]}" up -d --wait --wait-timeout 1200 mysql
# Rebind files replaced by the deployment archive before running the PHP helper.
"${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 1200 openemr
"${compose[@]}" exec -T --user apache openemr php /integration/openemr.php configure "https://$hostname" > runtime/client.json.tmp
mv runtime/client.json.tmp runtime/client.json
chmod 644 runtime/client.json
if ! "${compose[@]}" run --rm --no-deps connector source-check; then
    "${compose[@]}" exec -T --user apache openemr php /integration/openemr.php disable-client "https://$hostname" >/dev/null
    echo 'Authenticated source check failed; the connector OAuth client was disabled.' >&2
    exit 1
fi
"${compose[@]}" up -d --no-deps --force-recreate connector
echo "Bootstrap complete; end-to-end verification is still required."
