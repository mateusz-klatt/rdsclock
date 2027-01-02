"""Safety boundaries for the local receiver measurement tool."""

import csv
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools import measure_settle


@pytest.mark.parametrize(
    "arguments",
    [
        ["--host", "example.com"],
        ["--host", "169.254.169.254"],
        ["--port", "0"],
        ["--port", "1"],
        ["--port", "1235"],
        ["--port", "65535"],
        ["--port", "65536"],
        ["--port", "invalid"],
    ],
)
def test_measurement_rejects_unapproved_endpoint_before_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    connection = Mock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(measure_settle.socket, "create_connection", connection)
    monkeypatch.setattr(measure_settle, "ROOT", tmp_path)

    with pytest.raises(SystemExit) as error:
        measure_settle.main(["--strong", "91", "--empty", "89.5", *arguments])

    assert error.value.code == 2
    connection.assert_not_called()
    assert not (tmp_path / "eter").exists()


@pytest.mark.parametrize(
    ("host", "endpoint"),
    [("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("::1", "::1")],
)
def test_measurement_uses_numeric_loopback_without_dns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, endpoint: str
) -> None:
    receiver = Mock()
    receiver.recv.side_effect = lambda count: b"\x80\x81" * (count // 2)
    connection = Mock(return_value=receiver)
    monkeypatch.setattr(measure_settle.socket, "create_connection", connection)
    monkeypatch.setattr(measure_settle, "ROOT", tmp_path)

    assert (
        measure_settle.main(
            [
                "--strong",
                "91",
                "--empty",
                "89.5",
                "--phase-seconds",
                "0.2",
                "--host",
                host,
                "--port",
                "1234",
            ]
        )
        == 0
    )

    connection.assert_called_once_with((endpoint, 1234), timeout=10.0)
    receiver.close.assert_called_once_with()
    output = next((tmp_path / "eter").glob("settle-measure-*"))
    assert (output / "capture.iq").stat().st_size == 3 * 50_000 * 8
    with (output / "pilot-power-vs-time.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.reader(stream))
    assert rows[0] == ["time_seconds", "pilot_rms", "pilot_rel_db", "phase"]
    assert len(rows) > 1


def test_read_iq_handles_chunked_and_odd_eof() -> None:
    chunks = iter([b"\x80\x80\x80", b"\x80\x00"])
    sock = Mock()
    sock.recv.side_effect = lambda _: next(chunks, b"")

    samples = measure_settle.read_iq(sock, 4)
    assert len(samples) == 2


def test_main_reads_fragmented_header_rounds_freq_and_closes_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chunks_short = iter([b"RTL0"])
    sock_short = Mock()
    sock_short.recv.side_effect = lambda count: next(chunks_short, b"")
    monkeypatch.setattr(measure_settle.socket, "create_connection", lambda *a, **kw: sock_short)
    monkeypatch.setattr(measure_settle, "ROOT", tmp_path)

    with pytest.raises(ConnectionError, match="12 header bytes"):
        measure_settle.main(["--strong", "87.7", "--empty", "89.5", "--phase-seconds", "0.2"])
    sock_short.close.assert_called_once_with()

    # Now supply full fragmented 12-byte header and capture samples; check rounded 87.7 MHz.
    sent: list[bytes] = []
    chunks = iter([b"RTL0", b"\x00" * 8])
    recv_calls = {"hdr": 0}

    def fake_recv(count: int) -> bytes:
        if recv_calls["hdr"] < 2:
            recv_calls["hdr"] += 1
            return next(chunks)
        return b"\x80\x81" * (count // 2)

    sock = Mock()
    sock.recv.side_effect = fake_recv
    sock.sendall.side_effect = sent.append
    monkeypatch.setattr(measure_settle.socket, "create_connection", lambda *a, **kw: sock)

    assert (
        measure_settle.main(["--strong", "87.7", "--empty", "89.5", "--phase-seconds", "0.2"]) == 0
    )
    sock.close.assert_called_once_with()
    assert b"\x01" + (87_700_000).to_bytes(4, "big") in sent


@pytest.mark.parametrize(
    "arguments",
    [
        ["--strong", "87.7", "--empty", "89.5", "--phase-seconds", "0"],
        ["--strong", "87.7", "--empty", "89.5", "--phase-seconds", "-1"],
        ["--strong", "87.7", "--empty", "89.5", "--phase-seconds", "nan"],
        ["--strong", "nan", "--empty", "89.5", "--phase-seconds", "1"],
        ["--strong", "87.7", "--empty", "0", "--phase-seconds", "1"],
    ],
)
def test_invalid_numeric_args_rejected_before_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    connection = Mock(side_effect=AssertionError("must not connect"))
    monkeypatch.setattr(measure_settle.socket, "create_connection", connection)
    monkeypatch.setattr(measure_settle, "ROOT", tmp_path)

    with pytest.raises(SystemExit) as error:
        measure_settle.main(arguments)

    assert error.value.code == 2
    connection.assert_not_called()
    assert not (tmp_path / "eter").exists()


def test_short_capture_returns_error_without_crashing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock = Mock()
    responses = iter([b"\x00" * 12, b"\x80\x80"])
    sock.recv.side_effect = lambda count: next(responses, b"")
    monkeypatch.setattr(measure_settle.socket, "create_connection", lambda *a, **kw: sock)
    monkeypatch.setattr(measure_settle, "ROOT", tmp_path)

    rc = measure_settle.main(["--strong", "91", "--empty", "89.5", "--phase-seconds", "0.2"])
    assert rc == 2
    sock.close.assert_called_once_with()
    assert "capture too short" in capsys.readouterr().err
    assert not (tmp_path / "eter").exists()


def test_estimate_settling_seconds_returns_none_when_unreached() -> None:
    import numpy as np

    assert measure_settle.estimate_settling_seconds(np.array([], dtype=np.float32)) is None
    assert measure_settle.estimate_settling_seconds(np.array([np.nan, np.nan])) is None
    assert measure_settle.estimate_settling_seconds(
        np.array([-20.0, -20.0, -2.0, 0.0])
    ) == pytest.approx(0.2)
