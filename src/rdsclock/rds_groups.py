"""Parser and encoder for RDS groups (PS, RT, Clock-Time).

Each group is 8 bytes = four 16-bit words (block A, B, C, D).

    Block A — PI code (Programme Identification)
    Block B — header (4-bit group type, 1-bit version, 1-bit TP,
                       5-bit PTY, 5 type-specific bits)
    Block C/D — payload depending on group type

Supported types:
    0A / 0B  — Programme Service name (PS), 8 chars in 4 segments
    2A / 2B  — RadioText (RT), up to 64 chars
    4A       — Clock-Time
"""

from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime

from .rds_blocks import group_bytes_to_words, group_words_to_bytes
from .rds_clock import ClockTime, decode_clock_time, encode_clock_time

PS_LEN = 8
RT_LEN = 64
PI_CONFIRMATION_THRESHOLD = 3


@dataclass
class _StationPayload:
    """Fields assembled only from groups carrying the same PI."""

    pty: int | None = None
    ps_chars: list[str] = field(default_factory=lambda: [" "] * PS_LEN)
    _ps_candidate: list[str] = field(default_factory=lambda: [" "] * PS_LEN)
    _ps_segments_seen: int = 0
    _ps_history: deque[str] = field(default_factory=lambda: deque(maxlen=4))
    _ps_stable_count: int = 0
    rt_chars: list[str] = field(default_factory=lambda: [" "] * RT_LEN)
    rt_ab_flag: int | None = None
    rt_version: int | None = None
    clock_times: list[ClockTime] = field(default_factory=list)
    group_counts: dict[str, int] = field(default_factory=dict)


_PAYLOAD_FIELDS = tuple(f.name for f in fields(_StationPayload))


@dataclass
class StationInfo:
    """Fields of the dominant PI, with PI counts retained for the whole capture.

    Until a PI has three observations, ``pi`` remains ``None`` but the
    leading PI's provisional payload is available. PS, RT, Clock-Time and
    ``group_counts`` always belong to that one PI; they never combine stations.
    """

    _pi_counts: Counter[int] = field(default_factory=Counter, init=False, repr=False)
    first_pi: int | None = field(default=None, init=False)
    pi: int | None = field(default=None, repr=False)
    pty: int | None = None
    ps_chars: list[str] = field(default_factory=lambda: [" "] * PS_LEN)
    _ps_candidate: list[str] = field(default_factory=lambda: [" "] * PS_LEN)
    _ps_segments_seen: int = 0
    _ps_history: deque[str] = field(default_factory=lambda: deque(maxlen=4))
    _ps_stable_count: int = 0
    rt_chars: list[str] = field(default_factory=lambda: [" "] * RT_LEN)
    rt_ab_flag: int | None = None
    rt_version: int | None = None
    clock_times: list[ClockTime] = field(default_factory=list)
    group_counts: dict[str, int] = field(default_factory=dict)
    _station_payloads: dict[int, _StationPayload] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    @property
    def ps_name(self) -> str:
        """Validated Programme Service name.

        Dynamic-PS stations often scroll text through the PS field. This value
        remains empty until the same complete 8-character frame has been seen
        in two consecutive PS completion cycles, then exposes the validated
        frame with the historical right-padding stripped.
        """
        return "".join(self.ps_chars).rstrip()

    @property
    def validated_ps_name(self) -> str:
        """Alias for :attr:`ps_name`, explicit about the validation semantics."""
        return self.ps_name

    @property
    def latest_ps_candidate(self) -> str:
        """Most recently received complete 8-character PS frame, without validation."""
        return self._ps_history[-1] if self._ps_history else ""

    @property
    def rt_text(self) -> str:
        text = "".join(self.rt_chars)
        # RadioText may terminate with 0x0D (carriage return) = end-of-text
        cr = text.find("\r")
        if cr >= 0:
            text = text[:cr]
        return text.rstrip()

    @property
    def latest_clock(self) -> ClockTime | None:
        return self.clock_times[-1] if self.clock_times else None


def _station_info_get_pi(info: StationInfo) -> int | None:
    if not info._pi_counts:
        return None
    most_common, count = info._pi_counts.most_common(1)[0]
    return most_common if count >= PI_CONFIRMATION_THRESHOLD else None


