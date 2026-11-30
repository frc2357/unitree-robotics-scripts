"""Hardware-free tests for shared_lib.vital_signs_sensor (uses pyserial loop:// ports)."""

import struct
import time

import pytest

from shared_lib import vital_signs_sensor as vss
from shared_lib.vital_signs_sensor import (
    HDR,
    MAGIC,
    TARGET_SIZE,
    TLV_HDR,
    TLV_TARGET_LIST,
    TLV_VITALS,
    VITALS,
    ConfigError,
    PatientStatus,
    VitalSignsSensor,
    parse_frame,
)


def make_frame(frame_num=1, vitals=None, tracks=None, pad_to=32):
    """Build a frame. vitals = (id, bin, breath_dev, heart, breath) or None.

    tracks = ids listed in the tracker's target list. By default a frame with vitals lists a
    track with the same id (a present patient); pass tracks=[] for an empty target list.
    """
    if tracks is None:
        tracks = [vitals[0]] if vitals is not None else []
    tlvs = [(7, b"\x00" * 12)]  # an unrelated TLV the parser must skip
    if tracks:
        records = [struct.pack("<I27f", tid, *([0.0] * 27)) for tid in tracks]
        tlvs.append((TLV_TARGET_LIST, b"".join(records)))
    if vitals is not None:
        pid, rbin, dev, heart, breath = vitals
        payload = VITALS.pack(pid, rbin, dev, heart, breath, *([0.0] * 30))
        tlvs.append((TLV_VITALS, payload))
    body = b"".join(TLV_HDR.pack(t, len(p)) + p for t, p in tlvs)
    total = HDR.size + len(body)
    total += (-total) % pad_to
    hdr = HDR.pack(
        int.from_bytes(MAGIC, "little"),
        0x03060200,
        total,
        0xA6843,
        frame_num,
        0,
        0,
        len(tlvs),
        0,
    )
    return (hdr + body).ljust(total, b"\x00")


@pytest.fixture(autouse=True)
def fast_serial(monkeypatch):
    monkeypatch.setattr(vss, "SERIAL_TIMEOUT", 0.05)


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "t.cfg"
    p.write_text("% comment\n\nsensorStop\nsensorStart\n")
    return str(p)


@pytest.fixture
def sensor(cfg):
    s = VitalSignsSensor("loop://", "loop://", cfg, stale_after=0.3)
    s._open()
    yield s
    s.stop()


def feed(sensor, *frames):
    for f in frames:
        sensor._data.write(f)


def test_struct_sizes():
    assert HDR.size == 40 and VITALS.size == 136 and TARGET_SIZE == 112
    assert make_frame()[:8] == MAGIC


def test_parse_frame_vitals_and_tracks():
    frame_num, tracks, vitals = parse_frame(make_frame(5, (1, 12, 0.5, 72.0, 15.0)))
    assert (frame_num, tracks) == (5, frozenset({1}))
    pid, rbin, dev, heart, breath = vitals
    assert (pid, rbin) == (1, 12)
    assert (dev, heart, breath) == (
        pytest.approx(0.5),
        pytest.approx(72.0),
        pytest.approx(15.0),
    )


def test_parse_frame_without_vitals_or_tracks():
    assert parse_frame(make_frame(6)) == (6, frozenset(), None)


def test_parse_frame_lists_every_track():
    _, tracks, vitals = parse_frame(make_frame(7, tracks=[0, 3]))
    assert tracks == frozenset({0, 3}) and vitals is None


def test_parse_rejects_truncated():
    with pytest.raises(ValueError):
        parse_frame(make_frame(1, (0, 1, 0.5, 70.0, 14.0))[:60])


def test_read_next_resyncs_after_garbage(sensor):
    feed(sensor, b"\xff\x01\x02" * 5, make_frame(2, (0, 3, 0.5, 70.0, 14.0)))
    r = sensor.read_next()
    assert r.status is PatientStatus.PRESENT
    assert (r.frame, r.range_bin, r.heart_bpm) == (2, 3, pytest.approx(70.0))


