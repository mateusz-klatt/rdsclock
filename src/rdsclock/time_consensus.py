"""Multi-source time consensus + per-station trust scoring + holdover.

Design rationale (GPS-denied passive-RF operation):
    - Maintain a watchlist of FM stations together with a trust score.
    - For each station, observed Clock-Time is translated into an
      "offset relative to the local monotonic clock".
    - The consensus time is the median of those offsets across N ≥ 2
      stations.
    - When a station diverges from the median, its trust score drops
      (Hampel outlier rule).
    - Holdover: between successive CT messages we extrapolate UTC from
      the local monotonic clock, adjusted for an estimated ppm drift.
      Uncertainty grows linearly with the age of the most recent CT.
    - Operator display: ``UTC HH:MM:SS  ±Xs  N=4  trust=HIGH``.
"""

import bisect
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum

from .rds_clock import ClockTime


class TrustLevel(Enum):
    HIGH = "HIGH"  # ≥3 distinct confirmed PIs agree on recent CT (<2 min old)
    MEDIUM = "MEDIUM"  # ≥2 distinct confirmed PIs agree on recent CT
    LOW = "LOW"  # 1 station, or stale (>5 min)
    STALE = "STALE"  # holdover beyond the mission precision threshold


# Outlier threshold: a station whose CT diverges from the median by more
# than this number of seconds is penalised.
#
# RDS Group 4A only carries hour and minute — there are no seconds in the
# protocol. A "minute" only ticks over when the station's internal clock
# crosses the boundary, and different stations broadcast Group 4A at
# different phases (one may emit CT shortly after :00, another shortly
# before :30, etc.). Two well-synchronised stations observed at the same
# wall-clock moment can therefore differ by up to ~60 s purely because of
# this protocol granularity. The estimator extrapolates each observation
# with the local monotonic clock, so the practical sub-minute spread is
# normally well below 60 s, but to give honest stations breathing room
# across the minute boundary we add a half-step safety margin (45 s for
# the protocol step plus 45 s for inter-station phase) → 90 s.
OUTLIER_THRESHOLD_S = 90.0

# Stale threshold: CT older than this is treated as obsolete.
STALE_AGE_S = 300.0

# Penalty applied per consecutive outlier observation.
OUTLIER_PENALTY = 0.4

# Bonus applied when a station agrees with the median.
AGREEMENT_BONUS = 0.05

# Default oscillator ppm used to grow uncertainty with holdover age.
DEFAULT_LOCAL_OSC_PPM = 50.0  # typical RTL-SDR crystal: 20–50 ppm
MINUTE_NS = 60_000_000_000


@dataclass
class StationFingerprint:
    """Raw RF features used for anti-spoof checks. All fields optional."""

    pi_code: int | None = None
    cfo_hz: float | None = None  # actual carrier offset vs 57 kHz
    rssi_db: float | None = None  # IQ power
    group_4a_rate_hz: float | None = None  # rate of Group 4A frames
    rds_to_audio_ratio: float | None = None


@dataclass
class StationObservation:
    """A single Clock-Time observation from a station.

    ``receiver`` names the receiver that heard it (``host:port``), if known.
    """

    freq_hz: float
    pi: int | None
    ct_utc: datetime
    received_monotonic: float  # monotonic clock at the moment of reception (s)
    fingerprint: StationFingerprint = field(default_factory=StationFingerprint)
    clock_time: ClockTime | None = None
    rx_monotonic_ns: int | None = None
    received_wall_utc: datetime | None = None
    tx_latency_ns: int | None = None
    receiver: str | None = None

    def __post_init__(self) -> None:
        if self.ct_utc.tzinfo is None:
            self.ct_utc = self.ct_utc.replace(tzinfo=UTC)
        if self.clock_time is not None and self.rx_monotonic_ns is None:
            self.rx_monotonic_ns = self.clock_time.rx_monotonic_ns
        if self.received_wall_utc is not None and self.received_wall_utc.tzinfo is None:
            self.received_wall_utc = self.received_wall_utc.replace(tzinfo=UTC)

    @property
    def reception_monotonic(self) -> float:
        """Use CT receipt time when available, rather than decode completion."""
        if self.rx_monotonic_ns is not None:
            return self.rx_monotonic_ns / 1_000_000_000
        return self.received_monotonic


