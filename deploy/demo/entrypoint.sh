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
# TERM, then KILL if it hasn't gone in 10 seconds.  A request stuck in a
# backtracking regex holds the GIL, and the app never gets to handle TERM.
halt() {
    kill "$app" 2>/dev/null
    i=0
    while kill -0 "$app" 2>/dev/null && [ "$i" -lt 10 ]; do
        sleep 1
        i=$((i + 1))
    done
    kill -9 "$app" 2>/dev/null
    wait "$app" 2>/dev/null
    app=""
}

# Can the app still answer?  A process that is alive but wedged passes kill -0.
healthy() {
    python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/health', timeout=10)" \
        >/dev/null 2>&1
}

stop() {
    [ -n "$nap" ] && kill "$nap" 2>/dev/null
    [ -n "$app" ] && halt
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
    # docker to restart) instead of serving nothing until the hour.  Every
    # 30 seconds, /health too: three misses in a row (a visitor's regex, a
    # login flood) and the app is killed and the seed restored early, rather
    # than serving nothing until the hour, or forever if TERM can't land.
    ticks=0
    misses=0
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if ! kill -0 "$app" 2>/dev/null; then
            echo "demo: the app exited on its own" >&2
            exit 1
        fi
        sleep 5 & nap=$!
        wait "$nap"
        nap=""
        ticks=$((ticks + 1))
        if [ $((ticks % 6)) -eq 0 ]; then
            if healthy; then
                misses=0
            else
                misses=$((misses + 1))
                echo "demo: /health missed ($misses of 3)" >&2
                [ "$misses" -ge 3 ] && break
            fi
        fi
    done

    if [ "$misses" -ge 3 ]; then
        echo "demo: the app stopped answering; killing it and restoring the seed" >&2
    else
        echo "demo: reset"
    fi
    halt
done
