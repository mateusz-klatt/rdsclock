"""Tests for the audio module.

The numerical pieces (`fm_demod`, `design_audio_filter`, `fm_audio_from_iq`)
are pure-numpy and tested directly. `play_iq_live` and `play_iq_file` open
an audio device and are not exercised here — they are integration-only.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pytest

from rdsclock.audio import (
    DEFAULT_AUDIO_RATE,
    DEFAULT_LIVE_FS,
    _LiveAudioProcessor,
    design_audio_filter,
    fm_audio_from_iq,
    fm_demod,
    play_iq_file,
    play_iq_live,
)
from rdsclock.rtl_tcp import FreshCapture


def _make_fm_tone(
    fs_in: int, duration_s: float, f_audio: float = 3_000.0, deviation_hz: float = 50_000.0
) -> np.ndarray:
    n = np.arange(int(round(fs_in * duration_s)))
    t = n / fs_in
    phase = 2 * np.pi * np.cumsum(deviation_hz * np.sin(2 * np.pi * f_audio * t)) / fs_in
    return np.exp(1j * phase).astype(np.complex64)


class TestFmDemod:
    def test_constant_phase_yields_zero(self):
        iq = np.ones(256, dtype=np.complex64) * 0.5
        out = fm_demod(iq)
        assert len(out) == 255
        assert np.allclose(out, 0.0, atol=1e-5)

    def test_constant_frequency_yields_constant_phase_difference(self):
        fs = 250_000
        f0 = 10_000
        n = np.arange(2000)
        iq = np.exp(1j * 2 * np.pi * f0 * n / fs).astype(np.complex64)
        out = fm_demod(iq)
        expected = 2 * np.pi * f0 / fs
        assert np.allclose(out[10:-10], expected, atol=1e-4)

    @pytest.mark.parametrize("length", [0, 1])
    def test_empty_or_single_sample_returns_empty_float32(self, length):
        iq = np.ones(length, dtype=np.complex64)
        out = fm_demod(iq)
        assert out.dtype == np.float32
        assert out.size == 0


class TestDesignAudioFilter:
    def test_returns_integer_decimation(self):
        taps, decim = design_audio_filter(1_200_000, 48_000)
        assert decim == 25
        assert taps.dtype == np.float32
        assert len(taps) == 129  # default numtaps

    def test_non_integer_ratio_returns_filter_without_decimation(self):
        taps, decim = design_audio_filter(1_000_000, 48_000)
        assert decim == 1
        assert taps.dtype == np.float32

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"fs_in": 0},
            {"fs_in": -48_000},
            {"fs_in": True},
            {"fs_in": 48_000.5},
            {"fs_out": 0},
            {"fs_out": -48_000},
            {"fs_out": False},
            {"cutoff_hz": 0},
            {"cutoff_hz": -1_000},
            {"cutoff_hz": float("nan")},
            {"cutoff_hz": float("inf")},
            {"numtaps": 0},
            {"numtaps": -5},
        ],
    )
    def test_rejects_invalid_parameters(self, kwargs):
        params = {"fs_in": 240_000, "fs_out": 48_000, **kwargs}
        with pytest.raises(ValueError):
            design_audio_filter(**params)

    def test_caps_cutoff_below_output_and_input_nyquist(self):
        from scipy.signal import freqz

        # fs_in <= 2 * DEFAULT_AUDIO_CUTOFF used to crash firwin.
        taps_low_in, decim_low_in = design_audio_filter(32_000, 32_000)
        assert decim_low_in == 1
        assert np.all(np.isfinite(taps_low_in))

        # fs_out = 24 kHz has Nyquist 12 kHz < default 16 kHz cutoff:
        # cutoff must be capped below fs_out / 2 (0.45 * fs_out = 10.8 kHz),
        # unlike fs_out = 48 kHz where 16 kHz stays below Nyquist.
        taps_24k, decim_24k = design_audio_filter(1_200_000, 24_000, cutoff_hz=16_000)
        taps_48k, decim_48k = design_audio_filter(1_200_000, 48_000, cutoff_hz=16_000)
        assert (decim_24k, decim_48k) == (50, 25)
        _, resp_24k = freqz(taps_24k, worN=[10_800.0, 16_000.0], fs=1_200_000.0)
        _, resp_48k = freqz(taps_48k, worN=[10_800.0, 16_000.0], fs=1_200_000.0)
        assert abs(resp_24k[0]) < 0.65
        assert abs(resp_24k[1]) < 0.35
        assert abs(resp_48k[0]) > 0.75

        # End-to-end anti-aliasing: at 120 kS/s -> 24 kHz, a 14 kHz tone (> 12 kHz Nyquist)
        # is strongly attenuated instead of aliasing into the baseband.
        iq_high = _make_fm_tone(120_000, 0.1, f_audio=14_000.0, deviation_hz=20_000.0)
        iq_pass = _make_fm_tone(120_000, 0.1, f_audio=3_000.0, deviation_hz=20_000.0)
        out_high = fm_audio_from_iq(iq_high, fs_in=120_000, fs_out=24_000, normalise=False)
        out_pass = fm_audio_from_iq(iq_pass, fs_in=120_000, fs_out=24_000, normalise=False)
        assert np.sqrt(np.mean(out_high[200:] ** 2)) < 0.05 * np.sqrt(np.mean(out_pass[200:] ** 2))


class TestFmAudioFromIq:
    def test_output_rate_and_normalisation(self):
        fs_in = 1_200_000
        fs_out = 48_000
        iq = _make_fm_tone(fs_in, 0.5, f_audio=3_000.0, deviation_hz=50_000.0)

        audio = fm_audio_from_iq(iq, fs_in=fs_in, fs_out=fs_out)
        expected_len = (fs_in // 2) // 25  # input length / decimation
        # The FIR adds n-1 samples that fm_demod drops, so allow a small slack.
        assert abs(len(audio) - expected_len) <= 1
        # Normalisation pushes peak to 0.5.
        assert np.max(np.abs(audio)) == pytest.approx(0.5, rel=0.01)

    def test_rational_resampling_ratio_succeeds(self):
        fs_in = 250_000
        fs_out = 48_000
        n = np.arange(fs_in // 10)
        iq = np.exp(1j * 2 * np.pi * 1_000 * n / fs_in).astype(np.complex64)

        audio = fm_audio_from_iq(iq, fs_in=fs_in, fs_out=fs_out)

        expected_len = len(iq) * fs_out / fs_in
        assert abs(len(audio) - expected_len) <= 2
        assert audio.dtype == np.float32

    def test_skip_normalisation(self):
        fs_in = 1_200_000
        n = np.arange(fs_in // 2)
        iq = np.exp(1j * 2 * np.pi * 1_000 * n / fs_in).astype(np.complex64)
        audio_norm = fm_audio_from_iq(iq, fs_in=fs_in, normalise=True)
        audio_raw = fm_audio_from_iq(iq, fs_in=fs_in, normalise=False)
        assert np.max(np.abs(audio_norm)) == pytest.approx(0.5, rel=0.01)
        assert np.max(np.abs(audio_raw)) != pytest.approx(0.5, rel=0.01)

    @pytest.mark.parametrize("length", [0, 1])
    def test_empty_or_single_sample_iq_returns_empty(self, length):
        iq = np.ones(length, dtype=np.complex64)
        audio = fm_audio_from_iq(iq, fs_in=250_000, fs_out=48_000, normalise=True)
        assert audio.dtype == np.float32
        assert audio.size == 0


class TestLiveAudioProcessor:
    @pytest.mark.parametrize(("fs_in", "fs_out"), [(1_200_000, 48_000), (250_000, 48_000)])
    def test_no_startup_click_on_silence(self, fs_in, fs_out):
        proc = _LiveAudioProcessor(fs_in=fs_in, fs_out=fs_out)
        silence = np.ones(fs_in // 10, dtype=np.complex64)
        chunk0 = proc.process(silence)
        chunk1 = proc.process(silence)
        assert chunk0.size > 0
        assert np.max(np.abs(chunk0)) == pytest.approx(0.0, abs=1e-6)
        assert np.max(np.abs(chunk1)) == pytest.approx(0.0, abs=1e-6)

    def test_integer_decimation_chunked_matches_monolithic(self):
        fs_in, fs_out = 240_000, 48_000  # decim = 5
        iq = _make_fm_tone(fs_in, 0.2, f_audio=2_000.0, deviation_hz=40_000.0)
        mono = _LiveAudioProcessor(fs_in=fs_in, fs_out=fs_out).process(iq)

        # Intentionally split at sizes not divisible by decim (5) to test phase continuity.
        streamed_proc = _LiveAudioProcessor(fs_in=fs_in, fs_out=fs_out)
        cuts = [0, 1, 7, 1_003, 9_999, 25_002, len(iq)]
        parts = [streamed_proc.process(iq[a:b]) for a, b in zip(cuts, cuts[1:], strict=False)]
        streamed = np.concatenate(parts)

        assert len(streamed) == len(mono)
        np.testing.assert_allclose(streamed, mono, atol=1e-6)

    @pytest.mark.parametrize(("fs_in", "fs_out"), [(250_000, 48_000), (1_200_000, 44_100)])
    def test_rational_resampling_chunked_matches_monolithic(self, fs_in, fs_out):
        iq = _make_fm_tone(fs_in, 0.15, f_audio=2_500.0, deviation_hz=40_000.0)
        mono = _LiveAudioProcessor(fs_in=fs_in, fs_out=fs_out).process(iq)

        streamed_proc = _LiveAudioProcessor(fs_in=fs_in, fs_out=fs_out)
        chunk_sizes = [0, 1, 13, 257, 4_096, 11_111]
        parts: list[np.ndarray] = []
        idx = 0
        c = 0
        while idx < len(iq):
            size = chunk_sizes[c % len(chunk_sizes)]
            parts.append(streamed_proc.process(iq[idx : idx + size]))
            idx += size
            c += 1
        streamed = np.concatenate(parts)

        assert len(streamed) == len(mono)
        np.testing.assert_allclose(streamed, mono, atol=1e-6)
        # Verify the recovered tone frequency is preserved at 2.5 kHz.
        steady = streamed[200:]
        spectrum = np.abs(np.fft.rfft(steady))
        freqs = np.fft.rfftfreq(len(steady), 1.0 / fs_out)
        peak_hz = freqs[int(np.argmax(spectrum))]
        assert peak_hz == pytest.approx(2_500.0, abs=100.0)

    def test_quiet_signal_is_not_pumped_to_half_full_scale(self):
        proc = _LiveAudioProcessor(fs_in=240_000, fs_out=48_000)
        quiet = _make_fm_tone(240_000, 0.1, f_audio=1_000.0, deviation_hz=500.0)
        out = proc.process(quiet)
        assert np.max(np.abs(out)) < 0.02


class TestPlayHelpers:
    def test_play_iq_file_rejects_empty_or_one_sample_file(self, tmp_path, monkeypatch):
        sd = ModuleType("sounddevice")
        sd.play = Mock()
        sd.stop = Mock()
        monkeypatch.setitem(sys.modules, "sounddevice", sd)

        empty = tmp_path / "empty.iq"
        empty.write_bytes(b"")
        with pytest.raises(RuntimeError, match="too few samples"):
            play_iq_file(str(empty), fs_in=48_000, fs_audio=48_000)

        one = tmp_path / "one.iq"
        np.array([1 + 0j], dtype=np.complex64).tofile(one)
        with pytest.raises(RuntimeError, match="too few samples"):
            play_iq_file(str(one), fs_in=48_000, fs_audio=48_000)
        sd.play.assert_not_called()

    def test_play_iq_live_uses_configure_fm_rounded_freq_and_capture_fresh(self):
        stream = Mock()
        stream.write.side_effect = KeyboardInterrupt()
        sd = ModuleType("sounddevice")
        sd.default = SimpleNamespace(samplerate=None, channels=None)
        sd.OutputStream = MagicMock()
        sd.OutputStream.return_value.__enter__.return_value = stream
        sd.OutputStream.return_value.__exit__.return_value = False

        fake_client = Mock()
        fake_client.info = SimpleNamespace(tuner_type=5, gain_count=29)
        fake_iq = _make_fm_tone(240_000, 0.05, f_audio=1_000.0, deviation_hz=30_000.0)
        fake_client.capture_fresh.return_value = FreshCapture(fake_iq, 0, 0)
        fake_client.read_iq.return_value = fake_iq
        client_cm = MagicMock()
        client_cm.__enter__.return_value = fake_client
        client_cm.__exit__.return_value = False

        with (
            patch.dict(sys.modules, {"sounddevice": sd}),
            patch("rdsclock.audio.RtlTcpClient", return_value=client_cm),
        ):
            play_iq_live(
                freq_mhz=87.7,
                host="127.0.0.1",
                port=1234,
                fs_sdr=240_000,
                fs_audio=48_000,
                chunk_samples=2_400,
                gain_db=1.15,
            )

        assert sd.default.samplerate is None
        assert sd.default.channels is None
        sd.OutputStream.assert_called_once_with(samplerate=48_000, channels=1, dtype="float32")
        fake_client.configure_fm.assert_called_once_with(240_000, gain_db=1.15)
        # round(87.7 * 1e6) == 87_700_000 (int(87.7 * 1e6) truncated to 87_699_999).
        fake_client.set_frequency.assert_called_once_with(87_700_000)
        fake_client.capture_fresh.assert_called_once()
        stream.write.assert_called_once()


def test_default_constants_make_an_integer_decim():
    """The module-level defaults must be compatible with design_audio_filter."""
    assert DEFAULT_LIVE_FS % DEFAULT_AUDIO_RATE == 0
