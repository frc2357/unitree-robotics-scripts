"""
vital_signs_sensor.py - read heart / breath rate from the TI AWR6843AOP EVM running the
"Vital Signs with People Tracking" demo. General-purpose (no ROS); import it from anything.

    with VitalSignsSensor(cli_port, data_port, "vital_signs_AOP_2m.cfg") as sensor:
        while True:
            sensor.latest()   # {patient_id: VitalSigns}; empty => nobody is being measured

A background thread reads the board; `latest()` never blocks. A patient disappears from
`latest()` about a second after the tracker stops reporting their track (see "Presence" below),
or `stale_after` seconds after their last vitals reading. If the USB device drops, the thread
reopens the ports (without resending the cfg).

IMPORTANT: this firmware accepts only ONE configuration per reset. Re-sending the cfg to a
board that has already been configured leaves it hung (no frames, CLI silent) until its
reset button is pressed. So: press reset, run once with configure=True (the default), and
use configure=False for every run after that. If the board does not answer the first CLI
command, a ConfigError says so immediately instead of timing out line by line.

Protocol (derived from TI Radar Toolbox 4.20 tools/visualizers/Applications_Visualizer/common):
  * CLI port @ 115200: we send the .cfg line by line; the sensor echoes + replies "Done".
  * DATA port @ 921600: afterwards it streams binary frames (little-endian):
      40-byte header: magic 8B, version, totalPacketLen, platform, frameNum, timeCpuCycles,
                      numDetectedObj, numTLVs, subFrameNum (4B each after the magic)
      then numTLVs x [type 4B][length 4B][payload]. Vitals is type 1040; the tracker's target
      list is type 1010 (112-byte records starting with the uint32 track id).
  * Vitals payload '<2H33f': id, rangeBin, breathDeviation, heartRate, breathRate + two
    15-float waveforms (ignored here).
  Which of the two ports is which depends on the board/OS; swap them if no data arrives.

Presence: the firmware keeps sending vitals even when the room is empty (stuck on a far range
bin, with random-looking values), so vitals alone cannot say whether anyone is there. When the
tracker drops a person it simply omits their record from the target list (TLV 1010). So a
vitals reading is accepted only while its patient id is in the target list (checked every frame,
with TRACK_LOST_AFTER seconds of grace for single-frame dropouts), and a patient whose track is
gone for that long is removed. This mirrors TI's GUI, which treats zero tracks as "no patient".
ASSUMPTION: the vitals `id` equals the tracker's track id (seen so far only with id 0 / track 0;
check it when a second person is in view).

Interpretation (mirrors TI's GUI, Demo_Classes/vital_signs.py):
  * breathDeviation == 0 -> NO_PATIENT; < 0.02 -> HOLDING_BREATH; otherwise PRESENT
  * heart rate = median of the last 10 readings; a rate of 0 (still estimating) or an
    invalid state is reported as None
"""

from __future__ import annotations

import enum
import logging
import statistics
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass

import serial  # pip install pyserial

log = logging.getLogger(__name__)

CLI_BAUD = 115200
DATA_BAUD = 921600
SERIAL_TIMEOUT = (
    0.6  # seconds a read may block; also how often the reader loop wakes up
)
RECONNECT_DELAY = 2.0
TRACK_LOST_AFTER = (
    1.0  # seconds a patient's track may be missing before they count as gone
)
NO_DATA_WARN_AFTER = 5.0  # seconds without any frame before warning the board is silent
MEDIAN_WINDOW = 10
BREATH_DEVIATION_HOLDING = 0.02  # below this the patient is holding their breath
MAX_PACKET_LEN = 65536  # sanity limit so a corrupt length can't stall a read

MAGIC = b"\x02\x01\x04\x03\x06\x05\x08\x07"  # starts every frame; used to resync
HDR = struct.Struct("<Q8I")  # the 40-byte frame header
TLV_HDR = struct.Struct("<2I")
TLV_TARGET_LIST = 1010
TARGET_SIZE = 112  # bytes per target record: uint32 track id + 27 floats
TLV_VITALS = 1040
VITALS = struct.Struct("<2H33f")


class ConfigError(Exception):
    """Configuring the sensor failed: it rejected a cfg line, or did not answer at all."""


class PatientStatus(enum.Enum):
    NO_PATIENT = "no_patient"
    PRESENT = "present"
    HOLDING_BREATH = "holding_breath"


@dataclass(frozen=True)
class VitalSigns:
    """One reading. heart_bpm / breath_rpm are None when there is no valid estimate
    (no patient, holding breath, or the firmware has not produced a value yet)."""

    frame: int
    patient_id: int
    range_bin: int
    status: PatientStatus
    heart_bpm: float | None  # median-smoothed
    breath_rpm: float | None
    timestamp: float  # time.monotonic() when received


