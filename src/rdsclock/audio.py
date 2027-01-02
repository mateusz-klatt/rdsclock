"""FM audio playback helpers — live RTL-SDR or recorded IQ.

This module is intentionally **separate** from the decoder pipeline:
``decoder`` cares about RDS payload bits, while ``audio`` produces
listenable mono audio. The two paths can run side by side on the
same IQ stream (audio for the operator, RDS for time sync).

The ``sounddevice`` dependency is optional and only imported when an
audio sink is needed; the rest of the package works without it.
"""

import math

import numpy as np
from scipy.signal import firwin, lfilter, resample_poly
from scipy.special import i0

from .rtl_tcp import RtlTcpClient

DEFAULT_AUDIO_RATE = 48_000
DEFAULT_LIVE_FS = 1_200_000  # 1.2 MS/s → decimation x25 to 48 kHz
DEFAULT_AUDIO_CUTOFF = 16_000  # mono FM upper edge (~15 kHz audio + margin)
DEFAULT_FM_DEVIATION_HZ = 75_000.0  # broadcast WFM peak deviation
_RESAMPLE_HALF_WIDTH = 8  # 16-tap Kaiser-windowed sinc interpolator
_RESAMPLE_KAISER_BETA = 5.0
_RESAMPLE_KAISER_NORM = float(i0(_RESAMPLE_KAISER_BETA))


def _validate_positive_int(name: str, value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float, np.integer, np.floating))
        or not math.isfinite(float(value))
        or float(value) <= 0
        or int(value) != value
    ):
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _validate_positive_finite(name: str, value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float, np.number))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def fm_demod(iq: np.ndarray) -> np.ndarray:
    """FM demodulation by instantaneous-phase differentiation."""
    if len(iq) < 2:
        return np.zeros(0, dtype=np.float32)
    z = iq[1:] * np.conj(iq[:-1])
    return np.angle(z).astype(np.float32)


def design_audio_filter(
    fs_in: int,
    fs_out: int = DEFAULT_AUDIO_RATE,
    cutoff_hz: float = DEFAULT_AUDIO_CUTOFF,
    numtaps: int = 129,
) -> tuple[np.ndarray, int]:
    """Design the mono-audio LPF used during decimation from ``fs_in`` to ``fs_out``.

    Returns ``(taps, decimation_factor)``. Integer SDR/audio ratios return the
    real decimation factor; rational ratios return ``1`` so callers can apply
    resampling after the same low-pass stage. The cutoff is capped below both
    the input and output Nyquist limits to prevent aliasing.
    """
    fs_in = _validate_positive_int("fs_in", fs_in)
    fs_out = _validate_positive_int("fs_out", fs_out)
    cutoff = _validate_positive_finite("cutoff_hz", cutoff_hz)
    numtaps = _validate_positive_int("numtaps", numtaps)

    decim = fs_in // fs_out if fs_in % fs_out == 0 else 1
    effective_cutoff = min(cutoff, 0.45 * min(fs_in, fs_out))
    nyq = fs_in / 2.0
    taps = firwin(numtaps=numtaps, cutoff=effective_cutoff / nyq).astype(np.float32)
    return taps, decim


