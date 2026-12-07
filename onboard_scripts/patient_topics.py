from __future__ import annotations
from collections.abc import Iterable, Mapping
from shared_lib.vital_signs_sensor import PatientStatus, VitalSigns

# Status published for a patient we saw earlier but are no longer receiving vitals for.
Lost = "Lost"


def patientTopic(prefix: str, patientID: int, field: str) -> str:
    """Topic name for one field of one patient, e.g. patients/patient_0/heart_rate."""
    return f"{prefix.strip('/')}/patient_{patientID}/{field}"


def splitPatients(
    known: Iterable[int], current: Iterable[int]
) -> tuple[list[int], list[int]]:
    """Compare previously detected patient ids with the current ones.

    Returns (new, Lost): ids that just appeared and ids that just disappeared, each sorted.
    """
    knownSet, currentSet = set(known), set(current)

    return sorted(currentSet - knownSet), sorted(knownSet - currentSet)


def statusLabel(status: PatientStatus | None) -> str:
    """Status string for a patient; None (no fresh reading) means the patient was Lost."""
    return Lost if status is None else status.value


def ratesToPublish(reading: VitalSigns) -> dict[str, float]:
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


def activeIDs(readings: Mapping[int, VitalSigns]) -> list[int]:
    """Sorted ids of the patients currently detected."""
    return sorted(readings)