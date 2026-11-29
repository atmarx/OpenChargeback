#!/bin/sh
# The public demo's PID 1: seed, serve, and wipe it all on the clock.
#
# Every cycle starts from the same place: the instance directory (a tmpfs)
# is emptied, the seed (/demo/seed, imported once at startup) is put back,
# and the app serves until the next boundary (the top of the hour by
# default, counted in UTC from the epoch, the same arithmetic as the
# banner's countdown).  Then the app is
# stopped and the cycle starts again.  The app makes a fresh session key
# each time it starts, so everyone is signed out at the reset too.
#
# Seed files are named <source>_<YYYY-MM>.csv, like sample_data/inputs.
set -u

INSTANCE=/app/instance
SEED=/demo/seed
RESET_MINUTES=${OCB_DEMO_RESET_MINUTES:-60}
PERIOD=$((RESET_MINUTES * 60))

app=""
nap=""
stop() {
    [ -n "$nap" ] && kill "$nap" 2>/dev/null
    [ -n "$app" ] && kill "$app" 2>/dev/null && wait "$app"
    exit 0
}
trap stop TERM INT

# Import the seed once and keep a copy: restoring it at each reset takes a
# second, where importing again took about fifteen, all of it downtime.
SNAPSHOT=/tmp/seeded
find "$INSTANCE" -mindepth 1 -delete
for f in "$SEED"/*_*.csv; do
    [ -f "$f" ] || continue
    name=$(basename "$f" .csv)
    if ! openchargeback ingest "$f" -s "${name%_*}" -p "${name##*_}" >/dev/null; then
        echo "demo: seeding $name failed" >&2
    fi
done
rm -rf "$SNAPSHOT"
cp -a "$INSTANCE" "$SNAPSHOT"
echo "demo: seeded"

while :; do
    find "$INSTANCE" -mindepth 1 -delete
    cp -a "$SNAPSHOT"/. "$INSTANCE"/
    echo "demo: restored the seed, serving until the next reset"

    openchargeback serve --host 0.0.0.0 --port 3000 &
    app=$!

    deadline=$(( ($(date +%s) / PERIOD + 1) * PERIOD ))
    # Short naps in the background, so TERM interrupts the wait at once and
    # an app that dies on its own is noticed (and the container exits, for
    # docker to restart) instead of serving nothing until the hour.
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if ! kill -0 "$app" 2>/dev/null; then
            echo "demo: the app exited on its own" >&2
            exit 1
        fi
        sleep 5 & nap=$!
        wait "$nap"
        nap=""
    done

    echo "demo: reset"
    kill "$app" 2>/dev/null
    wait "$app"
    app=""
done
