"""Tests for the JSON package built by patient_printer.py (no sensor)."""

from __future__ import annotations

from patient_printer import build_payload

from shared_lib.vital_signs_sensor import PatientStatus, VitalSigns


def reading(
    heart: float | None, breath: float | None, status: PatientStatus, pid: int = 0
) -> VitalSigns:
    return VitalSigns(
        frame=1,
        patient_id=pid,
        range_bin=10,
        status=status,
        heart_bpm=heart,
        breath_rpm=breath,
        timestamp=0.0,
    )


def test_nobody_detected() -> None:
    assert build_payload({}) == {"isPresenceDetected": False, "livingObjects": []}


def test_present_and_holding_breath_ordered_by_id() -> None:
    readings = {
        1: reading(80.0, None, PatientStatus.HOLDING_BREATH, pid=1),
        0: reading(72.4000015, 15.2, PatientStatus.PRESENT),
    }
    assert build_payload(readings) == {
        "isPresenceDetected": True,
        "livingObjects": [
            {"breathrate": 15.2, "heartrate": 72.4, "isPresenceDetected": True},
            {"breathrate": None, "heartrate": 80.0, "isPresenceDetected": True},
        ],
    }


def test_tracked_but_no_patient_is_not_presence() -> None:
    assert build_payload({0: reading(None, None, PatientStatus.NO_PATIENT)}) == {
        "isPresenceDetected": False,
        "livingObjects": [
            {"breathrate": None, "heartrate": None, "isPresenceDetected": False}
        ],
    }