@dataclass
class StationTrack:
    """Per-transmitter state, keyed by PI and frequency bin.

    ``observations`` are ordered by reception time, so that ``last`` is the
    latest reception even when receivers working in parallel report an older
    one later. ``consensus_status`` is the track's part in the latest
    :meth:`TimeConsensus.consensus`: ``"contributing"``, ``"outlier"``, or
    ``None`` when it was not counted.
    """

    freq_hz: float
    pi: int | None
    observations: list[StationObservation] = field(default_factory=list)
    trust_score: float = 0.5  # in [0..1], starts neutral
    consecutive_outliers: int = 0
    fingerprint_baseline: StationFingerprint | None = None
    tx_latency_ns: int | None = None
    consensus_status: str | None = None

    @property
    def label(self) -> str:
        pi_str = f"PI=0x{self.pi:04X}" if self.pi is not None else "PI=?"
        return f"{self.latest_freq_hz / 1e6:.2f}MHz {pi_str}"

    @property
    def last(self) -> StationObservation | None:
        return self.observations[-1] if self.observations else None

    @property
    def latest_freq_hz(self) -> float:
        """Tuning of the latest observation; ``freq_hz`` keeps the first one.

        Observations within one 100 kHz bin share a track, so a station can
        move to another tuning without starting a new track.
        """
        return self.last.freq_hz if self.last is not None else self.freq_hz

    def estimated_utc_now(self, monotonic_now: float) -> datetime | None:
        """Extrapolate UTC from the last CT observation plus elapsed monotonic time."""
        if not self.observations:
            return None
        last = self.observations[-1]
        dt = monotonic_now - last.reception_monotonic
        return last.ct_utc + timedelta(seconds=dt)

    def age_s(self, monotonic_now: float) -> float:
        if not self.observations:
            return float("inf")
        return monotonic_now - self.observations[-1].reception_monotonic

    def add_observation(self, obs: StationObservation) -> None:
        # A late report of an older reception goes before the newer ones,
        # never after them: it must not become the anchor that ages the track.
        bisect.insort_right(
            self.observations, obs, key=lambda observation: observation.reception_monotonic
        )
        # Trim to the most recent 30 observations to bound memory use.
        if len(self.observations) > 30:
            self.observations = self.observations[-30:]

    def is_active(self, monotonic_now: float, max_age_s: float = STALE_AGE_S) -> bool:
        return 0 <= self.age_s(monotonic_now) <= max_age_s


@dataclass
class ConsensusResult:
    """Aggregated time result across all active stations."""

    utc: datetime | None
    uncertainty_s: float
    trust_level: TrustLevel
    n_sources: int
    contributing_freqs_mhz: list[float]
    outlier_freqs_mhz: list[float]
    median_age_s: float
    notes: str = ""

    def format_display(self) -> str:
        if self.utc is None:
            return f"TIME UNAVAILABLE  trust={self.trust_level.value}  {self.notes}"
        utc_str = self.utc.strftime("%Y-%m-%d %H:%M:%S")
        return (
            f"UTC {utc_str}  ±{self.uncertainty_s:.0f}s  "
            f"N={self.n_sources}  trust={self.trust_level.value}  "
            f"age={self.median_age_s:.0f}s"
        )


@dataclass(frozen=True)
class SubSecondEstimate:
    """UTC estimate built from receive timestamps and station latency phases."""

    utc: datetime
    precision_ms: float
    station_count: int


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _empty_consensus_result() -> "ConsensusResult":
    return ConsensusResult(
        utc=None,
        uncertainty_s=float("inf"),
        trust_level=TrustLevel.STALE,
        n_sources=0,
        contributing_freqs_mhz=[],
        outlier_freqs_mhz=[],
        median_age_s=float("inf"),
        notes="no active sources",
    )


