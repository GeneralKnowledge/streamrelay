import Foundation

/// Backlog arithmetic (docs/plan/milestones.md, M4), the same numbers as services/streamrelay/backlog.py.
///
/// With an outage of B seconds, catch-up speed s, recording bitrate r and uplink u:
/// uploading the backlog needs B·r/(u−r) after reconnecting, playing it back needs B/(s−1),
/// and the broadcast is near-live again after roughly the larger of the two plus the buffer target.
public enum BacklogMath {
    /// Seconds to upload the backlog after reconnecting, or nil when the uplink can't keep up.
    public static func uploadSeconds(outage: Double, recordingBps: Double, uplinkBps: Double) -> Double? {
        guard uplinkBps > recordingBps else { return nil }
        return outage * recordingBps / (uplinkBps - recordingBps)
    }

    /// Seconds of catch-up playback to drain the backlog, or nil at 1× (never).
    public static func playbackSeconds(backlog: Double, speed: Double) -> Double? {
        guard speed > 1 else { return nil }
        return max(0, backlog) / (speed - 1)
    }

    /// Roughly when the broadcast is near-live again, or nil when it never is.
    public static func backToLiveSeconds(outage: Double, speed: Double, recordingBps: Double, uplinkBps: Double,
                                         bufferTarget: Double) -> Double? {
        guard let up = uploadSeconds(outage: outage, recordingBps: recordingBps, uplinkBps: uplinkBps),
              let play = playbackSeconds(backlog: outage, speed: speed) else { return nil }
        return max(up, play) + bufferTarget
    }
}

/// The broadcast screen's line about what viewers see: Live, Holding, Catching up · N min behind live.
public enum LiveLine {
    public static func text(state: String, playout: BroadcastStatus.Playout?) -> String {
        let behind = playout?.behindLiveMs.map { Double($0) / 1000 }
        switch state {
        case "starting": return "Starting"
        case "holding":
            if let b = behind, b >= 5 { return "Holding · \(duration(b)) behind live" }
            return "Holding"
        case "catching_up":
            var t = "Catching up"
            if let b = behind { t += " · \(duration(b)) behind live" }
            if let eta = playout?.catchUpEtaS, eta > 0 { t += " · live in about \(duration(Double(eta)))" }
            return t
        case "live":
            if let b = behind, b >= 60 { return "Live · \(duration(b)) behind live" }
            return "Live"
        case "finishing": return "Finishing"
        case "finished": return "Ended"
        case "failed": return "Failed"
        default: return state.capitalized
        }
    }

    /// "45 s", "3 min", "1 h 5 min".
    public static func duration(_ s: Double) -> String {
        let n = Int(s.rounded())
        if n < 60 { return "\(n) s" }
        let m = Int((s / 60).rounded())
        if m < 60 { return "\(m) min" }
        return m % 60 == 0 ? "\(m / 60) h" : "\(m / 60) h \(m % 60) min"
    }
}
