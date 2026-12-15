"""Client-side daily-cap accounting and request audit log.

This local cap and audit log are the household's rail. The backend now also
has an optional per-API-key UTC-day cap and ``GET /api/v1/usage/ha-audit``
(D11); the coordinator only *reads* those for the server-cap sensor. Neither
feeds the tracker below, and the local cap is never synced to the server one.
HA is the right home for the rail: it has persistent storage, a UI, and a
notification surface, and a household-level cap is a household-level control.

(The spec's other backend ask — the ``source=ha`` attribution column — *does*
now exist: migration ``041`` added it, and ``usage.source_breakdown.ha`` in
``GET /api/v1/user`` reports the Home Assistant slice of the shared pool. It is
display-only, so it neither feeds nor replaces the daily cap below.)

The hard daily cap (spec §7) is the non-negotiable safety rail: a stuck
microphone or a misconfigured continuous-capture automation must not be able to
drain an account. When the cap is hit, voice goes quiet but automations keep
running — the STT/TTS entities simply decline, so the pipeline run ends
without a spoken response (HA core has no second TTS engine to fall back to)
and everything that is not speech carries on.

Admission reserves budget: an admitted request holds its preflight estimate
(:meth:`DailyCapTracker.reserve`) until its cloud call ends, so of two 40 s
requests against a 1-minute cap only one is admitted. Holds live in memory
only; a restart or reload releases them.

This module is pure: the caller injects the current local date and timestamp
(HA passes ``homeassistant.util.dt.now()``), so the reset-at-local-midnight and
threshold-crossing logic is deterministically unit-testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .const import AUDIT_LOG_MAX_ROWS, CAP_NOTIFY_PERCENTS

KIND_STT = "stt"
KIND_TTS = "tts"


@dataclass
class DailyCapTracker:
    """Mutable daily-usage state. Serialise via :meth:`to_dict` for HA Store."""

    day: str = ""  # ISO local date (YYYY-MM-DD) the counters below belong to
    tts_seconds: float = 0.0
    stt_seconds: float = 0.0
    # Requests recorded on ``day``. A dedicated counter rather than
    # ``len(audit)``: the audit list is a CROSS-DAY ring buffer capped at
    # AUDIT_LOG_MAX_ROWS, so its length is neither today-scoped nor an accurate
    # count once a busy day evicts older rows.
    requests_today: int = 0
    # Percent thresholds already notified *today* (so 80%/100% fire once each).
    notified: list[int] = field(default_factory=list)
    # Rolling, cross-day request log — the "what did Waven hear?" card.
    audit: list[dict] = field(default_factory=list)
    # Admission holds of requests in flight: token -> estimated seconds. Not a
    # constructor argument and never in to_dict, so a restart drops them all.
    holds: dict[object, float] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    # --- day rollover --------------------------------------------------------
    def ensure_day(self, today_iso: str) -> bool:
        """Reset the daily counters if the local day changed. Returns True iff
        a reset happened. The audit log persists across days (capped); only the
        cap counters, the request count and the notify flags reset. Holds are
        kept: the request still in flight records on the day it completes."""
        if self.day == today_iso:
            return False
        self.day = today_iso
        self.tts_seconds = 0.0
        self.stt_seconds = 0.0
        self.requests_today = 0
        self.notified = []
        return True

    # --- accounting ----------------------------------------------------------
    def reserve(self, seconds: float) -> object:
        """Hold ``seconds`` against the cap for an admitted request.

        Call it right after :meth:`would_exceed` returned False, with no
        ``await`` in between; the hold counts there and in
        :meth:`remaining_minutes`. To settle, :meth:`release` the hold, then
        :meth:`record` the real duration (no ``await`` in between either), so
        a smaller actual frees the difference.

        Args:
            seconds (float): The caller's preflight estimate; negatives count as 0.

        Returns:
            object: An opaque token for :meth:`release`, unique to this hold.

        """
        token = object()
        self.holds[token] = max(0.0, float(seconds))
        return token

    def release(self, token: object) -> bool:
        """Drop a hold from :meth:`reserve`; True iff it was still held.

        Idempotent and a no-op for another tracker's token, so ``finally`` can
        always call it."""
        return self.holds.pop(token, None) is not None

    def record(
        self,
        kind: str,
        seconds: float,
        *,
        today_iso: str,
        ts: str,
        model: str | None = None,
        voice: str | None = None,
        chars: int | None = None,
        ok: bool = True,
        detail: str | None = None,
    ) -> None:
        """Add a completed request to the counters and the audit log."""
        self.ensure_day(today_iso)
        self.requests_today += 1
        seconds = max(0.0, float(seconds))
        if kind == KIND_TTS:
            self.tts_seconds += seconds
        elif kind == KIND_STT:
            self.stt_seconds += seconds

        row: dict = {
            "ts": ts,
            "kind": kind,
            "seconds": round(seconds, 2),
            "ok": ok,
        }
        if model is not None:
            row["model"] = model
        if voice is not None:
            row["voice"] = voice
        if chars is not None:
            row["chars"] = chars
        if detail is not None:
            row["detail"] = detail
        self.audit.append(row)
        # Bound the ring buffer.
        if len(self.audit) > AUDIT_LOG_MAX_ROWS:
            del self.audit[: len(self.audit) - AUDIT_LOG_MAX_ROWS]

    # --- derived views -------------------------------------------------------
    @property
    def held_seconds(self) -> float:
        """float: Seconds held by admitted requests still in flight."""
        return sum(self.holds.values())

    @property
    def used_seconds(self) -> float:
        """float: Combined recorded STT and TTS seconds for the tracked day."""
        return self.tts_seconds + self.stt_seconds

    @property
    def used_minutes(self) -> float:
        """float: Combined recorded STT and TTS minutes for the tracked day."""
        return self.used_seconds / 60.0

    def remaining_minutes(self, cap_minutes: float) -> float:
        """Return minutes left under ``cap_minutes``, floored at 0.0.

        Net of recorded usage and in-flight holds: what admission allows now,
        as the "Voice remaining today" sensor and diagnostics show it.
        ``used_*``, :meth:`percent_used` and :meth:`is_over_cap` ignore holds.
        A disabled cap (``<= 0``) is not special-cased here: it reports 0.0.
        """
        return max(cap_minutes - (self.used_seconds + self.held_seconds) / 60.0, 0.0)

    def percent_used(self, cap_minutes: float) -> float:
        """Return usage as a percent of ``cap_minutes``, capped at 100.0; 0.0 if disabled."""
        if cap_minutes <= 0:
            return 0.0
        return min(self.used_minutes / cap_minutes * 100.0, 100.0)

    def is_over_cap(self, cap_minutes: float) -> bool:
        """True once recorded usage reaches the cap. ``cap_minutes <= 0`` disables
        the cap. Holds are ignored here and by :meth:`percent_used` (which drives
        the 80%/100% notifications): neither fires for spend that may not happen."""
        if cap_minutes <= 0:
            return False
        return self.used_minutes >= cap_minutes

    def would_exceed(self, cap_minutes: float, seconds: float) -> bool:
        """Pre-flight check: would charging ``seconds`` reach or pass the cap?
        Used to decline a request *before* spending the minute upstream.
        Recorded usage and every current hold count. ``cap_minutes <= 0``
        disables the cap.

        ``>=`` here, matching :meth:`is_over_cap`. They used to disagree — this
        one was ``>`` — which made the two views of "at the cap" contradict
        each other at exactly the boundary: `binary_sensor.cap_reached` said
        on, while `cap_allows(0)` (the STT entity's only honest pre-flight,
        since an utterance's length isn't known up front) still said yes, so
        one more full-length utterance went through *after* the household had
        been told voice was paused. The cap is a hard safety rail; when the two
        readings disagree the rail has to win. Holds can only make this one
        decline earlier than :meth:`is_over_cap` turns on, never later."""
        if cap_minutes <= 0:
            return False
        committed = self.used_seconds + self.held_seconds
        return (committed + max(0.0, seconds)) / 60.0 >= cap_minutes

    def newly_crossed(self, cap_minutes: float) -> list[int]:
        """Return the notify thresholds (80, 100) crossed since the last call,
        marking them so each fires at most once per local day. The caller turns
        these into HA persistent notifications."""
        if cap_minutes <= 0:
            return []
        pct = self.percent_used(cap_minutes)
        crossed: list[int] = []
        for threshold in CAP_NOTIFY_PERCENTS:
            if pct >= threshold and threshold not in self.notified:
                self.notified.append(threshold)
                crossed.append(threshold)
        return crossed

    # --- persistence ---------------------------------------------------------
    def to_dict(self) -> dict:
        """Return the HA Store payload; lists are shallow copies. Holds are left
        out on purpose: a restart releases them."""
        return {
            "day": self.day,
            "tts_seconds": self.tts_seconds,
            "stt_seconds": self.stt_seconds,
            "requests_today": self.requests_today,
            "notified": list(self.notified),
            "audit": list(self.audit),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "DailyCapTracker":
        """Rebuild a tracker from a Store payload without rolling the day.

        Args:
            data (dict | None): A :meth:`to_dict` payload; falsy yields a fresh tracker.

        Returns:
            DailyCapTracker: Audit trimmed to the newest AUDIT_LOG_MAX_ROWS (200) rows.

        Raises:
            TypeError: A numeric field holds a non-numeric type.
            ValueError: A numeric field holds an unparsable string.

        """
        if not data:
            return cls()
        # Trim a possibly-oversized persisted blob (older build, hand edit) so
        # the count never transiently exceeds the bound before the next record().
        audit = list(data.get("audit") or [])[-AUDIT_LOG_MAX_ROWS:]
        return cls(
            day=str(data.get("day") or ""),
            tts_seconds=float(data.get("tts_seconds") or 0.0),
            stt_seconds=float(data.get("stt_seconds") or 0.0),
            # Missing key → 0. It cannot be recovered from the audit rows: the
            # coordinator stamps ``ts`` in UTC while ``day`` is the LOCAL date,
            # so a date-prefix match would miscount for every user not on UTC.
            # No released build ever wrote a blob without this key, so 0 only
            # ever applies to a hand-edited store.
            requests_today=int(data.get("requests_today") or 0),
            notified=[int(p) for p in (data.get("notified") or [])],
            audit=audit,
        )