def _collect_estimates(
    active: list["StationTrack"], monotonic_now: float
) -> list[tuple["StationTrack", datetime]]:
    estimates: list[tuple[StationTrack, datetime]] = []
    for t in active:
        est = t.estimated_utc_now(monotonic_now)
        if est is not None:
            estimates.append((t, est))
    return estimates


def _is_fresher_track(track: "StationTrack", previous: "StationTrack | None") -> bool:
    return previous is None or (
        track.last is not None
        and (
            previous.last is None
            or track.last.reception_monotonic >= previous.last.reception_monotonic
        )
    )


def _latest_by_receiver(track: "StationTrack") -> dict[str | None, float]:
    """The latest reception of ``track`` by each receiver that heard it."""
    latest: dict[str | None, float] = {}
    for obs in track.observations:  # in reception order: the latest comes last
        latest[obs.receiver] = obs.reception_monotonic
    return latest


def _distinct_source_tracks(
    tracks: list["StationTrack"], monotonic_now: float, max_age_s: float = STALE_AGE_S
) -> list["StationTrack"]:
    """Conservatively give one vote per channel of each receiver and then per known PI.

    Several frequencies can carry one programme clock, or capture the same
    transmitter at adjacent tunings. Different PIs are not proof of independent
    clocks, but repeats of one PI must never inflate confidence. Unknown PIs
    remain separate diagnostic sources; they do not qualify for elevated trust.
    A channel changing PI, including an unconfirmed/confirmed transition,
    contributes only its freshest observation, without favouring known PI.
    That holds per receiver: receivers in different places may hear different
    transmitters on one channel, and each keeps what it heard last. A
    receiver votes only with its own receptions within ``max_age_s`` of
    ``monotonic_now``: another receiver keeping a shared track active must not
    revive an expired vote. With one receiver this is one vote per channel.
    """
    by_channel: dict[tuple[str | None, int], tuple[StationTrack, float]] = {}
    for track in tracks:
        channel_hz = round(track.freq_hz / 100_000) * 100_000
        # A track without observations has no receiver and never votes.
        for receiver, heard in _latest_by_receiver(track).items():
            if not 0 <= monotonic_now - heard <= max_age_s:
                continue
            previous = by_channel.get((receiver, channel_hz))
            if previous is None or heard >= previous[1]:
                by_channel[(receiver, channel_hz)] = (track, heard)

    # A track that several receivers kept counts once.
    kept = list({id(track): track for track, _ in by_channel.values()}.values())
    selected: dict[tuple[str, int | float], StationTrack] = {}
    for track in kept:
        key = ("pi", track.pi) if track.pi is not None else ("frequency", track.freq_hz)
        if _is_fresher_track(track, selected.get(key)):
            selected[key] = track
    return list(selected.values())


