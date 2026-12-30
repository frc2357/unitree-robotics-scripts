#!/usr/bin/env python3
"""patient_printer - print heart / breath rate from the TI AWR6843AOP EVM as JSON.

Like patient_tracker.py, but without ROS: prints one JSON object per line to stdout.

    {"isPresenceDetected": true,
     "livingObjects": [{"breathrate": 15.2, "heartrate": 72.4, "isPresenceDetected": true}]}

breathrate (breaths/min) and heartrate (bpm) are null while there is no valid estimate, e.g.
the sensor is still settling or the person is holding their breath. A person who leaves drops
out of livingObjects after about 1 s. An entry's isPresenceDetected is false if the radar tracks
something but measures no breathing motion at all; the top-level one is true if any entry's is.
Logs go to stderr, so stdout can be piped.

Run from the repo root (press the board's reset button first):
  uv run python onboard_scripts/patient_printer.py CLI_PORT DATA_PORT --cfg vital_signs_AOP_2m.cfg

The board accepts only ONE configuration per reset, so for every later run replace
`--cfg FILE` with `--no-config`.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Mapping
from typing import Any

import serial

from shared_lib.vital_signs_sensor import (
    ConfigError,
    PatientStatus,
    VitalSigns,
    VitalSignsSensor,
)


def _rounded(rate: float | None) -> float | None:
    return None if rate is None else round(rate, 1)


def build_payload(readings: Mapping[int, VitalSigns]) -> dict[str, Any]:
    """The JSON-ready package for the current readings, ordered by patient id."""
    living_objects = [
        {
            "breathrate": _rounded(reading.breath_rpm),
            "heartrate": _rounded(reading.heart_bpm),
            "isPresenceDetected": reading.status is not PatientStatus.NO_PATIENT,
        }
        for _, reading in sorted(readings.items())
    ]
    return {
        "isPresenceDetected": any(o["isPresenceDetected"] for o in living_objects),
        "livingObjects": living_objects,
    }


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description="Print radar vital signs as JSON.")
    parser.add_argument("cli_port")
    parser.add_argument("data_port")
    config = parser.add_mutually_exclusive_group(required=True)
    config.add_argument("--cfg", help="radar .cfg to send (once per board reset)")
    config.add_argument(
        "--no-config", action="store_true", help="board is already configured"
    )
    parser.add_argument(
        "--rate", type=_positive_float, default=1.0, help="prints per second"
    )
    parser.add_argument(
        "--stale-after",
        type=_positive_float,
        default=4.0,
        help="seconds without vitals before a person is dropped",
    )
    args = parser.parse_args()
    logging.basicConfig(  # logs to stderr
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    try:
        with VitalSignsSensor(
            args.cli_port,
            args.data_port,
            args.cfg,
            stale_after=args.stale_after,
            configure=not args.no_config,
        ) as sensor:
            while True:
                print(json.dumps(build_payload(sensor.latest())), flush=True)
                time.sleep(1.0 / args.rate)
    except KeyboardInterrupt:
        pass
    except (ConfigError, serial.SerialException, OSError) as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