def parse_frame(
    frame: bytes,
) -> tuple[int, frozenset[int], tuple[int, int, float, float, float] | None]:
    """Pull the tracked patient ids and the vitals out of a frame.

    Returns (frame_num, track_ids, vitals). track_ids are the ids in the target list (empty if
    the frame has none). vitals is (patient_id, range_bin, breath_deviation, heart_bpm,
    breath_rpm), or None if the frame has no vitals TLV. Raises ValueError on a truncated or
    inconsistent frame.
    """
    track_ids: set[int] = set()
    vitals = None
    try:
        header = HDR.unpack_from(frame)
        frame_num, num_tlvs = header[4], header[7]
        off = HDR.size
        for _ in range(num_tlvs):
            t_type, t_len = TLV_HDR.unpack_from(frame, off)
            off += TLV_HDR.size  # t_len counts payload bytes only
            if off + t_len > len(frame):
                raise ValueError("TLV runs past the end of the frame")
            if t_type == TLV_TARGET_LIST:
                for i in range(t_len // TARGET_SIZE):
                    track_ids.add(
                        struct.unpack_from("<I", frame, off + i * TARGET_SIZE)[0]
                    )
            elif t_type == TLV_VITALS:
                if t_len < VITALS.size:
                    raise ValueError("vitals TLV shorter than expected")
                v = VITALS.unpack_from(frame, off)
                vitals = (v[0], v[1], v[2], v[3], v[4])
            off += t_len
    except struct.error as e:
        raise ValueError(str(e)) from e
    return frame_num, frozenset(track_ids), vitals


class VitalSignsSensor:
    """Configure the sensor and read vitals from it. See the module docstring."""

    def __init__(
        self,
        cli_port: str,
        data_port: str,
        cfg_path: str | None = None,
        stale_after: float = 4.0,
        configure: bool = True,
    ) -> None:
        """configure=False skips sending the cfg (the board must already be configured and
        running since its last reset); cfg_path is then not needed."""
        self._cli_port = cli_port
        self._data_port = data_port
        self._stale_after = stale_after
        self._configure = configure
        self._cfg_lines: list[str] = []
        if configure:
            if cfg_path is None:
                raise ValueError("cfg_path is required when configure=True")
            # Read the cfg now so a bad path fails immediately, not on the reader thread.
            with open(cfg_path) as f:
                lines = [ln.strip() for ln in f]
            self._cfg_lines = [ln for ln in lines if ln and not ln.startswith("%")]

        self._cli: serial.Serial | None = None
        self._data: serial.Serial | None = None
        self._heart_hist: dict[int, deque[float]] = {}  # reader thread only
        self._track_seen: dict[
            int, float
        ] = {}  # patient id -> monotonic time its track was last listed
        self._latest: dict[int, VitalSigns] = {}
        self._lock = threading.Lock()  # guards _latest
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = (
            0.0  # monotonic time of start(); for the "board is silent" warning
        )
        self._last_frame = 0.0  # monotonic time the last complete frame arrived
        self._warned_silent = False

    def __enter__(self) -> VitalSignsSensor:  # noqa: PYI034 (typing.Self needs py3.11)
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    # ---------------------------------------------------------------- ports
    def _open(self, configure: bool = True) -> None:
        """Open both ports; with configure=True also send the cfg (which starts the sensor)."""
        try:
            self._cli = serial.serial_for_url(
                self._cli_port, baudrate=CLI_BAUD, timeout=SERIAL_TIMEOUT
            )
            self._data = serial.serial_for_url(
                self._data_port, baudrate=DATA_BAUD, timeout=SERIAL_TIMEOUT
            )
            if configure:
                self._send_cfg()
        except BaseException:
            self._close()
            raise

    def _close(self) -> None:
        for port in (self._cli, self._data):
            if port is not None:
                try:
                    port.close()
                except (serial.SerialException, OSError):
                    pass
        self._cli = self._data = None

    def _send_cfg(self) -> None:
        """Send the cfg one line at a time; raise ConfigError on an explicit error reply."""
        assert self._cli is not None and self._data is not None
        self._cli.reset_input_buffer()  # discard stray bytes so replies line up with commands
        for line in self._cfg_lines:
            self._cli.write((line + "\n").encode())
            time.sleep(0.03)  # the sensor drops commands sent too quickly
            # Each command gets an echo line, then "Done" (or an error message).
            reply = " ".join(
                self._cli.readline().decode(errors="replace").strip() for _ in range(2)
            )
            if not reply.strip():
                raise ConfigError(
                    f"no reply to {line!r}: the board is not answering on the CLI port. "
                    "Press its reset button and try again (this demo accepts only one "
                    "configuration per reset; use configure=False if it is already running)."
                )
            if "error" in reply.lower() or "not recognized" in reply.lower():
                raise ConfigError(f"sensor rejected {line!r}: {reply}")
        self._cli.reset_input_buffer()
        self._data.reset_input_buffer()  # drop anything streamed during config

    # --------------------------------------------------------------- frames
    def _read_frame(self) -> bytes:
        """Block until one full frame arrives; raise TimeoutError if none does, ValueError
        if the frame is truncated or has an implausible length."""
        assert self._data is not None
        buf = bytearray()
        while True:  # scan byte by byte for the magic word, so we resync after garbage
            b = self._data.read(1)
            if not b:
                raise TimeoutError("no data on data port")
            buf += b
            if buf[-8:] == MAGIC:
                break
            if len(buf) > 8:
                del buf[:-8]

        rest = self._data.read(8)  # version (4B) + totalPacketLen (4B)
        if len(rest) < 8:
            raise ValueError("truncated frame header")
        total_len = struct.unpack("<I", rest[4:8])[0]
        if not HDR.size <= total_len <= MAX_PACKET_LEN:
            raise ValueError(f"implausible totalPacketLen {total_len}")
        body = self._data.read(total_len - 16)  # 16 bytes (magic + version/length) done
        if len(body) < total_len - 16:
            raise ValueError("truncated frame body")
        self._last_frame = time.monotonic()
        self._warned_silent = False
        return MAGIC + rest + body

    def read_next(self) -> VitalSigns | None:
        """Block for the next good frame. Returns a reading if the frame had vitals for a patient
        the tracker currently lists, else None. Corrupt frames are skipped. Raises TimeoutError
        if no data arrives."""
        while True:
            try:
                frame_num, track_ids, vitals = parse_frame(self._read_frame())
                break
            except ValueError as e:
                log.debug("skipping bad frame: %s", e)
        now = time.monotonic()
        for tid in track_ids:
            self._track_seen[tid] = now
        if vitals is None or not self._is_tracked(vitals[0], now):
            return (
                None  # no vitals, or vitals for a patient the tracker no longer lists
            )
        return self._interpret(frame_num, *vitals)

    def _is_tracked(self, patient_id: int, now: float) -> bool:
        seen = self._track_seen.get(patient_id)
        return seen is not None and now - seen <= TRACK_LOST_AFTER

    def _interpret(
        self,
        frame: int,
        pid: int,
        range_bin: int,
        breath_dev: float,
        heart_raw: float,
        breath_raw: float,
    ) -> VitalSigns:
        hist = self._heart_hist.setdefault(pid, deque(maxlen=MEDIAN_WINDOW))
        heart = breath = None
        if breath_dev == 0:
            status = PatientStatus.NO_PATIENT
            hist.clear()
        else:
            hist.append(heart_raw)
            heart = statistics.median(hist) or None  # 0 => no estimate yet
            if breath_dev >= BREATH_DEVIATION_HOLDING:
                status = PatientStatus.PRESENT
                breath = breath_raw or None
            else:
                status = PatientStatus.HOLDING_BREATH
        return VitalSigns(
            frame, pid, range_bin, status, heart, breath, time.monotonic()
        )

    # --------------------------------------------------------------- thread
    def start(self) -> None:
        """Open the sensor (raises right away on a port or cfg problem), then start reading."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._open(self._configure)
        self._started = time.monotonic()
        self._warned_silent = False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="vital-signs-reader", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=SERIAL_TIMEOUT * 3 + 1)
            self._thread = None
        self._close()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._expire()
            try:
                if self._cli is None:
                    # Never re-send the cfg here: a board that is still running would hang.
                    log.info("reconnecting to sensor (not re-sending the cfg)")
                    self._open(configure=False)
                reading = self.read_next()
            except TimeoutError:
                self._warn_if_silent()
                continue  # nobody in view / quiet sensor: keep waiting
            except (serial.SerialException, OSError) as e:
                log.warning("sensor error: %s; retrying in %.1fs", e, RECONNECT_DELAY)
                self._close()
                self._stop.wait(RECONNECT_DELAY)
                continue
            if reading is not None:
                with self._lock:
                    self._latest[reading.patient_id] = reading

    def _warn_if_silent(self) -> None:
        """Warn once when no frame has arrived for a while: the board most likely needs a
        reset and a fresh cfg."""
        since = max(self._last_frame, self._started)
        if not self._warned_silent and time.monotonic() - since > NO_DATA_WARN_AFTER:
            self._warned_silent = True
            log.warning(
                "no data from the board for %.0f s. It probably needs a reset and a "
                "configuration (this demo accepts only one configuration per reset).",
                NO_DATA_WARN_AFTER,
            )

    def _expire(self) -> None:
        """Forget patients whose track has been gone for TRACK_LOST_AFTER seconds, or whose
        last vitals are older than stale_after, including their smoothing history."""
        now = time.monotonic()
        with self._lock:
            for pid, r in list(self._latest.items()):
                if (
                    not self._is_tracked(pid, now)
                    or now - r.timestamp > self._stale_after
                ):
                    del self._latest[pid]
                    self._heart_hist.pop(pid, None)

    def latest(self) -> dict[int, VitalSigns]:
        """Current readings by patient id. Empty means nobody is being measured."""
        with self._lock:
            return dict(self._latest)
