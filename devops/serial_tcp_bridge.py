#!/usr/bin/env python3
"""serial_tcp_bridge - expose local serial ports over TCP.

Containers on macOS run in a Linux VM that cannot see the Mac's USB serial devices. Run this
on the Mac, then point the container at `socket://host.containers.internal:<tcp port>`
(podman; `host.docker.internal` for Docker). pyserial, and so shared_lib, accepts those URLs.

Example for the AWR6843AOP EVM (CLI port @115200, data port @921600):

  uv run python devops/serial_tcp_bridge.py \\
      /dev/cu.usbserial-0136FEBF0:115200:5001 /dev/cu.usbserial-0136FEBF1:921600:5002

Each argument is SERIAL_PORT:BAUD:TCP_PORT. One TCP client per port at a time; when a client
disconnects the serial port stays open and the next client can connect. Serial data arriving
while no client is connected is dropped. Listens on 127.0.0.1 only unless --host is given
(the serial ports are unauthenticated, so avoid exposing them to your network).
"""

from __future__ import annotations

import argparse
import logging
import socket
import threading

import serial

log = logging.getLogger("serial_tcp_bridge")


def parse_mapping(text: str) -> tuple[str, int, int]:
    """'PORT:BAUD:TCPPORT' -> (port, baud, tcp_port). The port path may itself contain ':'."""
    port, baud, tcp = text.rsplit(":", 2)
    return port, int(baud), int(tcp)


class Bridge:
    def __init__(self, port: str, baud: int, tcp_port: int, host: str) -> None:
        self.name = f"{port}@{baud}->tcp/{tcp_port}"
        self.ser = serial.Serial(port, baud, timeout=0.2)
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((host, tcp_port))
        self.server.listen(1)
        self.client: socket.socket | None = None
        self.lock = threading.Lock()

    def run(self) -> None:
        threading.Thread(target=self._serial_to_tcp, daemon=True).start()
        log.info("%s: listening", self.name)
        while True:
            conn, addr = self.server.accept()
            log.info("%s: client %s connected", self.name, addr[0])
            with self.lock:
                self.client = conn
            self._tcp_to_serial(conn)
            with self.lock:
                self.client = None
            conn.close()
            log.info("%s: client disconnected", self.name)

    def _tcp_to_serial(self, conn: socket.socket) -> None:
        while True:
            try:
                data = conn.recv(4096)
            except OSError:
                return
            if not data:
                return
            self.ser.write(data)

    def _serial_to_tcp(self) -> None:
        while True:
            data = self.ser.read(4096)  # returns after the timeout even if empty
            if not data:
                continue
            with self.lock:
                client = self.client
            if client is not None:
                try:
                    client.sendall(data)
                except OSError:
                    pass  # the reader side notices the disconnect


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("mappings", nargs="+", metavar="SERIAL_PORT:BAUD:TCP_PORT")
    p.add_argument(
        "--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)"
    )
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    bridges = [Bridge(*parse_mapping(m), host=args.host) for m in args.mappings]
    for b in bridges[1:]:
        threading.Thread(target=b.run, daemon=True).start()
    try:
        bridges[0].run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
