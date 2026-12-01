#!/usr/bin/env bash
# End-to-end check that the default server answers ACME HTTP-01 challenges for
# hosts MegooPM does not know, in every default-site mode: the real default-site
# template rendered by the backend, run by the nginx image, probed with curl on
# an internal network. Offline, no CrowdSec (AppSec off, no LAPI).
#
# The working tree's backend code, nginx.conf and Lua are mounted over the
# images' copies, and both images are rebuilt first, so a run always tests what
# is on disk. Exit status is the verdict.
#
#   MSYS_NO_PATHCONV=1 bash infra/nginx/tests/acme-challenge.sh
set -euo pipefail

# `pwd -W` gives Docker Desktop a Windows path under Git Bash; plain pwd elsewhere.
REPO="$(cd "$(dirname "$0")/../../.." && { pwd -W 2>/dev/null || pwd; })"
NET=megoopm-acme-probe
NGINX_IMAGE=megoopm-nginx-probe
BACKEND_IMAGE=megoopm-backend-probe
WORK="$(mktemp -d)"
# Docker Desktop cannot mount a Git Bash /tmp path; cygpath gives it the Windows one.
WORK_MOUNT="$(cygpath -m "$WORK" 2>/dev/null || echo "$WORK")"
CONTAINERS="ac-nginx ac-client"
TOKEN=probe-token-0123456789

cleanup() {
  # shellcheck disable=SC2086
  docker rm -f -v $CONTAINERS >/dev/null 2>&1 || true
  # The renderer writes as root; remove its files from a container.
  docker run --rm --entrypoint sh -v "$WORK_MOUNT:/w" "$NGINX_IMAGE" -c 'rm -rf /w/data' \
    >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
cleanup
mkdir -p "$WORK"

docker build -q -t "$NGINX_IMAGE" "$REPO/infra/nginx" >/dev/null
docker build -q -t "$BACKEND_IMAGE" "$REPO/backend" >/dev/null
docker network create --internal "$NET" >/dev/null

fail() { echo "FAIL  $1"; exit 1; }
ok() { echo "ok    $1"; }

# --- every default-site mode, rendered once, plus a token -------------------------
cat > "$WORK/render.py" <<'EOF'
import os

from app.services.nginx import render_default_site
from app.services.nginx.state import DefaultSiteSpec, DesiredState

MODES = {
    "none": None,
    "congratulations": DefaultSiteSpec(mode="congratulations"),
    "not_found": DefaultSiteSpec(mode="not_found"),
    "no_response": DefaultSiteSpec(mode="no_response"),
    "redirect": DefaultSiteSpec(mode="redirect", redirect_url="https://elsewhere.test/"),
    "custom_page": DefaultSiteSpec(mode="custom_page", html="<p>CUSTOM-PAGE</p>"),
}
for sub in ("nginx/conf.d/stream", "nginx/default", "certs/_acme-challenge"):
    os.makedirs(f"/out/data/{sub}", exist_ok=True)
with open("/out/data/certs/_acme-challenge/probe-token-0123456789", "w") as fh:
    fh.write("TOKEN-BODY\n")
for name, site in MODES.items():
    out = f"/out/data/modes/{name}"
    os.makedirs(out, exist_ok=True)
    for file, body in render_default_site(DesiredState(default_site=site)).items():
        with open(f"{out}/{file}", "w") as fh:
            fh.write(body)
EOF
MSYS_NO_PATHCONV=1 docker run --rm --user 0 --entrypoint python \
  -e DATABASE_URL=postgresql+asyncpg://probe:probe@localhost/probe -e PYTHONPATH=/app \
  -v "$REPO/backend/app:/app/app:ro" -v "$WORK_MOUNT/render.py:/render.py:ro" \
  -v "$WORK_MOUNT:/out" "$BACKEND_IMAGE" /render.py
[ -f "$WORK/data/modes/redirect/megoopm-default.conf" ] || fail "the backend rendered no default site"

# --- nginx -------------------------------------------------------------------------
# The default server always runs the bouncer, and with no CrowdSec to reach
# AppSec fails closed and denies every request. Blank APPSEC_URL so the run
# stays offline; the bouncer itself still initialises, as in production.
sed 's|^APPSEC_URL=.*|APPSEC_URL=|' "$REPO/infra/nginx/crowdsec-bouncer.conf" > "$WORK/bouncer.conf"
# File by file, not the directory: the entrypoint writes into /etc/nginx/lua.
LUA=()
for f in "$REPO"/infra/nginx/lua/*.lua; do
  LUA+=(-v "$f:/etc/nginx/lua/$(basename "$f"):ro")
done
MSYS_NO_PATHCONV=1 docker run -d --name ac-nginx --network "$NET" \
  -e NODE_ID=probe -e REDIS_URL=redis://localhost:6379/0 "${LUA[@]}" \
  -v "$REPO/infra/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" \
  -v "$WORK_MOUNT/bouncer.conf:/etc/nginx/crowdsec-bouncer.conf.template:ro" \
  -v "$WORK_MOUNT/data:/data" "$NGINX_IMAGE" >/dev/null
docker run -d --name ac-client --network "$NET" --entrypoint sleep curlimages/curl:8.11.1 600 >/dev/null

probe() { # host path -> "<status> <location>" then the body
  docker exec ac-client sh -c \
    "curl -s -o /tmp/body -w '%{http_code} %{redirect_url}' -H 'Host: $1' 'http://ac-nginx$2'; echo; cat /tmp/body 2>/dev/null" \
    || true
}
for _ in $(seq 30); do
  [ "$(probe unknown.test /healthz | head -1 | cut -d' ' -f1)" = 200 ] && break
  sleep 0.5
done

check() { # label host path status [body-grep] [location-suffix]
  local out status body
  out="$(probe "$2" "$3")"
  status="$(echo "$out" | head -1 | cut -d' ' -f1)"
  body="$(echo "$out" | tail -n +2)"
  [ "$status" = "$4" ] || { docker logs --tail 20 ac-nginx 2>&1 | tail -20; fail "$1: expected $4, got $status"; }
  if [ -n "${5:-}" ]; then
    echo "$body" | grep -q -- "$5" || fail "$1: body lacks \"$5\": $(echo "$body" | head -3)"
  fi
  if [ -n "${6:-}" ]; then
    case "$(echo "$out" | head -1 | cut -d' ' -f2)" in
      *"$6") ;;
      *) fail "$1: redirect does not end in $6: $(echo "$out" | head -1)" ;;
    esac
  fi
  ok "$1 ($status)"
}

use_mode() { # mode
  docker exec ac-nginx sh -c \
    "rm -f /data/nginx/default/* && cp /data/modes/$1/* /data/nginx/default/ && nginx -t -q && nginx -s reload" \
    || fail "$1: nginx refused the rendered default site"
  sleep 1
}

# mode | expected status for / | body grep | redirect suffix
# 444 closes the connection, which curl reports as 000.
while IFS='|' read -r mode root_status root_body root_location; do
  use_mode "$mode"
  check "$mode: a token for an unknown host" unknown.test "/.well-known/acme-challenge/$TOKEN" 200 TOKEN-BODY
  check "$mode: a missing token" unknown.test /.well-known/acme-challenge/missing 404
  check "$mode: / keeps the mode's answer" unknown.test / "$root_status" "$root_body" "$root_location"
done <<'EOF'
none|404||
not_found|404||
no_response|000||
redirect|301||elsewhere.test/
congratulations|200|MegooPM|
custom_page|200|CUSTOM-PAGE|
EOF

echo "PASS acme-challenge"
