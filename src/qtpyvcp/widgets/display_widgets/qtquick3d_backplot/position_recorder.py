"""Reads where the tool is at a steady rate, however long a picture takes.

The plot is drawn by the thread that runs the screen. While that thread draws,
it cannot read the position, and the live trail would cut across every curve
the tool goes around in the meantime. The readings are therefore taken by a
thread of their own and collected here until the plot is ready for them.
"""

import threading
import time
from collections import deque, namedtuple

from qtpyvcp.utilities import logger

LOG = logger.getLogger(__name__)
# LinuxCNC refreshes its status once per [TASK] CYCLE_TIME, usually 10 ms.
READING_INTERVAL = 0.01
# Readings kept while the plot cannot take them: 10 seconds.
MAX_READINGS = 1000

Reading = namedtuple("Reading", "position joints line tool offset")


class PositionRecorder:
    """Collects the positions LinuxCNC reports, oldest first."""

    def __init__(self, stat, actual_position=True):
        """*stat* is a LinuxCNC status object that nothing else uses."""
        self._stat = stat
        self._position = "actual_position" if actual_position else "position"
        self._joints = ("joint_actual_position" if actual_position
                        else "joint_position")
        self._readings = deque(maxlen=MAX_READINGS)
        self._last = None
        self._ended = threading.Event()
        self._thread = None
        # Held while a position is read. Whoever holds it and reads LinuxCNC
        # gets a position that is newer than every reading collected so far.
        self.lock = threading.Lock()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="backplot-position", daemon=True)
            self._thread.start()

    def stop(self, *_):
        """End the thread and wait until it has made its last reading."""
        self._ended.set()
        if self._thread is not None:
            self._thread.join(1.0)

    def take(self):
        """The readings since the last call. Call it with the lock held."""
        readings = list(self._readings)
        self._readings.clear()
        return readings

    def read(self):
        """Read the position once; the same place twice is one reading."""
        with self.lock:
            stat = self._stat
            stat.poll()
            reading = Reading(
                tuple(getattr(stat, self._position)),
                tuple(getattr(stat, self._joints)),
                stat.motion_line, stat.tool_in_spindle, tuple(stat.tool_offset))
            if reading != self._last:
                self._last = reading
                self._readings.append(reading)

    def _run(self):
        due = time.monotonic()
        failed = False
        while not self._ended.wait(max(0.0, due - time.monotonic())):
            try:
                self.read()
                failed = False
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                # LinuxCNC is starting or closing.
                if not failed:
                    LOG.debug("position not read", exc_info=True)
                failed = True
            due = max(due + READING_INTERVAL, time.monotonic())
