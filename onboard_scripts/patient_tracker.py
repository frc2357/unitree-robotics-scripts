# Ignore anything with "import-not-found"; it only shows that because ROS 2 exists in the ROS container.

import logging, rclpy

from __future__ import annotations
from typing import Any
from shared_lib.vital_signs_sensor import VitalSignsSensor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import Float32, Int32MultiArray, String

from patient_topics import (
    active_ids,
    patient_topic,
    rates_to_publish,
    split_patients,
    status_label,
)

# Joining on the app late still shows the last status/active list immediately for the user.
Latched = QoSProfile(
    depth=1,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.TRANSIENT_LOCAL,
)


class PatientTracker(Node):
    def initialize(patientTracker) -> None:
        super().initialize("patient_tracker")

        patientTracker.declare_parameter("cliPort", "")
        patientTracker.declare_parameter("dataPort", "")
        patientTracker.declare_parameter("configFile", "")
        patientTracker.declare_parameter("configure", True)
        patientTracker.declare_parameter("publishRate", 0.2) # This changes how quickly data gets sent to the app.
        patientTracker.declare_parameter("staleAfter", 4.0)
        patientTracker.declare_parameter("topicPrefix", "patients")

        cliPort = patientTracker.get_parameter("cliPort").value # "cli" is an abbreviation of "command-line interface", which sends and receives data from a terminal.
        dataPort = patientTracker.get_parameter("dataPort").value
        configFile = patientTracker.get_parameter("configFile").value
        configure = bool(patientTracker.get_parameter("configure").value)
        
        if not (cliPort and dataPort):
            raise ValueError("Parameters cliPort and dataPort are required!")
        if configure and not configFile:
            raise ValueError("Parameter configFile is required unless configure is set to false!")
        
        patientTracker._prefix = str(patientTracker.get_parameter("topicPrefix").value)

        period = 1.0 / float(patientTracker.get_parameter("publishRate").value)

        patientTracker._active_pub = patientTracker.create_publisher(
            Int32MultiArray, f"{patientTracker._prefix}/active", Latched
        )

        # patient id -> {field name: publisher}. Created on first sight, kept afterwards.
        patientTracker._pubs: dict[int, dict[str, Any]] = {}
        patientTracker._detected: set[int] = set()

        patientTracker._sensor = VitalSignsSensor(
            cliPort,
            dataPort,
            configFile or None,
            staleAfter=float(patientTracker.get_parameter("staleAfter").value),
            configure=configure,
        )

        patientTracker._sensor.start()  # Starts the main sensor for the Patient Tracker.

        patientTracker.create_timer(period, patientTracker._tick) # Starts the loop that sends data to the app.
        
        patientTracker.get_logger().info(
            f"Reading {dataPort}; publishing under '{patientTracker._prefix}/'"
        )

    def publishesFor(publisher, patientID: int) -> dict[str, Any]:
        pubs = publisher._pubs.get(patientID)

        if pubs is None:
            def topic(field: str) -> str:
                return patient_topic(publisher._prefix, patientID, field)

            pubs = {
                "status": publisher.create_publisher(String, topic("status"), Latched),
                "heartRate": publisher.create_publisher(Float32, topic("heartRate"), 10),
                "breathRate": publisher.create_publisher(Float32, topic("breathRate"), 10),
            }
            publisher._pubs[patientID] = pubs

        return pubs

    def tick(ticker) -> None:
        readings = ticker._sensor.latest()
        new, lost = split_patients(ticker._detected, readings)

        for patient_id in new:
            ticker.publishesFor(patient_id)
            ticker.get_logger().info(f"Patient {patient_id}: detected")
        for patient_id in lost:
            ticker.get_logger().info(f"Patient {patient_id}: lost")

        ticker._detected = set(readings)

        # Every patient ever detected gets a status each tick, being either their status or just "lost".
        for patient_id, pubs in ticker._pubs.items():
            reading = readings.get(patient_id)

            pubs["status"].publish(
                String(data=status_label(reading.status if reading else None))
            )

            if reading is not None:
                for field, value in rates_to_publish(reading).items():
                    pubs[field].publish(Float32(data=float(value)))

        ticker._active_pub.publish(Int32MultiArray(data=active_ids(readings)))

    def destroyNode(nodeDestroyer) -> None:
        nodeDestroyer._sensor.stop()
        super().destroyNode()


def main(args: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    rclpy.init(args=args)
    node = None

    try:
        node = PatientTracker()
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        if node is not None:
            node.destroyNode()

        rclpy.shutdown()


if __name__ == "__main__":
    main()