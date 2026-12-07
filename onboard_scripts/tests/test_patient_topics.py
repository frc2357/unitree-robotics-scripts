"""Tests for the pure helpers in patient_topics.py (no ROS, no sensor)."""
import pytest
from shared_lib.vital_signs_sensor import PatientStatus, VitalSigns

from patient_topics import (
    LOST,
    active_ids,
    patient_topic,
    rates_to_publish,
    split_patients,
    status_label,
)

def reading(heartRate=72.0, breathRate=15.0, status=PatientStatus.PRESENT, patientID=0):
    return VitalSigns(
        frame=1,
        patient_id=patientID,
        range_bin=10,
        status=status,
        heart_bpm=heartRate,
        breath_rpm=breathRate,
        timestamp=0.0,
    )


def testPatientTopicFormat():
    assert patient_topic("patients", 0, "heart_rate") == "patients/patient_0/heart_rate"
    assert patient_topic("patients", 12, "status") == "patients/patient_12/status"


def testPatientTopicButItStripsStraySlashesInPrefix():
    assert patient_topic("/patients/", 3, "status") == "patients/patient_3/status"


def testPatientTopicSegmentsThatNeverStartWithADigit():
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

def testSplitPatients(known, current, new, lost):
    assert split_patients(known, current) == (new, lost)


def testSplitPatientsThatAcceptsDictionaryKeys():
    assert split_patients({1}, {2: reading(patientID=2)}) == ([2], [1])


def testStatusLabels():
    assert status_label(PatientStatus.PRESENT) == "present"
    assert status_label(PatientStatus.HOLDING_BREATH) == "holding_breath"
    assert status_label(PatientStatus.NO_PATIENT) == "no_patient"
    assert status_label(None) == LOST == "lost"


def testRatesToPublishThatAreBothValid():
    assert rates_to_publish(reading(72.5, 15.0)) == {
        "heart_rate": 72.5,
        "breath_rate": 15.0,
    }


def testRatesToPublishThatSkipsMissingValues():
    assert rates_to_publish(reading(None, 15.0)) == {"breath_rate": 15.0}
    assert rates_to_publish(reading(72.0, None)) == {"heart_rate": 72.0}
    assert rates_to_publish(reading(None, None)) == {}


def testActiveIDsThatAreSorted():
    assert active_ids({3: reading(patientID=3), 0: reading(patientID=0)}) == [0, 3]
    assert active_ids({}) == []
