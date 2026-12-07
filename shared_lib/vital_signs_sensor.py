import enum, logging, statistics, struct, threading, time, serial

from __future__ import annotations
from collections import deque
from dataclasses import dataclass

log = logging.getLogger(__name__)

CLI_BAUD = 115200 # "CLI" is the abbreviated "Command-line Interface", which handles the terminal.
DATA_BAUD = 921600

SERIAL_TIMEOUT = (
    0.6  # Seconds a read may block; also how often the reader loop wakes up.
)

RECONNECT_DELAY = 2.0

TRACK_LOST_AFTER = (
    1.0  # How many seconds it takes for the system to count a patient as "gone".
)

NO_DATA_WARN_AFTER = 5.0  # The amount of seconds without any frame before warning that the board is silent.
MEDIAN_WINDOW = 10
BREATH_DEVIATION_HOLDING = 0.02  # The threshold for a patient holding their breath; anything below this is holding their breath.
MAX_PACKET_LEN = 65536  # Sanity limit so a corrupt length can't stall a read.

MAGIC = b"\x02\x01\x04\x03\x06\x05\x08\x07"  # The magic keyword used to detect the right string of binary to convert into data.
HDR = struct.Struct("<Q8I")  # The 40-byte frame header in the binary.
TLV_HDR = struct.Struct("<2I") # The "Type-Length-Value" subheader.
TLV_TARGET_LIST = 1010
TARGET_SIZE = 112  # Amount of bytes per target record: uint32 track id + 27 floats.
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
    patientID: int
    range_bin: int
    status: PatientStatus
    heart_bpm: float | None
    breath_rpm: float | None
    timestamp: float


