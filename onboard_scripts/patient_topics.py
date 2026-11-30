"""Pure helpers for patient_tracker.py (no ROS imports, so they are easy to unit test).

Topic layout published by patient_tracker (prefix defaults to "patients"):

    <prefix>/active                  Int32MultiArray  ids of patients detected right now
    <prefix>/patient_<id>/status     String           present | holding_breath | no_patient | lost
    <prefix>/patient_<id>/heart_rate Float32          bpm, only published when a valid value exists
    <prefix>/patient_<id>/breath_rate Float32         breaths/min, only published when valid

"patient_<id>" rather than just "<id>" because ROS topic name segments cannot start with a digit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from shared_lib.vital_signs_sensor import PatientStatus, VitalSigns

# Status published for a patient we saw earlier but are no longer receiving vitals for.
LOST = "lost"


def patient_topic(prefix: str, patient_id: int, field: str) -> str:
    """Topic name for one field of one patient, e.g. patients/patient_0/heart_rate."""
    return f"{prefix.strip('/')}/patient_{patient_id}/{field}"


def split_patients(
    known: Iterable[int], current: Iterable[int]
) -> tuple[list[int], list[int]]:
    """Compare previously detected patient ids with the current ones.

    Returns (new, lost): ids that just appeared and ids that just disappeared, each sorted.
    """
    known_set, current_set = set(known), set(current)
    return sorted(current_set - known_set), sorted(known_set - current_set)


def status_label(status: PatientStatus | None) -> str:
    """Status string for a patient; None (no fresh reading) means the patient was lost."""
    return LOST if status is None else status.value


def rates_to_publish(reading: VitalSigns) -> dict[str, float]:
    """The rate fields that have a valid value, keyed by topic field name.

    A rate is left out (not published as 0 or NaN) when the sensor has no valid estimate,
    e.g. still updating or the patient is holding their breath. The status topic says why.
    """
    rates: dict[str, float] = {}
    if reading.heart_bpm is not None:
        rates["heart_rate"] = reading.heart_bpm
    if reading.breath_rpm is not None:
        rates["breath_rate"] = reading.breath_rpm
    return rates


def active_ids(readings: Mapping[int, VitalSigns]) -> list[int]:
    """Sorted ids of the patients currently detected."""
    return sorted(readings)