def test_frame_without_vitals_is_none_then_timeout(sensor):
    feed(sensor, make_frame(1))
    assert sensor.read_next() is None
    with pytest.raises(TimeoutError):
        sensor.read_next()


def test_corrupt_length_is_skipped(sensor):
    bad = bytearray(make_frame(1, (0, 1, 0.5, 70.0, 14.0)))
    struct.pack_into("<I", bad, 12, 0x7FFFFFFF)  # absurd totalPacketLen
    feed(sensor, bytes(bad), make_frame(2, (0, 1, 0.5, 71.0, 14.0)))
    assert sensor.read_next().frame == 2


def test_status_rules(sensor):
    feed(
        sensor,
        make_frame(1, (0, 1, 0.0, 70.0, 14.0)),  # no patient
        make_frame(2, (0, 1, 0.01, 70.0, 14.0)),  # holding breath
        make_frame(3, (1, 1, 0.5, 0.0, 0.0)),  # other patient: present, no estimate yet
    )
    a, b, c = sensor.read_next(), sensor.read_next(), sensor.read_next()
    assert (
        a.status is PatientStatus.NO_PATIENT
        and a.heart_bpm is None
        and a.breath_rpm is None
    )
    assert b.status is PatientStatus.HOLDING_BREATH and b.breath_rpm is None
    assert (
        c.status is PatientStatus.PRESENT
        and c.heart_bpm is None
        and c.breath_rpm is None
    )


def test_heart_rate_is_median_of_last_10(sensor):
    rates = [60, 62, 200, 64, 63]  # 200 is a spike
    feed(
        sensor,
        *[make_frame(i, (0, 1, 0.5, float(r), 15.0)) for i, r in enumerate(rates)],
    )
    out = [sensor.read_next() for _ in rates]
    assert out[-1].heart_bpm == pytest.approx(63.0)  # median of [60, 62, 200, 64, 63]


def test_history_cleared_on_no_patient(sensor):
    feed(
        sensor,
        make_frame(1, (0, 1, 0.5, 100.0, 15.0)),
        make_frame(2, (0, 1, 0.0, 0.0, 0.0)),  # person leaves
        make_frame(3, (0, 1, 0.5, 60.0, 15.0)),  # someone new
    )
    r = [sensor.read_next() for _ in range(3)]
    assert r[2].heart_bpm == pytest.approx(60.0)  # not polluted by the 100


def test_patients_tracked_separately(sensor):
    feed(
        sensor,
        make_frame(1, (0, 1, 0.5, 60.0, 15.0)),
        make_frame(2, (1, 2, 0.5, 90.0, 20.0)),
    )
    a, b = sensor.read_next(), sensor.read_next()
    assert (a.patient_id, a.heart_bpm) == (0, pytest.approx(60.0))
    assert (b.patient_id, b.heart_bpm) == (1, pytest.approx(90.0))


def test_cfg_error_reply_raises(cfg):
    s = VitalSignsSensor("loop://", "loop://", cfg)
    s._cfg_lines = [
        "Error bogusCommand"
    ]  # loop:// echoes our own line back as the "reply"
    with pytest.raises(ConfigError):
        s._open()
    assert s._cli is None  # ports closed on failure


def test_missing_cfg_fails_fast(tmp_path):
    with pytest.raises(FileNotFoundError):
        VitalSignsSensor("loop://", "loop://", str(tmp_path / "nope.cfg"))


def wait_for(predicate, seconds=2.0):
    deadline = time.time() + seconds
    while not predicate() and time.time() < deadline:
        time.sleep(0.02)
    return predicate()


def test_threaded_latest_and_expiry(cfg):
    s = VitalSignsSensor("loop://", "loop://", cfg, stale_after=0.3)
    s.start()
    try:
        assert s.latest() == {}
        feed(s, make_frame(1, (0, 4, 0.5, 72.0, 16.0)))
        assert wait_for(lambda: 0 in s.latest())
        assert s.latest()[0].heart_bpm == pytest.approx(72.0)
        # No more vitals: after stale_after the patient disappears, history included.
        assert wait_for(lambda: s.latest() == {})
        assert 0 not in s._heart_hist
    finally:
        s.stop()


