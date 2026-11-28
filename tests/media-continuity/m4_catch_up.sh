#!/usr/bin/env bash
# M4 acceptance runs (docs/plan/milestones.md, M4): a 30-minute test clip uploaded in real
# time with a 5-minute outage at 120 s, checked by tools/verify on an independent recording.
#
#   tests/media-continuity/m4_catch_up.sh <work dir> catch_up 1.25   # nothing skipped, pitch kept,
#   tests/media-continuity/m4_catch_up.sh <work dir> catch_up 1.5    # back near live as predicted
#   tests/media-continuity/m4_catch_up.sh <work dir> hold 1.5 60     # hold with max_delay_s 60
#
# Each run takes about 31 minutes. Makes the clip on first use (cached in $M4_CACHE).
# KILL_PLAYOUT_AT=<seconds,...> also kills the playout process mid-run (restart check).
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
work=${1:?work dir}; mode=${2:-catch_up}; speed=${3:-1.25}; max_delay=${4:-}
cache=${M4_CACHE:-$root/data/m4-clip}
if [[ ! -f "$cache/segs/index.m3u8" ]]; then
  mkdir -p "$cache"
  python3 "$root/tools/testclip/make_clip.py" "$cache/clip.mp4" --seconds 1800
  "$root/tools/testclip/segment.sh" "$cache/clip.mp4" "$cache/segs"
fi
extra=(); vextra=()
if [[ -n "$max_delay" ]]; then extra=(--max-delay "$max_delay"); vextra=(--max-delay "$max_delay"); fi
"$root/tests/media-continuity/run_upload.sh" "$cache/segs" "$work" --mode "$mode" --max-speed "$speed" \
  "${extra[@]}" --offline 120:300 --duplicate 0.05 --reorder 0.05 --seed 11
python3 "$root/tools/verify/verify.py" "$work" --mode "$mode" --speed "$speed" "${vextra[@]}" \
  --buffer-target 8 --resume-threshold 10
