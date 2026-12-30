#!/usr/bin/env bash
# Deploy Boxmas to a Fly.io Sprite over the Sprites HTTP API.
# Needs SPRITES_TOKEN (an organization token) and ORG (the org slug).
set -euo pipefail

API="https://api.sprites.dev/v1"
AUTH="Authorization: Bearer ${SPRITES_TOKEN:?set SPRITES_TOKEN}"
VER="Sprites-Api-Version: 2026-12-01"
JSON="Content-Type: application/json"
SPRITE="${SPRITE:-boxmas}"
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "1/5 create sprite $SPRITE"
curl -sS -X POST "$API/sprites" -H "$AUTH" -H "$VER" -H "$JSON" \
  -d "{\"name\":\"$SPRITE\"}" | head -c 400; echo

echo "2/5 write the app"
curl -sS -X PUT "$API/sprites/$SPRITE/fs/write?path=/home/sprite/boxmas/app.py" \
  -H "$AUTH" -H "$VER" -H "Content-Type: application/octet-stream" \
  --data-binary @"$HERE/app.py" | head -c 300; echo

echo "3/5 register the http service on 8080"
curl -sS -X PUT "$API/sprites/$SPRITE/services/http" -H "$AUTH" -H "$VER" -H "$JSON" \
  -d '{"endpoint":{"port":8080,"protocol":"http"},"process":{"argv":["python3","/home/sprite/boxmas/app.py"]}}' \
  | head -c 400; echo

echo "4/5 make the URL public"
curl -sS -X PUT "$API/sprites/$SPRITE" -H "$AUTH" -H "$VER" -H "$JSON" \
  -d '{"url_settings":{"auth":"public"}}' | head -c 300; echo

echo "5/5 wake it and check health"
URL="https://http--$SPRITE--default--${ORG:?set ORG}.sprites.app"
for i in 1 2 3 4 5 6 7 8; do
  code=$(curl -s -o /tmp/boxmas-health.json -w '%{http_code}' --max-time 25 "$URL/healthz" || true)
  echo "  $URL/healthz -> $code $(head -c 200 /tmp/boxmas-health.json)"
  [ "$code" = "200" ] && break
  sleep 4
done
echo "live: $URL"
