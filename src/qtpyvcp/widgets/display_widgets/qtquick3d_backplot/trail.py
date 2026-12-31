"""The finished part of the live trail.

Only the end of the trail at the tool changes. What lies behind it is handed
over here in sections that are never touched again, so the whole trail can stay
on the plot without making the next picture slower to prepare.
"""

import numpy as np
from PySide6.QtCore import QAbstractListModel, QByteArray, QModelIndex, Qt

from .geometry import LineGeometry

# In a very long trail so many finished sections are joined into one, as every
# section is one more thing to draw. A shorter trail has few of them and loses
# its far end in smaller steps without this.
JOINED_SECTIONS = 10
JOIN_ABOVE_LINES = 200000


class TrailSectionModel(QAbstractListModel):
    """QML list model with one line ``Model`` per finished section."""

    GeometryRole = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sections = []

    def rowCount(self, parent=None):
        if parent is not None and parent.isValid():
            return 0
        return len(self._sections)

    def roleNames(self):
        return {self.GeometryRole: QByteArray(b"geometry")}

    def data(self, index, role):
        if (role != self.GeometryRole or not index.isValid()
                or not 0 <= index.row() < len(self._sections)):
            return None
        return self._sections[index.row()]

    def sections(self):
        return tuple(self._sections)

    def append(self, points, limit):
        """Add a section; *points* are segment ends in scene coordinates. The
        oldest sections go once *limit* lines are left without them."""
        self._insert(points)
        self.trim(limit)
        if limit <= JOIN_ABOVE_LINES:
            return
        newest = self._sections[-JOINED_SECTIONS:]
        if (len(newest) == JOINED_SECTIONS
                and not any(section.joined for section in newest)):
            self._remove(len(self._sections) - JOINED_SECTIONS, JOINED_SECTIONS)
            self._insert(np.frombuffer(
                b"".join(bytes(section.vertexData()) for section in newest),
                dtype=np.float32), joined=True)

    def trim(self, limit):
        """Drop the oldest sections, as long as *limit* lines are left."""
        lines = sum(section.lines for section in self._sections)
        count = 0
        for section in self._sections:
            if lines - section.lines < limit:
                break
            lines -= section.lines
            count += 1
        if count:
            self._remove(0, count)

    def _insert(self, points, joined=False):
        section = LineGeometry()
        section.setParent(self)
        section.replace(points)
        section.lines = np.size(points) // 6
        section.joined = joined
        row = len(self._sections)
        self.beginInsertRows(QModelIndex(), row, row)
        self._sections.append(section)
        self.endInsertRows()

    def _remove(self, row, count):
        removed = self._sections[row:row + count]
        self.beginRemoveRows(QModelIndex(), row, row + count - 1)
        del self._sections[row:row + count]
        self.endRemoveRows()
        # QML keeps every geometry it was handed alive.
        for section in removed:
            section.deleteLater()

    def clear(self):
        if self._sections:
            self._remove(0, len(self._sections))