def test_stop_is_clean(cfg):
    s = VitalSignsSensor("loop://", "loop://", cfg)
    s.start()
    s.stop()
    assert s._thread is None and s._cli is None


class FakeCli:
    """Minimal stand-in for the CLI serial port: never replies (a hung board)."""

    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def readline(self):
        return b""

    def reset_input_buffer(self):
        pass


def test_dead_board_fails_fast_with_reset_hint(cfg):
    s = VitalSignsSensor("loop://", "loop://", cfg)
    s._cli, s._data = FakeCli(), FakeCli()
    with pytest.raises(ConfigError, match="reset"):
        s._send_cfg()
    assert len(s._cli.written) == 1  # gave up after the first unanswered command


def test_configure_false_needs_no_cfg_and_sends_nothing():
    s = VitalSignsSensor("loop://", "loop://", configure=False)
    assert s._cfg_lines == []
    s._open(configure=False)
    try:
        assert s._cli is not None
    finally:
        s.stop()


def test_configure_true_requires_cfg_path():
    with pytest.raises(ValueError):
        VitalSignsSensor("loop://", "loop://")


def test_silent_board_warns_once(monkeypatch, caplog, cfg):
    monkeypatch.setattr(vss, "NO_DATA_WARN_AFTER", 0.2)
    s = VitalSignsSensor("loop://", "loop://", cfg)
    s.start()
    try:
        with caplog.at_level("WARNING", logger=vss.log.name):
            assert wait_for(lambda: "no data from the board" in caplog.text)
            time.sleep(0.3)
        assert caplog.text.count("no data from the board") == 1  # not repeated
    finally:
        s.stop()


# ---- presence: vitals only count while the tracker lists the patient -------------------------
def test_vitals_without_a_track_are_ignored(sensor):
    feed(sensor, make_frame(1, (0, 84, 0.2, 60.0, 12.0), tracks=[]))
    assert sensor.read_next() is None


def test_vitals_for_an_untracked_patient_are_ignored(sensor):
    feed(
        sensor,
        make_frame(1, (1, 5, 0.5, 90.0, 20.0), tracks=[0]),  # patient 1 not tracked
        make_frame(2, (0, 5, 0.5, 60.0, 15.0), tracks=[0]),
    )
    assert sensor.read_next() is None
    assert sensor.read_next().patient_id == 0


def test_single_frame_track_dropout_keeps_vitals(sensor):
    feed(
        sensor,
        make_frame(1, (0, 5, 0.5, 60.0, 15.0)),
        make_frame(
            2, (0, 5, 0.5, 61.0, 15.0), tracks=[]
        ),  # one frame without the track
    )
    assert sensor.read_next() is not None
    assert sensor.read_next() is not None  # still inside the grace period


def test_vitals_rejected_once_track_gone_beyond_grace(sensor, monkeypatch):
    monkeypatch.setattr(vss, "TRACK_LOST_AFTER", 0.05)
    feed(sensor, make_frame(1, (0, 5, 0.5, 60.0, 15.0)))
    assert sensor.read_next() is not None
    time.sleep(0.1)
    feed(sensor, make_frame(2, (0, 5, 0.5, 61.0, 15.0), tracks=[]))
    assert sensor.read_next() is None


def test_empty_room_vitals_do_not_keep_a_patient_alive(cfg, monkeypatch):
    """Regression: the firmware keeps sending vitals (garbage) after the tracker drops everyone."""
    monkeypatch.setattr(vss, "TRACK_LOST_AFTER", 0.2)
    s = VitalSignsSensor(
        "loop://", "loop://", cfg, stale_after=30.0
    )  # staleness is not the cause
    s.start()
    try:
        feed(s, make_frame(1, (0, 5, 0.5, 60.0, 15.0)))
        assert wait_for(lambda: 0 in s.latest())
        for n in range(2, 30):  # empty room: vitals keep coming, but no track
            feed(s, make_frame(n, (0, 84, 0.2, 55.0, 10.0), tracks=[]))
            time.sleep(0.05)
        assert wait_for(lambda: s.latest() == {})
    finally:
        s.stop()