def _median_float(values: list[float]) -> float:
    sorted_values = sorted(values)
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n % 2 == 1:
        return sorted_values[n // 2]
    return (sorted_values[n // 2 - 1] + sorted_values[n // 2]) / 2


def _median_and_mad(epochs: list[float]) -> tuple[float, float]:
    """Return (median, median-absolute-deviation) of a list of epochs in seconds."""
    if not epochs:
        return 0.0, 0.0
    median_epoch = _median_float(epochs)
    deviations = [abs(e - median_epoch) for e in epochs]
    return median_epoch, _median_float(deviations)


def _median_int(values: list[int]) -> int:
    sorted_values = sorted(values)
    n = len(sorted_values)
    if n % 2:
        return sorted_values[n // 2]
    return (sorted_values[n // 2 - 1] + sorted_values[n // 2]) // 2


_HALF_MINUTE_NS = MINUTE_NS // 2


def _wrap_signed_minute_ns(phase_ns: int) -> int:
    """Map a modulo-minute phase into ``(-30 s, +30 s]``."""
    wrapped = (phase_ns + _HALF_MINUTE_NS) % MINUTE_NS - _HALF_MINUTE_NS
    return _HALF_MINUTE_NS if wrapped == -_HALF_MINUTE_NS else wrapped


def _circular_median_minute_ns(phases: list[int]) -> int:
    """Return the circular median of modulo-minute phases in ``[0, MINUTE_NS)``."""
    best_ref = min(
        phases,
        key=lambda ref: (
            sum(abs(_wrap_signed_minute_ns(p - ref)) for p in phases),
            abs(_wrap_signed_minute_ns(ref)),
            ref,
        ),
    )
    unwrapped = [_wrap_signed_minute_ns(p - best_ref) for p in phases]
    return (best_ref + _median_int(unwrapped)) % MINUTE_NS


def _datetime_to_epoch_ns(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = dt.astimezone(UTC) - _UNIX_EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _epoch_ns_to_datetime(epoch_ns: int) -> datetime:
    seconds, nanoseconds = divmod(epoch_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanoseconds // 1000)


def _minute_phase_ns(rx_monotonic_ns: int, declared_monotonic_ns: int) -> int:
    return (rx_monotonic_ns - declared_monotonic_ns) % MINUTE_NS


def _observation_phase_ns(
    obs: "StationObservation",
    monotonic_now_ns: int,
    wall_now_epoch_ns: int,
) -> int | None:
    if obs.rx_monotonic_ns is None:
        return None
    declared_epoch_ns = _datetime_to_epoch_ns(obs.ct_utc)
    if obs.received_wall_utc is None:
        declared_monotonic_ns = monotonic_now_ns + declared_epoch_ns - wall_now_epoch_ns
    else:
        declared_monotonic_ns = (
            obs.rx_monotonic_ns + declared_epoch_ns - _datetime_to_epoch_ns(obs.received_wall_utc)
        )
    return _minute_phase_ns(obs.rx_monotonic_ns, declared_monotonic_ns)


def _apply_tx_latency(track: "StationTrack", tx_latency_ns: int) -> None:
    track.tx_latency_ns = tx_latency_ns
    for obs in track.observations:
        obs.tx_latency_ns = tx_latency_ns
        if obs.clock_time is not None:
            obs.clock_time = replace(obs.clock_time, tx_latency_ns=tx_latency_ns)


def _median_age_of_contributors(
    estimates: list[tuple["StationTrack", datetime]],
    epochs: list[float],
    median_epoch: float,
    monotonic_now: float,
) -> float:
    ages = [
        t.age_s(monotonic_now)
        for (t, _), epoch in zip(estimates, epochs, strict=True)
        if abs(epoch - median_epoch) <= OUTLIER_THRESHOLD_S
    ]
    return sorted(ages)[len(ages) // 2] if ages else float("inf")


def _consensus_notes(mad: float, n_contrib: int) -> str:
    if n_contrib > 1:
        return f"MAD={mad:.1f}s"
    if n_contrib == 1:
        return "single-source"
    return "outlier-only"


class TimeConsensus:
    """Aggregate a watchlist, conservatively assigning one vote to each known PI.

    Tracks remain separate by frequency for diagnostics. Repeated PI values
    cannot increase confidence, and unconfirmed PIs cannot raise trust above
    LOW by themselves. Distinct PIs still do not prove independent clocks.
    """

    def __init__(
        self,
        mission_precision_s: float = 60.0,
        local_osc_ppm: float = DEFAULT_LOCAL_OSC_PPM,
        stale_age_s: float = STALE_AGE_S,
    ):
        self.tracks: dict[tuple[float, int | None], StationTrack] = {}
        self.mission_precision_s = mission_precision_s
        self.local_osc_ppm = local_osc_ppm
        self.stale_age_s = stale_age_s

    def _key(self, freq_hz: float, pi: int | None) -> tuple[float, int | None]:
        # Round frequency to the nearest 100 kHz so minor tuner drift
        # doesn't split observations of the same station across keys.
        return (round(freq_hz / 100_000) * 100_000, pi)

    def record(self, obs: StationObservation) -> StationTrack:
        if obs.received_wall_utc is None:
            obs.received_wall_utc = datetime.now(UTC)
        key = self._key(obs.freq_hz, obs.pi)
        track = self.tracks.get(key)
        if track is None:
            track = StationTrack(freq_hz=obs.freq_hz, pi=obs.pi)
            self.tracks[key] = track
        track.add_observation(obs)
        if track.fingerprint_baseline is None:
            track.fingerprint_baseline = obs.fingerprint
        return track

    def sub_second_consensus(
        self,
        monotonic_now_ns: int | None = None,
        wall_now_utc: datetime | None = None,
    ) -> SubSecondEstimate | None:
        """Return a sub-second estimate when enough stations have RX timestamps.

        This path is intentionally parallel to :meth:`consensus`: it learns a
        per-station Group 4A transmit phase from timestamped observations and
        only contributes active, distinct confirmed PIs whose phase has at
        least three samples. It returns the median of the latest calibrated
        reception boundaries, not a continuously advancing holdover clock.
        Phase calibration uses the host wall clock; agreement in this result
        is not an independent measurement of absolute UTC accuracy.
        """
        if monotonic_now_ns is None:
            monotonic_now_ns = time.monotonic_ns()
        wall_now_epoch_ns = (
            time.time_ns() if wall_now_utc is None else _datetime_to_epoch_ns(wall_now_utc)
        )

        self._update_station_latencies(monotonic_now_ns, wall_now_epoch_ns)
        station_estimates = self._sub_second_station_estimates(monotonic_now_ns, wall_now_epoch_ns)
        if len(station_estimates) < 2:
            return None

        median_epoch_ns = _median_int(station_estimates)
        deviations = [abs(epoch_ns - median_epoch_ns) for epoch_ns in station_estimates]
        precision_ms = float(_median_int(deviations) / 1_000_000.0)
        return SubSecondEstimate(
            utc=_epoch_ns_to_datetime(median_epoch_ns),
            precision_ms=precision_ms,
            station_count=len(station_estimates),
        )

    def _update_station_latencies(
        self,
        monotonic_now_ns: int,
        wall_now_epoch_ns: int,
    ) -> None:
        for track in self.tracks.values():
            phases: list[int] = []
            for obs in track.observations:
                phase = _observation_phase_ns(obs, monotonic_now_ns, wall_now_epoch_ns)
                if phase is not None:
                    phases.append(phase)
            if len(phases) >= 3:
                _apply_tx_latency(track, _circular_median_minute_ns(phases))

    def _sub_second_station_estimates(
        self,
        monotonic_now_ns: int,
        wall_now_epoch_ns: int,
    ) -> list[int]:
        station_estimates: list[int] = []
        monotonic_now = monotonic_now_ns / 1_000_000_000
        tracks = _distinct_source_tracks(
            self.active_tracks(monotonic_now), monotonic_now, self.stale_age_s
        )
        for track in tracks:
            if track.pi is None:
                continue
            if track.tx_latency_ns is None:
                continue
            obs = next(
                (
                    candidate
                    for candidate in reversed(track.observations)
                    if candidate.rx_monotonic_ns is not None
                ),
                None,
            )
            if obs is None:
                continue
            age_s = (monotonic_now_ns - obs.rx_monotonic_ns) / 1_000_000_000
            if not 0 <= age_s <= self.stale_age_s:
                continue
            rx_wall_epoch_ns = wall_now_epoch_ns + (obs.rx_monotonic_ns - monotonic_now_ns)
            station_estimates.append(rx_wall_epoch_ns - _wrap_signed_minute_ns(track.tx_latency_ns))
        return station_estimates

    def active_tracks(self, monotonic_now: float) -> list[StationTrack]:
        return [
            t
            for t in self.tracks.values()
            if t.is_active(monotonic_now, max_age_s=self.stale_age_s)
        ]

    def consensus(self, monotonic_now: float | None = None) -> ConsensusResult:
        if monotonic_now is None:
            monotonic_now = time.monotonic()
        for track in self.tracks.values():
            track.consensus_status = None
        active = _distinct_source_tracks(
            self.active_tracks(monotonic_now), monotonic_now, self.stale_age_s
        )
        if not active:
            return _empty_consensus_result()

        estimates = _collect_estimates(active, monotonic_now)
        if not estimates:
            return _empty_consensus_result()

        epochs = [(e - _UNIX_EPOCH).total_seconds() for _, e in estimates]
        median_epoch, mad = _median_and_mad(epochs)
        median_utc = _UNIX_EPOCH + timedelta(seconds=median_epoch)

        contributing, outliers = self._classify_tracks(estimates, epochs, median_epoch)

        median_age = _median_age_of_contributors(estimates, epochs, median_epoch, monotonic_now)

        uncertainty = max(mad / 2.0, median_age * self.local_osc_ppm * 1e-6, 1.0)
        n_confirmed = sum(
            track.pi is not None and abs(epoch - median_epoch) <= OUTLIER_THRESHOLD_S
            for (track, _), epoch in zip(estimates, epochs, strict=True)
        )
        trust = self._trust_level(len(contributing), median_age, uncertainty, n_confirmed)

        return ConsensusResult(
            # A median that no source supports, such as the midpoint of two
            # equal camps an hour apart, is not a time anyone broadcast.
            utc=median_utc if contributing else None,
            uncertainty_s=uncertainty,
            trust_level=trust,
            n_sources=len(contributing),
            contributing_freqs_mhz=sorted(contributing),
            outlier_freqs_mhz=sorted(outliers),
            median_age_s=median_age,
            notes=_consensus_notes(mad, len(contributing)),
        )

    def _classify_tracks(
        self,
        estimates: list[tuple[StationTrack, datetime]],
        epochs: list[float],
        median_epoch: float,
    ) -> tuple[list[float], list[float]]:
        contributing: list[float] = []
        outliers: list[float] = []
        for (t, _), epoch in zip(estimates, epochs, strict=True):
            if abs(epoch - median_epoch) > OUTLIER_THRESHOLD_S:
                t.consecutive_outliers += 1
                t.trust_score = max(0.0, t.trust_score - OUTLIER_PENALTY)
                t.consensus_status = "outlier"
                outliers.append(t.latest_freq_hz / 1e6)
            else:
                t.consecutive_outliers = 0
                t.trust_score = min(1.0, t.trust_score + AGREEMENT_BONUS)
                t.consensus_status = "contributing"
                contributing.append(t.latest_freq_hz / 1e6)
        return contributing, outliers

    def _trust_level(
        self,
        n_contrib: int,
        median_age: float,
        uncertainty: float,
        n_confirmed: int | None = None,
    ) -> TrustLevel:
        confirmed = n_contrib if n_confirmed is None else n_confirmed
        if confirmed >= 3 and median_age < 120 and uncertainty < 30:
            return TrustLevel.HIGH
        if confirmed >= 2 and median_age < 180:
            return TrustLevel.MEDIUM
        if median_age < self.mission_precision_s:
            return TrustLevel.LOW
        return TrustLevel.STALE

    def summary(self, monotonic_now: float | None = None) -> str:
        """Tabular summary of every known station, sorted by trust score."""
        header = f"  {'STATION':<20} {'OBS':<5} {'TRUST':<7} {'OUTL':<5} {'AGE':<10} {'EST UTC'}"
        lines = [header]
        if monotonic_now is None:
            monotonic_now = time.monotonic()
        mono_now = monotonic_now
        for t in sorted(self.tracks.values(), key=lambda x: -x.trust_score):
            est = t.estimated_utc_now(mono_now)
            est_str = est.strftime("%H:%M:%S") if est else "—"
            age = t.age_s(mono_now)
            age_str = f"{age:.0f}s" if age < 600 else f"{age / 60:.1f}m"
            lines.append(
                f"  {t.label:<20} {len(t.observations):<5} "
                f"{t.trust_score:<7.2f} {t.consecutive_outliers:<5} "
                f"{age_str:<10} {est_str}"
            )
        return "\n".join(lines)
