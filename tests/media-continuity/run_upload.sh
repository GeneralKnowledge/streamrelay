#!/usr/bin/env bash
# One media-continuity run on this machine: Postgres, MediaMTX, the API, the
# playout supervisor, the fake phone and an independent viewer (ffmpeg -c copy
# reading what MediaMTX serves). Then tools/verify checks the recording.
#
#   run_upload.sh <segments dir> <work dir> [fake-phone options...]
#
# KILL_PLAYOUT_AT=100,200 kills the playout process (SIGKILL) that many seconds
# after the broadcast starts; the supervisor restarts it from its checkpoint.
# The viewer then reconnects too, writing rec0.flv, rec1.flv, ... instead of rec.flv.
#
# Needs: python package installed (pip install -e .), ffmpeg, mediamtx on PATH
# (or MEDIAMTX=...), and either SR_DATABASE_URL pointing at an empty database
# or PostgreSQL binaries (PG_BIN, default /usr/lib/postgresql/16/bin) to start
# a throwaway cluster.
set -euo pipefail
segs=$(realpath "$1"); work=$2; shift 2
root=$(cd "$(dirname "$0")/../.." && pwd)
rm -rf "$work"; mkdir -p "$work"; work=$(realpath "$work")
pids=()
cleanup() { for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; wait 2>/dev/null || true
            if [[ -n "${pgdir:-}" ]]; then $as_pg "$PG_BIN/pg_ctl -D $pgdir/data -m fast stop" >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT

# Postgres
if [[ -z "${SR_DATABASE_URL:-}" ]]; then
  PG_BIN=${PG_BIN:-/usr/lib/postgresql/16/bin}
  pgdir=$(mktemp -d); port=${PGPORT_M1:-5498}
  as_pg="sh -c"; if [[ $(id -u) == 0 ]]; then chown postgres "$pgdir"; as_pg="su postgres -c"; fi
  $as_pg "$PG_BIN/initdb -D $pgdir/data -A trust -U postgres" > "$work/postgres.log" 2>&1
  $as_pg "$PG_BIN/pg_ctl -D $pgdir/data -o '-p $port -k /tmp' -l $pgdir/log -w start" >> "$work/postgres.log" 2>&1
  export SR_DATABASE_URL="postgresql://postgres@127.0.0.1:$port/postgres"
fi
export SR_STORE_DIR="$work/store" SR_STATIC_TOKEN=${SR_STATIC_TOKEN:-m1-$(od -An -tx1 -N16 /dev/urandom | tr -d " \n")}
mtx=${MTX_PORT:-1935}   # MTX_PORT, SR_PORT and PGPORT_M1 let two runs share the machine
export SR_RTMP_URL_TEMPLATE="rtmp://127.0.0.1:$mtx/live/{broadcast_id}" SR_PORT=${SR_PORT:-8080}

# the server key for destination stream keys (the API seals them, the fan-out opens them)
if [[ -n "${FANOUT_RECEIVERS:-}" ]]; then
  export SR_KEY_ENCRYPTION_KEY=${SR_KEY_ENCRYPTION_KEY:-$(head -c 32 /dev/urandom | base64)}
fi

# MediaMTX (the receiver; its log counts publish sessions)
sed "s/^rtmpAddress: .*/rtmpAddress: :$mtx/" "$root/deploy/mediamtx.yml" > "$work/mediamtx.yml"
${MEDIAMTX:-mediamtx} "$work/mediamtx.yml" > "$work/mediamtx.log" 2>&1 & pids+=($!)
# API, then the playout supervisor
streamrelay-api > "$work/api.log" 2>&1 & pids+=($!)
until curl -sf "http://127.0.0.1:$SR_PORT/v1/health" > /dev/null; do sleep 0.2; done
streamrelay-playout --log-dir "$work/playout" > "$work/playout.log" 2>&1 & pids+=($!)

# Destinations (M5): FANOUT_RECEIVERS="a=19361 b=19362" names rtmps receivers already listening on
# localhost (cert from FANOUT_CA). Each becomes a destination whose stream key is its name plus a
# random part; a recorder per receiver writes dest-<name>-<n>.flv, one file per session.
phone_extra=()
if [[ -n "${FANOUT_RECEIVERS:-}" ]]; then
  export SR_FANOUT_CA_FILE=${FANOUT_CA:?set FANOUT_CA to the receivers CA certificate}
  ids=()
  for rx in $FANOUT_RECEIVERS; do
    name=${rx%%=*}; port=${rx#*=}; key="$name-$(od -An -tx1 -N8 /dev/urandom | tr -d ' \n')"
    echo "$name $port $key" >> "$work/receivers.txt"
    id=$(curl -sf -H "Authorization: Bearer $SR_STATIC_TOKEN" -H 'Content-Type: application/json' \
      -d "{\"kind\":\"rtmp\",\"name\":\"$name\",\"ingest_url\":\"rtmps://localhost:$port/live\",\"stream_key\":\"$key\"}" \
      "http://127.0.0.1:$SR_PORT/v1/destinations" | python3 -c "import json,sys;print(json.load(sys.stdin)['id'])")
    ids+=("$id")
  done
  phone_extra=(--destinations "$(IFS=,; echo "${ids[*]}")")
  python3 -m streamrelay.fanout > "$work/fanout.log" 2>&1 & pids+=($!)
  while read -r name port key; do
    ( i=0; while [[ ! -f "$work/stop_viewer" ]]; do
        ffmpeg -nostdin -v warning -rw_timeout 5000000 -tls_verify 1 -ca_file "$FANOUT_CA" \
          -i "rtmps://localhost:$port/live/$key" -c copy -f flv "$work/dest-$name-$i.flv" 2>> "$work/dest-$name.log" \
          && true
        [[ -s "$work/dest-$name-$i.flv" ]] && { echo "$(date +%s.%N) session $i closed" >> "$work/dest-$name.sessions"; i=$((i + 1)); }
        sleep 0.5
      done ) & pids+=($!)
  done < "$work/receivers.txt"
fi

# The phone
python3 "$root/tools/fake_phone/fake_phone.py" --api "http://127.0.0.1:$SR_PORT" --token "$SR_STATIC_TOKEN" \
  --segments "$segs" --log "$work/phone.jsonl" "${phone_extra[@]}" "$@" > "$work/phone.out" 2>&1 & phone=$!
until [[ -s "$work/phone.out" ]]; do sleep 0.1; kill -0 $phone 2>/dev/null || { cat "$work/phone.out"; exit 1; }; done
bid=$(head -1 "$work/phone.out")
echo "broadcast $bid"

# Independent viewer: starts as soon as the playout publishes
until grep -q "is publishing to path 'live/$bid'" "$work/mediamtx.log"; do sleep 0.1; done
if [[ -z "${KILL_PLAYOUT_AT:-}" ]]; then
  ffmpeg -nostdin -v warning -i "rtmp://127.0.0.1:$mtx/live/$bid" -c copy -f flv "$work/rec.flv" 2> "$work/reader.log" & rec=$!
else
  # a viewer that reconnects, like a platform does: one recording per publish session
  ( i=0; while [[ ! -f "$work/stop_viewer" ]]; do
      if (( $(grep -c "is publishing to path 'live/$bid'" "$work/mediamtx.log") > i )); then
        ffmpeg -nostdin -v warning -i "rtmp://127.0.0.1:$mtx/live/$bid" -c copy -f flv "$work/rec$i.flv" 2>> "$work/reader.log"
        echo "$(date +%s.%N) viewer $i closed" >> "$work/viewer.log"; i=$((i + 1))
      fi
      sleep 0.05
    done ) & rec=$!
  t_start=$(python3 -c "import json;print(json.loads(open('$work/phone.jsonl').readline())['t0'])")
  ( for at in ${KILL_PLAYOUT_AT//,/ }; do
      python3 -c "import time; time.sleep(max(0, $t_start + $at - time.time()))"
      pkill -9 -f "streamrelay.playout.engine --broadcast $bid" && echo "$(date +%s.%N) killed playout at $at s" >> "$work/kills.log"
    done ) & pids+=($!)
fi
echo "viewer started; uploading in real time"

wait $phone || { echo "fake phone failed"; tail "$work/phone.out"; exit 1; }
echo "phone done; waiting for the playout to finish"
until grep -q "$bid: playout finished" "$work/playout.log"; do sleep 1; done
# the viewer ends by itself when the publisher closes; give it 15 s
if [[ -n "${KILL_PLAYOUT_AT:-}" || -n "${FANOUT_RECEIVERS:-}" ]]; then
  sleep 3; touch "$work/stop_viewer"; pkill -INT -f "ffmpeg .*live/$bid" 2>/dev/null || true
fi
if [[ -n "${FANOUT_RECEIVERS:-}" ]]; then
  sleep 5   # the forwarders see the end of their source and the recorders the end of theirs
  while read -r _ _ key; do pkill -INT -f "ffmpeg .*live/$key" 2>/dev/null || true; done < "$work/receivers.txt"
  curl -sf -H "Authorization: Bearer $SR_STATIC_TOKEN" "http://127.0.0.1:$SR_PORT/v1/broadcasts/$bid/status" \
    > "$work/status.json" || true
  curl -sf -H "Authorization: Bearer $SR_STATIC_TOKEN" "http://127.0.0.1:$SR_PORT/v1/destinations" \
    > "$work/destinations.json" || true
  psql "$SR_DATABASE_URL" -Atc "SELECT kind, detail FROM events ORDER BY id" > "$work/events.txt"
fi
for _ in $(seq 150); do kill -0 $rec 2>/dev/null || break; sleep 0.1; done
kill -INT $rec 2>/dev/null || true; wait $rec 2>/dev/null || true
cp "$work/playout/$bid.jsonl" "$work/playout.jsonl"
psql "$SR_DATABASE_URL" -Atc "SELECT play_result, count(*) FROM segments GROUP BY 1 ORDER BY 1" > "$work/segments_played.txt"
psql "$SR_DATABASE_URL" -Atc "SELECT at, detail FROM events WHERE kind = 'state_change' ORDER BY id" > "$work/state_events.txt"
echo "run done: $work"