def _station_info_set_pi(info: StationInfo, value: int | None) -> None:
    info._pi_counts.clear()
    info.first_pi = value
    if value is not None:
        info._pi_counts[value] = PI_CONFIRMATION_THRESHOLD
    if hasattr(info, "_station_payloads"):
        # Explicitly changing/resetting identity must not relabel old payloads.
        info._station_payloads.clear()
        empty = _StationPayload()
        for name in _PAYLOAD_FIELDS:
            setattr(info, name, getattr(empty, name))


StationInfo.pi = property(_station_info_get_pi, _station_info_set_pi)  # type: ignore[assignment]


def _safe_char(byte: int) -> str:
    """Decode a single RDS character byte.

    RDS uses an extended character table; for an MVP decoder we accept
    printable ASCII 0x20..0x7E plus 0x0D (RadioText end marker).
    """
    if byte == 0x0D:
        return "\r"
    if 0x20 <= byte < 0x7F:
        return chr(byte)
    return " "


def _update_ps(b: int, d: int, info: _StationPayload) -> None:
    seg = b & 0x3  # 2-bit segment address (0..3)
    bit = 1 << seg
    if not info._ps_segments_seen & bit:
        info._ps_candidate[seg * 2] = _safe_char((d >> 8) & 0xFF)
        info._ps_candidate[seg * 2 + 1] = _safe_char(d & 0xFF)
        info._ps_segments_seen |= bit
    if info._ps_segments_seen != 0b1111:
        return
    candidate = "".join(info._ps_candidate)
    previous = info._ps_history[-1] if info._ps_history else None
    info._ps_history.append(candidate)
    if candidate == previous:
        info._ps_stable_count += 1
    else:
        info._ps_stable_count = 1
    if info._ps_stable_count >= 2:
        info.ps_chars[:] = list(candidate)
    info._ps_candidate = [" "] * PS_LEN
    info._ps_segments_seen = 0


def _update_rt(b: int, c: int, d: int, version: int, info: _StationPayload) -> None:
    ab_flag = (b >> 4) & 0x1
    if (info.rt_ab_flag is not None and info.rt_ab_flag != ab_flag) or (
        info.rt_version is not None and info.rt_version != version
    ):
        info.rt_chars = [" "] * RT_LEN
    info.rt_ab_flag = ab_flag
    info.rt_version = version
    addr = b & 0xF
    if version == 0:
        # Group 2A: 4 RT chars in C + D
        info.rt_chars[addr * 4] = _safe_char((c >> 8) & 0xFF)
        info.rt_chars[addr * 4 + 1] = _safe_char(c & 0xFF)
        info.rt_chars[addr * 4 + 2] = _safe_char((d >> 8) & 0xFF)
        info.rt_chars[addr * 4 + 3] = _safe_char(d & 0xFF)
    else:
        # Group 2B: 2 RT chars in D
        info.rt_chars[addr * 2] = _safe_char((d >> 8) & 0xFF)
        info.rt_chars[addr * 2 + 1] = _safe_char(d & 0xFF)


def _update_clock(
    b: int, c: int, d: int, rx_monotonic_ns: int | None, info: _StationPayload
) -> None:
    # The two MSBs of MJD live in block B[1:0] — pass the FULL block B.
    ct = decode_clock_time(b, c, d, rx_monotonic_ns=rx_monotonic_ns)
    if ct is not None:
        info.clock_times.append(ct)


def parse_group(
    group_bytes: Sequence[int],
    info: StationInfo,
    rx_monotonic_ns: int | None = None,
) -> StationInfo:
    """Interpret one RDS group and update ``info`` in place. Returns the same
    ``info`` to enable chaining."""
    a, b, c, d = group_bytes_to_words(group_bytes)

    if info.first_pi is None:
        info.first_pi = a
    if not info._station_payloads:
        # Preserve explicitly seeded StationInfo payloads for their original PI.
        info._station_payloads[info.first_pi] = _StationPayload(
            **{name: getattr(info, name) for name in _PAYLOAD_FIELDS}
        )
    payload = info._station_payloads.get(a)
    if payload is None:
        payload = _StationPayload()
        info._station_payloads[a] = payload
    info._pi_counts[a] += 1
    group_type = (b >> 12) & 0xF
    version = (b >> 11) & 0x1  # bit selects group version A or B
    payload.pty = (b >> 5) & 0x1F if payload.pty is None else payload.pty

    label = f"{group_type}{'A' if version == 0 else 'B'}"
    payload.group_counts[label] = payload.group_counts.get(label, 0) + 1

    if group_type == 0:
        _update_ps(b, d, payload)
    elif group_type == 2:
        _update_rt(b, c, d, version, payload)
    elif group_type == 4 and version == 0:
        _update_clock(b, c, d, rx_monotonic_ns, payload)

    dominant_pi = info._pi_counts.most_common(1)[0][0]
    selected = info._station_payloads[dominant_pi]
    for name in _PAYLOAD_FIELDS:
        setattr(info, name, getattr(selected, name))

    return info