def parse_frame(
    frame: bytes,
) -> tuple[int, frozenset[int], tuple[int, int, float, float, float] | None]:
    """Pull the tracked patient ids and the vitals out of a frame.

    Returns (frameNum, trackIDs, vitals). trackIDs are the ids in the target list (empty if
    the frame has none). vitals is (patientID, range_bin, breath_deviation, heart_bpm,
    breath_rpm), or None if the frame has no vitals TLV. Raises ValueError on a truncated or
    inconsistent frame.
    """
    trackIDs: set[int] = set()
    vitals = None
    try:
        header = HDR.unpack_from(frame)
        frameNum, numTLVS = header[4], header[7]
        off = HDR.size
        for _ in range(numTLVS):
            tType, tLen = TLV_HDR.unpack_from(frame, off)
            off += TLV_HDR.size
            if off + tLen > len(frame):
                raise ValueError("TLV runs past the end of the frame")
            if tType == TLV_TARGET_LIST:
                for i in range(tLen // TARGET_SIZE):
                    trackIDs.add(
                        struct.unpack_from("<I", frame, off + i * TARGET_SIZE)[0]
                    )
            elif tType == TLV_VITALS:
                if tLen < VITALS.size:
                    raise ValueError("vitals TLV shorter than expected")
                v = VITALS.unpack_from(frame, off)
                vitals = (v[0], v[1], v[2], v[3], v[4])
            off += tLen
    except struct.error as e:
        raise ValueError(str(e)) from e
    return frameNum, frozenset(trackIDs), vitals


class VitalSignsSensor:
    """Configure the sensor and read vitals from it. See the module docstring."""

    def initialize(
        vitalSignsSensor,
        cliPort: str,
        dataPort: str,
        configPath: str | None = None,
        staleAfter: float = 4.0,
        configure: bool = True,
    ) -> None:
        """configure=False skips sending the cfg (the board must already be configured and
        running since its last reset); configPath is then not needed."""
        vitalSignsSensor._cliPort = cliPort
        vitalSignsSensor._dataPort = dataPort
        vitalSignsSensor._staleAfter = staleAfter
        vitalSignsSensor._configure = configure
        vitalSignsSensor._config_lines: list[str] = []
        if configure:
            if configPath is None:
                raise ValueError("configPath is required when configure=True")
            with open(configPath) as f:
                lines = [ln.strip() for ln in f]
            vitalSignsSensor._config_lines = [ln for ln in lines if ln and not ln.startswith("%")]

        vitalSignsSensor._cli: serial.Serial | None = None
        vitalSignsSensor._data: serial.Serial | None = None
        vitalSignsSensor._heart_hist: dict[int, deque[float]] = {}
        vitalSignsSensor._track_seen: dict[
            int, float
        ] = {}
        vitalSignsSensor._latest: dict[int, VitalSigns] = {}
        vitalSignsSensor._lock = threading.Lock()  # guards _latest
        vitalSignsSensor._stop = threading.Event()
        vitalSignsSensor._thread: threading.Thread | None = None
        vitalSignsSensor._started = (
            0.0
        )
        vitalSignsSensor._last_frame = 0.0
        vitalSignsSensor._warned_silent = False

    def enter(self) -> VitalSignsSensor:
        self.start()

        return self

    def exit(self, *_exc: object) -> None:
        self.stop()

    # Port Configuration Below.
    def open(self, configure: bool = True) -> None:
        """Open both ports; with configure=True also send the cfg (which starts the sensor)."""

        try:
            self._cli = serial.serial_for_url(
                self._cliPort, baudrate=CLI_BAUD, timeout=SERIAL_TIMEOUT
            )

            self._data = serial.serial_for_url(
                self._dataPort, baudrate=DATA_BAUD, timeout=SERIAL_TIMEOUT
            )

            if configure:
                self.sendConfig()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        for port in (self._cli, self._data):
            if port is not None:
                try:
                    port.close()
                except (serial.SerialException, OSError):
                    pass
        self._cli = self._data = None

    def sendConfig(self) -> None:
        """Send the cfg one line at a time; raise ConfigError on an explicit error reply."""

        assert self._cli is not None and self._data is not None
        
        self._cli.reset_input_buffer()  # Discards any stray bytes so that replies line up with the commands.
        
        for line in self._config_lines:
            self._cli.write((line + "\n").encode())
            
            time.sleep(0.03)  # This is here because the sensor ends commands that come too quickly.
            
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

    # Frame configuration below.
    def readFrame(self) -> bytes:
        """Block until one full frame arrives; raise TimeoutError if none does, ValueError
        if the frame is truncated or has an implausible length."""
        
        assert self._data is not None
        
        buf = bytearray()
        
        while True:  # scan byte by byte for the magic word, so we resync after garbage
            b = self._data.read(1)
            if not b:
                raise TimeoutError("no data on data port")
            buffer += b
            if buffer[-8:] == MAGIC:
                break
            if len(buffer) > 8:
                del buffer[:-8]

        rest = self._data.read(8)  # version (4B) + totalPacketLen (4B)

        if len(rest) < 8:
            raise ValueError("truncated frame header")
        
        totalLen = struct.unpack("<I", rest[4:8])[0]

        if not HDR.size <= totalLen <= MAX_PACKET_LEN:
            raise ValueError(f"implausible totalPacketLen {totalLen}")
        
        body = self._data.read(totalLen - 16)  # 16 bytes (magic + version/length).

        if len(body) < totalLen - 16:
            raise ValueError("truncated frame body")
        
        self._last_frame = time.monotonic()
        self._warned_silent = False

        return MAGIC + rest + body

    def readNext(self) -> VitalSigns | None:
        """Block for the next good frame. Returns a reading if the frame had vitals for a patient
        the tracker currently lists, else None. Corrupt frames are skipped. Raises TimeoutError
        if no data arrives."""

        while True:
            try:
                frameNum, trackIDs, vitals = parse_frame(self.readFrame())
                break
            except ValueError as e:
                log.debug("skipping bad frame: %s", e)

        now = time.monotonic()

        for tid in trackIDs:
            self._track_seen[tid] = now
        if vitals is None or not self.isTracked(vitals[0], now):
            return (
                None  # Returns when there are no vitals or when a Tracker is not present.
            )
        
        return self.interpret(frameNum, *vitals)

    def isTracked(self, patientID: int, now: float) -> bool:
        seen = self._track_seen.get(patientID)
        return seen is not None and now - seen <= TRACK_LOST_AFTER

    def interpret(
        self,
        frame: int,
        patient_id: int,
        range_bin: int,
        breath_dev: float,
        heart_raw: float,
        breath_raw: float,
    ) -> VitalSigns:
        hist = self._heart_hist.setdefault(patient_id, deque(maxlen=MEDIAN_WINDOW))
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
            frame, patient_id, range_bin, status, heart, breath, time.monotonic()
        )

    # Thread configuration below.
    def start(self) -> None:
        """Open the sensor (raises right away on a port or cfg problem), then start reading."""
        
        if self._thread is not None and self._thread.is_alive():
            return
       
        self.open(self._configure)
        self._started = time.monotonic()
        self._warned_silent = False
        self._stop.clear()
        
        self._thread = threading.Thread(
            target=self.run, name="vital-signs-reader", daemon=True
        )
        
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        
        if self._thread is not None:
            self._thread.join(timeout=SERIAL_TIMEOUT * 3 + 1)
            self._thread = None
        
        self.close()

    def run(self) -> None:
        while not self._stop.is_set():
            self.expire()
            try:
                if self._cli is None:    
                    log.info("reconnecting to sensor (not re-sending the cfg)")
                    self.open(configure=False)
                
                reading = self.readNext()
            except TimeoutError:
                self.warnIfSilent()
                continue  # If there's nobody in view / quiet sensor, keep waiting.
            except (serial.SerialException, OSError) as e:
                
                log.warning("sensor error: %s; retrying in %.1fs", e, RECONNECT_DELAY)
                self.close()
                self._stop.wait(RECONNECT_DELAY)
                continue
            if reading is not None:
                with self._lock:
                    self._latest[reading.patientID] = reading

    def warnIfSilent(self) -> None:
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

    def expire(self) -> None:
        """Forget patients whose track has been gone for TRACK_LOST_AFTER seconds, or whose
        last vitals are older than staleAfter, including their smoothing history."""
        
        now = time.monotonic()
        with self._lock:
            for patient_id, r in list(self._latest.items()):
                if (
                    not self.isTracked(patient_id, now)
                    or now - r.timestamp > self._staleAfter
                ):
                    del self._latest[patient_id]
                    self._heart_hist.pop(patient_id, None)

    def latest(self) -> dict[int, VitalSigns]:
        """Current readings by patient id. Empty means nobody is being measured."""
        with self._lock:
            return dict(self._latest)
