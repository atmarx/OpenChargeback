#!/bin/sh
# Bring the public demo up on its droplet.  Run there by CI:
#
#   ssh deploy@droplet "OCB_TAG=<sha7> sh -s" < deploy/demo/deploy.sh
#
# after rsync has put compose.yml, config.yaml, entrypoint.sh, seed/ and
# samples/ in $DIR.  Nothing here is secret: the demo has no keys.
set -eu

: "${OCB_TAG:?set OCB_TAG to the image tag (short sha)}"
DIR=${OCB_DEMO_DIR:-/opt/projects/openchargeback-demo}
cd "$DIR"
export OCB_TAG

docker compose pull </dev/null
docker compose up -d --remove-orphans </dev/null

# Seeding runs before the app listens, so give it a minute.
i=0
until [ "$(docker inspect -f '{{.State.Health.Status}}' openchargeback-demo 2>/dev/null)" = healthy ]; do
    i=$((i + 1))
    if [ "$i" -gt 30 ]; then
        echo "FATAL: openchargeback-demo isn't healthy after 150s" >&2
        docker compose logs --tail 50 app </dev/null >&2
        exit 1
    fi
    sleep 5
done

if command -v curl >/dev/null; then
    curl -fsS -o /dev/null http://127.0.0.1:3018/login
else
    wget -q -O /dev/null http://127.0.0.1:3018/login
fi
echo "openchargeback-demo $OCB_TAG is up on 127.0.0.1:3018"
docker image prune -f >/dev/null </dev/null || true