def parse_groups(
    groups: Iterable[Sequence[int]],
    rx_monotonic_ns_by_group: Sequence[int | None] | None = None,
) -> StationInfo:
    """Parse a sequence of groups, returning the accumulated ``StationInfo``."""
    info = StationInfo()
    if rx_monotonic_ns_by_group is None:
        for g in groups:
            parse_group(g, info)
    else:
        for g, rx_monotonic_ns in zip(groups, rx_monotonic_ns_by_group, strict=True):
            parse_group(g, info, rx_monotonic_ns=rx_monotonic_ns)
    return info


# ----------------------- ENCODERS (for synthetic IQ) -----------------------


def encode_group_4a(
    pi: int, clock_time_local: datetime, pty: int = 0, tp: bool = False
) -> bytearray:
    """Return an 8-byte Group 4A (Clock-Time) for the given PI and local time.

    Block B layout (16 bits): ``[15:12]=0100``, ``[11]=0`` (version A),
    ``[10]=TP``, ``[9:5]=PTY``, ``[4:2]=spare (0)``, ``[1:0]=MJD[16:15]``.
    """
    block_b_extra, c, d = encode_clock_time(clock_time_local)
    # Only bits [1:0] of block_b_extra are meaningful (MJD high); rest is spare.
    b = (
        ((4 & 0xF) << 12)
        | (0 << 11)  # version A
        | ((1 if tp else 0) << 10)  # TP
        | ((pty & 0x1F) << 5)
        | (0 << 2)  # 3 spare bits = 0
        | (block_b_extra & 0x3)  # MJD[16:15]
    )
    return group_words_to_bytes((pi & 0xFFFF, b & 0xFFFF, c & 0xFFFF, d & 0xFFFF))


def encode_group_0a(
    pi: int,
    ps_segment_index: int,
    ps_chars: str,
    pty: int = 0,
    tp: bool = False,
    ta: bool = False,
    ms: bool = True,
    di_bit: int = 0,
    af1: int = 0,
    af2: int = 0,
) -> bytearray:
    """Return an 8-byte Group 0A with a single PS segment (two characters).

    Args:
        ps_segment_index: 0..3
        ps_chars: exactly two single-byte characters (0x00..0xFF).
    """
    if not 0 <= ps_segment_index < 4:
        raise ValueError("ps_segment_index must be 0..3")
    if len(ps_chars) != 2:
        raise ValueError("ps_chars must be exactly 2 characters")
    if any(ord(ch) > 0xFF for ch in ps_chars):
        raise ValueError("ps_chars must contain only single-byte characters (0x00-0xFF)")

    b = (
        (0 << 12)
        | (0 << 11)  # version A
        | ((1 if tp else 0) << 10)
        | ((pty & 0x1F) << 5)
        | ((1 if ta else 0) << 4)
        | ((1 if ms else 0) << 3)
        | ((di_bit & 0x1) << 2)
        | (ps_segment_index & 0x3)
    )
    c = ((af1 & 0xFF) << 8) | (af2 & 0xFF)
    d = (ord(ps_chars[0]) << 8) | ord(ps_chars[1])
    return group_words_to_bytes((pi & 0xFFFF, b & 0xFFFF, c & 0xFFFF, d & 0xFFFF))


def encode_ps_groups(pi: int, ps_name: str, pty: int = 0) -> list[bytearray]:
    """Encode a full PS name (up to 8 chars) as four Group 0A frames
    (one per segment)."""
    name = ps_name.ljust(PS_LEN)[:PS_LEN]
    return [encode_group_0a(pi, seg, name[seg * 2 : seg * 2 + 2], pty=pty) for seg in range(4)]
