#!/usr/bin/env bash
# M5 bench (docs/plan/milestones.md, M5): two local rtmps receivers; receiver b is blocked with
# iptables for 2 minutes. Receiver a must never drop; b must reconnect by itself; no stream key
# may appear in any log, event or API answer. TLS is verified against a throwaway test CA, and two
# more receivers (self-signed, wrong hostname) must be refused.
#
#   tests/media-continuity/m5_fanout.sh <work dir>        # about 7 minutes; needs root for iptables
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
work=${1:?work dir}; tls=$(mktemp -d)
clip=${M5_CACHE:-$root/data/m5-clip}
BLOCK_AT=${BLOCK_AT:-120} BLOCK_S=${BLOCK_S:-120}   # seconds after the phone starts; b is up well before
rm -rf "$work"   # an old phone.jsonl must not be read as this run's start
if [[ ! -f "$clip/segs/index.m3u8" ]]; then
  mkdir -p "$clip"
  python3 "$root/tools/testclip/make_clip.py" "$clip/clip.mp4" --seconds 360
  "$root/tools/testclip/segment.sh" "$clip/clip.mp4" "$clip/segs"
fi

# test CA, a good certificate for localhost, a self-signed one, one for another hostname
cd "$tls"
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=StreamRelay test CA" 2>/dev/null
mk() {  # name, CN, SAN
  openssl req -newkey rsa:2048 -nodes -keyout "$1.key" -out "$1.csr" -subj "/CN=$2" 2>/dev/null
  printf "subjectAltName=%s\n" "$3" > "$1.ext"
  openssl x509 -req -in "$1.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -out "$1.crt" -days 2 -extfile "$1.ext" 2>/dev/null
}
mk good localhost "DNS:localhost,IP:127.0.0.1"; mk other elsewhere.example "DNS:elsewhere.example"
openssl req -x509 -newkey rsa:2048 -nodes -keyout self.key -out self.crt -days 2 -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost" 2>/dev/null
pids=()
receiver() {  # name, port, cert
  cat > "rx-$1.yml" <<YML
logLevel: info
rtmp: yes
rtmpEncryption: strict
rtmpsAddress: :$2
rtmpServerKey: $tls/$3.key
rtmpServerCert: $tls/$3.crt
rtsp: no
hls: no
webrtc: no
srt: no
api: no
metrics: no
pprof: no
playback: no
paths:
  all_others:
YML
  ${MEDIAMTX:-mediamtx} "rx-$1.yml" > "rx-$1.log" 2>&1 & pids+=($!)
}
receiver a 19461 good; receiver b 19462 good; receiver self 19463 self; receiver other 19464 other
unblock() { iptables -D INPUT -p tcp --dport 19462 -j DROP 2>/dev/null || true; }
cleanup() { unblock; for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT
cd "$root"; sleep 1

FANOUT_CA="$tls/ca.crt" FANOUT_RECEIVERS="a=19461 b=19462 self=19463 other=19464" \
  "$root/tests/media-continuity/run_upload.sh" "$clip/segs" "$work" --mode catch_up --seed 5 &
run=$!
until [[ -s "$work/phone.jsonl" ]]; do sleep 0.2; done
t0=$(python3 -c "import json;print(json.loads(open('$work/phone.jsonl').readline())['t0'])")
python3 -c "import time; time.sleep(max(0, $t0 + $BLOCK_AT - time.time()))"
iptables -I INPUT -p tcp --dport 19462 -j DROP; echo "$(date +%s.%N) blocked b" >> "$work/block.log"
sleep "$BLOCK_S"
unblock; echo "$(date +%s.%N) unblocked b" >> "$work/block.log"
wait $run
cp "$tls"/rx-*.log "$work/"
python3 "$root/tools/verify/fanout_check.py" "$work" --blocked "b:$BLOCK_AT:$BLOCK_S" --refused self --refused other