def fm_audio_from_iq(
    iq: np.ndarray,
    fs_in: int,
    fs_out: int = DEFAULT_AUDIO_RATE,
    cutoff_hz: float = DEFAULT_AUDIO_CUTOFF,
    normalise: bool = True,
) -> np.ndarray:
    """Convert an IQ buffer into a mono audio float32 buffer at ``fs_out``.

    Steps: FM phase demodulation → LPF (cutoff = ``cutoff_hz``) → rate
    conversion to ``fs_out`` → optional peak normalisation to ±0.5 to avoid
    clipping. Integer SDR/audio ratios use the fast FIR decimation path;
    rational ratios use polyphase resampling after the same LPF stage.
    """
    taps, decim = design_audio_filter(fs_in, fs_out, cutoff_hz=cutoff_hz)
    if len(iq) < 2:
        return np.zeros(0, dtype=np.float32)
    fm = fm_demod(iq)
    audio = lfilter(taps, 1.0, fm)
    if fs_in % fs_out == 0:
        audio = audio[::decim]
    else:
        g = math.gcd(int(fs_in), int(fs_out))
        audio = resample_poly(audio, int(fs_out) // g, int(fs_in) // g)
    if normalise and audio.size > 0:
        peak = float(np.max(np.abs(audio)) + 1e-6)
        audio = (audio / peak) * 0.5
    return audio.astype(np.float32)


class _LiveAudioProcessor:
    """Stateful streaming FM demodulator, LPF, and rate converter for live IQ chunks.

    Maintains the previous IQ sample, zero-initialized FIR delay line, and exact
    integer/rational resampling phase across chunk boundaries so continuous
    streaming introduces neither startup pops nor boundary phase slips. Scales
    by fixed broadcast FM peak deviation (±75 kHz) instead of per-chunk peak
    normalization so silence and quiet passages are not pumped up.
    """

    def __init__(
        self,
        fs_in: int,
        fs_out: int = DEFAULT_AUDIO_RATE,
        cutoff_hz: float = DEFAULT_AUDIO_CUTOFF,
        numtaps: int = 129,
    ) -> None:
        self.taps, self.decim = design_audio_filter(
            fs_in, fs_out, cutoff_hz=cutoff_hz, numtaps=numtaps
        )
        self.fs_in = int(fs_in)
        self.fs_out = int(fs_out)
        self.integer_decim = self.fs_in % self.fs_out == 0
        self._zi = np.zeros(len(self.taps) - 1, dtype=np.float32)
        self._prev_iq: np.ndarray | None = None
        self._nominal_peak = min(math.pi, 2.0 * math.pi * DEFAULT_FM_DEVIATION_HZ / self.fs_in)
        self._decim_phase = 0
        if not self.integer_decim:
            g = math.gcd(self.fs_in, self.fs_out)
            self._up = self.fs_out // g
            self._down = self.fs_in // g
            self._half_width = _RESAMPLE_HALF_WIDTH
            self._buf = np.zeros(self._half_width - 1, dtype=np.float32)
            self._q = self._half_width - 1
            self._r = 0
            self._offsets = np.arange(-self._half_width + 1, self._half_width + 1, dtype=np.int64)

    def _resample_rational(self, filtered: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self._buf, filtered))
        half = self._half_width
        max_q = len(buf) - 1 - half
        if self._q > max_q:
            self._buf = buf
            return np.zeros(0, dtype=np.float32)

        up, down = self._up, self._down
        avail_num = (max_q - self._q) * up + (up - 1 - self._r)
        n_out = avail_num // down + 1

        j = np.arange(n_out, dtype=np.int64)
        pos_num = self._r + j * down
        q_rel = self._q + (pos_num // up)
        frac = (pos_num % up) / up

        d = self._offsets[None, :] - frac[:, None]
        ratio = np.clip(d / half, -1.0, 1.0)
        window = i0(_RESAMPLE_KAISER_BETA * np.sqrt(1.0 - ratio * ratio)) / _RESAMPLE_KAISER_NORM
        kernel = np.sinc(d) * window
        kernel /= np.sum(kernel, axis=1, keepdims=True)

        samples = buf[q_rel[:, None] + self._offsets[None, :]]
        out = np.einsum("ij,ij->i", samples, kernel)

        next_num = self._r + n_out * down
        self._q += int(next_num // up)
        self._r = int(next_num % up)

        drop = min(max(0, self._q - half + 1), len(buf))
        self._buf = buf[drop:]
        self._q -= drop
        return out.astype(np.float32)

    def process(self, iq: np.ndarray) -> np.ndarray:
        """Process one incoming IQ chunk into scaled float32 mono audio."""
        iq_arr = np.asarray(iq, dtype=np.complex64)
        if iq_arr.size == 0:
            return np.zeros(0, dtype=np.float32)
        if self._prev_iq is None:
            self._prev_iq = iq_arr[-1:].copy()
            if iq_arr.size < 2:
                return np.zeros(0, dtype=np.float32)
            fm = fm_demod(iq_arr)
        else:
            joined = np.concatenate((self._prev_iq, iq_arr))
            self._prev_iq = iq_arr[-1:].copy()
            fm = fm_demod(joined)

        filtered, self._zi = lfilter(self.taps, 1.0, fm, zi=self._zi)
        filtered = filtered.astype(np.float32, copy=False)
        if self.integer_decim:
            audio = filtered[self._decim_phase :: self.decim]
            self._decim_phase = (self._decim_phase - len(filtered)) % self.decim
        else:
            audio = self._resample_rational(filtered)

        if audio.size == 0:
            return np.zeros(0, dtype=np.float32)
        scaled = np.clip((audio / self._nominal_peak) * 0.5, -1.0, 1.0)
        return scaled.astype(np.float32, copy=False)


def play_iq_live(
    freq_mhz: float,
    host: str = "localhost",
    port: int = 1234,
    fs_sdr: int = DEFAULT_LIVE_FS,
    fs_audio: int = DEFAULT_AUDIO_RATE,
    chunk_samples: int | None = None,
    gain_db: float | None = None,
) -> None:
    """Stream live FM audio from an RTL-SDR via rtl_tcp.

    Press Ctrl+C to stop. Requires ``sounddevice``.
    """
    try:
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError(
            "live FM playback requires the optional 'sounddevice' dependency; "
            "install with: pip install 'rdsclock[audio]'"
        ) from exc

    freq_mhz = _validate_positive_finite("freq_mhz", freq_mhz)
    processor = _LiveAudioProcessor(fs_in=fs_sdr, fs_out=fs_audio)
    if chunk_samples is None:
        chunk_samples = max(2, processor.fs_in // 10)  # 100 ms per block
    else:
        chunk_samples = _validate_positive_int("chunk_samples", chunk_samples)

    print(f"Connecting to rtl_tcp {host}:{port}…")
    with RtlTcpClient(host=host, port=port) as client:
        info = client.info
        print(f"  Tuner: {info.tuner_type}, gain count: {info.gain_count}")
        client.configure_fm(processor.fs_in, gain_db=gain_db)
        if gain_db is None:
            print("  Gain: AGC")
        else:
            print(f"  Gain: manual {gain_db} dB")
        client.set_frequency(round(freq_mhz * 1e6))
        # Drain stale buffered IQ after retuning before audio starts.
        client.capture_fresh(chunk_samples / processor.fs_in, processor.fs_in, settle_s=0.2)
        print(
            f"Playing FM {freq_mhz} MHz @ {processor.fs_in / 1e6:.2f} MS/s "
            f"→ audio {processor.fs_out} Hz (Ctrl+C to stop)…"
        )

        with sd.OutputStream(samplerate=processor.fs_out, channels=1, dtype="float32") as stream:
            try:
                while True:
                    iq = client.read_iq(chunk_samples, settle_s=0.0)
                    audio = processor.process(iq)
                    if audio.size > 0:
                        stream.write(audio)
            except KeyboardInterrupt:
                print("\nInterrupted by operator (Ctrl+C).")


def play_iq_file(
    path: str,
    fs_in: int = 250_000,
    fs_audio: int = DEFAULT_AUDIO_RATE,
) -> None:
    """Play back a previously captured ``.iq`` file as mono FM audio.

    Autodetects the on-disk format (``uint8`` rtl_sdr vs ``complex64``)
    using the same heuristic as :func:`rdsclock.decoder.decode_file`.
    """
    try:
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError(
            "audio playback requires the optional 'sounddevice' dependency; "
            "install with: pip install 'rdsclock[audio]'"
        ) from exc

    from . import dsp

    iq = dsp.read_iq_complex64(path)
    if len(iq) == 0 or np.max(np.abs(iq[:1000])) > 100:
        iq = dsp.read_iq_u8(path)

    audio = fm_audio_from_iq(iq, fs_in=fs_in, fs_out=fs_audio)
    if audio.size == 0:
        raise RuntimeError(f"IQ file '{path}' contains too few samples to play")
    duration_s = len(audio) / fs_audio
    print(f"Playing {path}: {duration_s:.1f}s of audio @ {fs_audio} Hz (Ctrl+C to stop)…")
    try:
        sd.play(audio, samplerate=fs_audio, blocking=True)
    except KeyboardInterrupt:
        sd.stop()
        print("\nInterrupted by operator (Ctrl+C).")
