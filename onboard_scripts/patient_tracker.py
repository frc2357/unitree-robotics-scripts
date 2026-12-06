#!/usr/bin/env python3
"""patient_tracker - publish per-patient heart / breath rate from the TI AWR6843AOP EVM.

Reads the board with shared_lib.vital_signs_sensor and publishes plain std_msgs topics
(works through rosbridge with no custom message package):

    patients/active                    std_msgs/Int32MultiArray  ids detected right now
    patients/patient_<id>/status       std_msgs/String           present | holding_breath |
                                                                 no_patient | lost
    patients/patient_<id>/heart_rate   std_msgs/Float32          bpm (only when valid)
    patients/patient_<id>/breath_rate  std_msgs/Float32          breaths/min (only when valid)

How to tell a patient is gone: a patient whose track the radar stops reporting (about 1 s) drops out of
`patients/active` and their `status` becomes "lost". Status is published every tick for every
patient ever seen (so a subscriber that connects late, e.g. through rosbridge, still gets an
authoritative state within one period), and `status` / `active` are also latched
(transient_local) for native ROS subscribers. Rate topics simply stop updating when a
patient is lost. Topics for a patient are created the first time they are seen.

Run (needs rclpy, pyserial, and shared_lib importable, e.g. PYTHONPATH=<repo root>):
  python3 patient_tracker.py --ros-args \\
      -p cli_port:=/dev/ttyUSB0 -p data_port:=/dev/ttyUSB1 -p cfg_file:=vital_signs_AOP_2m.cfg

Parameters: cli_port, data_port (required); cfg_file (required unless configure:=false);
configure (default true); publish_rate (Hz, default 1.0); stale_after (s, default 4.0);
topic_prefix (default "patients").

The board accepts only ONE configuration per reset; sending it again hangs the board until its
reset button is pressed. So: press reset, run once with configure:=true (the default), and for
every later run pass `-p configure:=false` (no cfg_file needed). If the board is silent the node
logs a warning, and configuring a hung board fails immediately with a "press reset" error.
"""

from __future__ import annotations

import logging
from typing import Any

import rclpy  # type: ignore[import-not-found]  # ROS 2 only exists in the ROS container
from patient_topics import (
    active_ids,
    patient_topic,
    rates_to_publish,
    split_patients,
    status_label,
)
from rclpy.node import Node  # type: ignore[import-not-found]
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy  # type: ignore[import-not-found]
from std_msgs.msg import Float32, Int32MultiArray, String  # type: ignore[import-not-found]

from shared_lib.vital_signs_sensor import VitalSignsSensor

# Late-joining native subscribers get the last status / active list immediately.
LATCHED = QoSProfile(
    depth=1,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.TRANSIENT_LOCAL,
)


class PatientTracker(Node):
    def __init__(self) -> None:
        super().__init__("patient_tracker")
        self.declare_parameter("cli_port", "")
        self.declare_parameter("data_port", "")
        self.declare_parameter("cfg_file", "")
        self.declare_parameter("configure", True)
        self.declare_parameter("publish_rate", 1.0)
        self.declare_parameter("stale_after", 4.0)
        self.declare_parameter("topic_prefix", "patients")

        cli_port = self.get_parameter("cli_port").value
        data_port = self.get_parameter("data_port").value
        cfg_file = self.get_parameter("cfg_file").value
        configure = bool(self.get_parameter("configure").value)
        if not (cli_port and data_port):
            raise ValueError("parameters cli_port and data_port are required")
        if configure and not cfg_file:
            raise ValueError("parameter cfg_file is required unless configure:=false")
        self._prefix = str(self.get_parameter("topic_prefix").value)
        period = 1.0 / float(self.get_parameter("publish_rate").value)

        self._active_pub = self.create_publisher(
            Int32MultiArray, f"{self._prefix}/active", LATCHED
        )
        # patient id -> {field name: publisher}. Created on first sight, kept afterwards.
        self._pubs: dict[int, dict[str, Any]] = {}
        self._detected: set[int] = set()

        self._sensor = VitalSignsSensor(
            cli_port,
            data_port,
            cfg_file or None,
            stale_after=float(self.get_parameter("stale_after").value),
            configure=configure,
        )
        self._sensor.start()  # raises immediately on a port or cfg problem
        self.create_timer(period, self._tick)
        self.get_logger().info(
            f"Reading {data_port}; publishing under '{self._prefix}/'"
        )

    def _publishers_for(self, patient_id: int) -> dict[str, Any]:
        pubs = self._pubs.get(patient_id)
        if pubs is None:

            def topic(field: str) -> str:
                return patient_topic(self._prefix, patient_id, field)

            pubs = {
                "status": self.create_publisher(String, topic("status"), LATCHED),
                "heart_rate": self.create_publisher(Float32, topic("heart_rate"), 10),
                "breath_rate": self.create_publisher(Float32, topic("breath_rate"), 10),
            }
            self._pubs[patient_id] = pubs
        return pubs

    def _tick(self) -> None:
        readings = self._sensor.latest()
        new, lost = split_patients(self._detected, readings)
        for pid in new:
            self._publishers_for(pid)
            self.get_logger().info(f"patient_{pid} detected")
        for pid in lost:
            self.get_logger().info(f"patient_{pid} lost")
        self._detected = set(readings)

        # Every patient ever seen gets a status each tick: their status, or "lost".
        for pid, pubs in self._pubs.items():
            reading = readings.get(pid)
            pubs["status"].publish(
                String(data=status_label(reading.status if reading else None))
            )
            if reading is not None:
                for field, value in rates_to_publish(reading).items():
                    pubs[field].publish(Float32(data=float(value)))

        self._active_pub.publish(Int32MultiArray(data=active_ids(readings)))

    def destroy_node(self) -> None:
        self._sensor.stop()
        super().destroy_node()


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
            node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
