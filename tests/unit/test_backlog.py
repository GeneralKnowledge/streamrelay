"""Backlog arithmetic (milestones M4): the numbers the phone and the status API show."""
from __future__ import annotations

import pytest

from streamrelay import backlog


def test_playback_five_minute_gap():
    # 5 min behind at 1.25x takes 20 min; at 1.5x, 10 min
    assert backlog.playback_s(300, 1.25) == pytest.approx(1200)
    assert backlog.playback_s(300, 1.5) == pytest.approx(600)


def test_playback_never_at_1x():
    assert backlog.playback_s(300, 1.0) is None
    assert backlog.playback_s(-5, 1.5) == 0


def test_upload_needs_headroom():
    # 4 Mbit/s recording on a 6 Mbit/s uplink: 300 s of backlog takes 600 s to upload
    assert backlog.upload_s(300, 4e6, 6e6) == pytest.approx(600)
    assert backlog.upload_s(300, 4e6, 4e6) is None


def test_back_to_live_is_larger_plus_buffer():
    assert backlog.back_to_live_s(300, 1.25, 4e6, 6e6, 8) == pytest.approx(1208)   # playback bound
    assert backlog.back_to_live_s(300, 2.0, 4e6, 6e6, 8) == pytest.approx(608)     # upload bound
    assert backlog.back_to_live_s(300, 1.0, 4e6, 6e6, 8) is None
