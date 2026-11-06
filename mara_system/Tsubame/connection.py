# Tsubame/connection.py
"""
Manages the serial connection to the Arduino.
Both the scan and calibration sketches use 9600 baud.
"""

import serial
import time


class TsubameConnection:
    """
    Opens and holds the serial port to the Tsubame Arduino.

    Usage:
        conn = TsubameConnection("COM3")
        conn.open()
        conn.send("scan_select,...")
        conn.close()

    Or as a context manager:
        with TsubameConnection("COM3") as conn:
            conn.send(...)
    """

    def __init__(self, port: str, baud_rate: int = 9600, reset_delay: float = 2.0):
        self.port = port
        self.baud_rate = baud_rate
        self.reset_delay = reset_delay  # seconds to wait for Arduino to reset after connect
        self._ser: serial.Serial | None = None

    def open(self):
        """Open the serial port and wait for the Arduino to finish resetting."""
        self._ser = serial.Serial(self.port, self.baud_rate, timeout=2)
        time.sleep(self.reset_delay)

    def close(self):
        if self._ser and self._ser.is_open:
            self._ser.close()

    def send(self, command: str):
        """Send a newline-terminated command string to the Arduino."""
        if not self._ser or not self._ser.is_open:
            raise RuntimeError("Serial port is not open. Call open() first.")
        if not command.endswith("\n"):
            command += "\n"
        self._ser.write(command.encode())

    def ping(self, timeout: float = 2.0) -> bool:
        """
        Send "ping" and check for a "pong" reply from the Arduino.

        Requires firmware that understands "ping" (Tsubame_Firmware.ino).
        Returns True if "pong" was received within `timeout` seconds.
        """
        if not self._ser or not self._ser.is_open:
            raise RuntimeError("Serial port is not open. Call open() first.")

        original_timeout = self._ser.timeout
        self._ser.timeout = timeout
        try:
            self._ser.reset_input_buffer()
            self.send("ping")
            return self.readline() == "pong"
        finally:
            self._ser.timeout = original_timeout

    def readline(self) -> str:
        """Read one line from the Arduino (blocking, respects timeout)."""
        if not self._ser:
            raise RuntimeError("Serial port is not open.")
        return self._ser.readline().decode("utf-8").strip()

    def read_until(self, sentinel: str) -> list[str]:
        """
        Read lines from the Arduino until a line containing `sentinel` is received.
        Returns all lines received (including the sentinel line).
        """
        lines = []
        while True:
            line = self.readline()
            if line:
                lines.append(line)
            if sentinel in line:
                break
        return lines

    # ── context manager support ──────────────────────────────────────────────
    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *_):
        self.close()
