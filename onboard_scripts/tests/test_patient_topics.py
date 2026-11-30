"""Tests for the pure helpers in patient_topics.py (no ROS, no sensor)."""

import pytest
from patient_topics import (
    LOST,
    active_ids,
    patient_topic,
    rates_to_publish,
    split_patients,
    status_label,
)

from shared_lib.vital_signs_sensor import PatientStatus, VitalSigns


def reading(heart=72.0, breath=15.0, status=PatientStatus.PRESENT, pid=0):
    return VitalSigns(
        frame=1,
        patient_id=pid,
        range_bin=10,
        status=status,
        heart_bpm=heart,
        breath_rpm=breath,
        timestamp=0.0,
    )


def test_patient_topic_format():
    assert patient_topic("patients", 0, "heart_rate") == "patients/patient_0/heart_rate"
    assert patient_topic("patients", 12, "status") == "patients/patient_12/status"


def test_patient_topic_strips_stray_slashes_in_prefix():
    assert patient_topic("/patients/", 3, "status") == "patients/patient_3/status"


def test_patient_topic_segments_never_start_with_a_digit():
    # ROS topic name segments must not start with a digit.
    assert not any(
        seg[0].isdigit() for seg in patient_topic("p", 7, "status").split("/")
    )


@pytest.mark.parametrize(
    ("known", "current", "new", "lost"),
    [
        ([], [], [], []),
        ([], [1], [1], []),
        ([1], [], [], [1]),
        ([1, 2], [2, 3], [3], [1]),
        ([0, 1], [0, 1], [], []),
        ({2, 1}, {5, 3}, [3, 5], [1, 2]),  # results are sorted
    ],
)
def test_split_patients(known, current, new, lost):
    assert split_patients(known, current) == (new, lost)


def test_split_patients_accepts_dict_keys():
    assert split_patients({1}, {2: reading(pid=2)}) == ([2], [1])


def test_status_label():
    assert status_label(PatientStatus.PRESENT) == "present"
    assert status_label(PatientStatus.HOLDING_BREATH) == "holding_breath"
    assert status_label(PatientStatus.NO_PATIENT) == "no_patient"
    assert status_label(None) == LOST == "lost"


def test_rates_to_publish_both_valid():
    assert rates_to_publish(reading(72.5, 15.0)) == {
        "heart_rate": 72.5,
        "breath_rate": 15.0,
    }


def test_rates_to_publish_skips_missing_values():
    assert rates_to_publish(reading(None, 15.0)) == {"breath_rate": 15.0}
    assert rates_to_publish(reading(72.0, None)) == {"heart_rate": 72.0}
    assert rates_to_publish(reading(None, None)) == {}


def test_active_ids_sorted():
    assert active_ids({3: reading(pid=3), 0: reading(pid=0)}) == [0, 3]
    assert active_ids({}) == []
