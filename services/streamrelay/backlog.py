"""Backlog arithmetic (docs/plan/milestones.md, M4): how long until a broadcast is near-live again.

With an outage of B seconds, catch-up speed s, recording bitrate r and uplink u:
  - uploading the backlog needs at least B * r / (u - r) after reconnecting (u must exceed r);
  - playing it back at speed s needs B / (s - 1);
  - the broadcast is near-live again after roughly the larger of the two, plus buffer_target.
The phone shows the same numbers (ios/Sources/StreamRelayCore/BacklogMath.swift).
"""
from __future__ import annotations


def upload_s(outage_s: float, recording_bps: float, uplink_bps: float) -> float | None:
    """Seconds to upload the backlog after reconnecting, or None if the uplink can't keep up."""
    if uplink_bps <= recording_bps:
        return None
    return outage_s * recording_bps / (uplink_bps - recording_bps)


def playback_s(backlog_s: float, speed: float) -> float | None:
    """Seconds of catch-up playback to drain the backlog, or None at 1x (never)."""
    if speed <= 1.0:
        return None
    return max(0.0, backlog_s) / (speed - 1.0)


def back_to_live_s(outage_s: float, speed: float, recording_bps: float, uplink_bps: float,
                   buffer_target_s: float) -> float | None:
    """Roughly when the broadcast is near-live again, or None when it never is (1x, or a slow uplink)."""
    up, play = upload_s(outage_s, recording_bps, uplink_bps), playback_s(outage_s, speed)
    if up is None or play is None:
        return None
    return max(up, play) + buffer_target_s
