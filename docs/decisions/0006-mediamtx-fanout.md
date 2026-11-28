# 0006: MediaMTX as the local hub; one forwarder per destination

## Decision
Playout publishes once to a MediaMTX path on the Compose network (`rtmp://mediamtx:1935/b/<broadcast>`, where `mediamtx` is the Compose service name). Each destination is a separate copy-only forwarder (`ffmpeg -i rtmp://mediamtx:1935/b/<broadcast> -c copy -f flv <destination URL>/<key>`) supervised by the destination manager, so one destination failing or reconnecting never affects another, and nothing is encoded twice. MediaMTX also gives us a local preview (HLS/WebRTC) for the dashboard and OBS/ffplay for tests.

**Stream keys travel encrypted, always** (Reuben, 2026-11-22). Every destination, Twitch, YouTube and custom, must use an `rtmps://` ingest URL; the destination manager rejects any `rtmp://` URL when the destination is saved, and the database enforces the same rule. There is no plain-rtmp opt-in in v1; local tests (OBS, ffplay) read the MediaMTX path on the Compose network instead of being a destination.

**Keys never reach logs.** FFmpeg prints output URLs, which contain the key, on stderr. The destination manager reads each forwarder's stderr line by line and replaces the key (and its URL-encoded form) with `***` before anything is logged or stored, for successful and failed runs alike; error lines are kept otherwise intact. The key is passed to ffmpeg as an argument inside the server's container only, never through a shell. Test (M5): run forwarders against a refusing and a working receiver and grep all logs and the `events` table for the key, raw and URL-encoded.

**Certificates are verified.** For `rtmps://`, the forwarder runs ffmpeg with TLS peer verification on (`-tls_verify 1` with the system CA bundle) so the ingest hostname must match its certificate. The FFmpeg build, its version and TLS library are pinned in the server image and recorded in this ADR when the image is built in M5, not assumed now. Test (M5): a receiver with a self-signed certificate is refused, and so is a receiver with a trusted certificate for a different hostname.

MediaMTX does **not** own segments, ordering, holding media or recovery; StreamRelay does. Its own always-available/fallback feature is not used, because our playout already guarantees a continuous publish.

**Built (M5, 2026-11-28).** `streamrelay-fanout` (`services/streamrelay/fanout.py`) runs the forwarders; keys are sealed with AES-256-GCM under `SR_KEY_ENCRYPTION_KEY`, the destination id as associated data. FFmpeg in the bench: 6.1.1 (Ubuntu 24.04 package), TLS through GnuTLS; `-tls_verify 1 -ca_file` refuses a self-signed certificate ("Peer certificate failed verification") and a trusted certificate for another hostname ("The certificate's owner does not match hostname"). The server image (`python:3.12-slim`, Debian's ffmpeg) is to be checked the same way when it is built for the Hetzner server.

## Revisit if
MediaMTX adds latency or a failure mode we can't control; the forwarders can read straight from the playout over a local pipe instead.
