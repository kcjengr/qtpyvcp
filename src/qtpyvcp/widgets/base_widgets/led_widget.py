from PySide6.QtCore import Qt, Slot, Property, QTimer, QSize
from PySide6.QtGui import QColor, QPainter, QRadialGradient, QBrush
from PySide6.QtWidgets import QWidget, QApplication
from qtpyvcp.widgets.base_widgets.base_widget import reset_to


class LEDWidget(QWidget):

    def __init__(self, parent=None):
        super(LEDWidget, self).__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._diamX = 0
        self._diamY = 0
        self._diameter = 30
        self._color = QColor("red")
        self._alignment = Qt.AlignmentFlag.AlignCenter
        self._state = True
        self._flashing = False
        self._flashRate = 200
        self._flashLit = True

        self._timer = QTimer()
        self._timer.timeout.connect(self._flash)

        self.setDiameter(self._diameter)

    def paintEvent(self, event):
        painter = QPainter()
        x = 0
        y = 0
        if self._alignment & Qt.AlignmentFlag.AlignLeft:
            x = 0
        elif self._alignment & Qt.AlignmentFlag.AlignRight:
            x = self.width() - self._diameter
        elif self._alignment & Qt.AlignmentFlag.AlignHCenter:
            x = (self.width() - self._diameter) / 2
        elif self._alignment & Qt.AlignmentFlag.AlignJustify:
            x = 0

        if self._alignment & Qt.AlignmentFlag.AlignTop:
            y = 0
        elif self._alignment & Qt.AlignmentFlag.AlignBottom:
            y = self.height() - self._diameter
        elif self._alignment & Qt.AlignmentFlag.AlignVCenter:
            y = (self.height() - self._diameter) / 2

        gradient = QRadialGradient(x + self._diameter / 2, y + self._diameter / 2,
                                   self._diameter * 0.3, self._diameter * 0.1, self._diameter * 0.1)
        gradient.setColorAt(0, Qt.white)

        # ensure the border/halo is same color as gradient
        draw_color = QColor(self._color)

        # flashing does not change the state, so the light is right when it stops
        flashing = self._flashRate > 0 and self._flashing
        lit = self._flashLit if flashing else self._state

        if not lit:
            # cut to black @ 70% for darker effect
            draw_color = QColor(Qt.black)

        if not self.isEnabled():
            draw_color.setAlpha(30)

        pen_color = draw_color
        gradient.setColorAt(0.7, draw_color)

        painter.begin(self)
        brush = QBrush(gradient)
        painter.setPen(pen_color)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(brush)
        painter.drawEllipse(int(x) + 1, int(y) + 1, int(self._diameter) - 2, int(self._diameter) - 2)

        if flashing:
            self._timer.start(self._flashRate)
        else:
            self._timer.stop()

        painter.end()

    def minimumSizeHint(self):
        return QSize(self._diameter, self._diameter)

    def sizeHint(self):
        return QSize(self._diameter, self._diameter)

    def getDiameter(self):
        return self._diameter

    @Slot(int)
    def setDiameter(self, value):
        self._diameter = value
        self.adjustSize()
        self.update()

    def getColor(self):
        return self._color

    @Slot(QColor)
    def setColor(self, value):
        self._color = value
        self._disabledColor = QColor(self._color)
        self._disabledColor.setAlpha(30)
        self.update()

    def getAlignment(self):
        return self._alignment

    @Slot(Qt.Alignment)
    def setAlignment(self, value):
        self._alignment = value
        self.update()

    def getState(self):
        return self._state

    @Slot(bool)
    def setState(self, value):
        self._state = value
        self.update()

    @Slot()
    def toggleState(self):
        self._state = not self._state
        self.update()

    def _flash(self):
        self._flashLit = not self._flashLit
        self.update()

    def isFlashing(self):
        return self._flashing

    @Slot(bool)
    def setFlashing(self, value):
        self._flashing = value
        self.update()

    def getFlashRate(self):
        return self._flashRate

    @Slot(int)
    def setFlashRate(self, value):
        self._flashRate = value
        self.update()

    @Slot()
    def startFlashing(self):
        self.setFlashing(True)

    @Slot()
    def stopFlashing(self):
        self.setFlashing(False)

    diameter = Property(int, getDiameter, setDiameter, freset=reset_to('diameter', 30))
    color = Property(QColor, getColor, setColor, freset=reset_to('color', lambda self: QColor('red')))
    alignment = Property(Qt.Alignment, getAlignment, setAlignment, freset=reset_to('alignment', Qt.AlignmentFlag.AlignCenter))
    state = Property(bool, getState, setState, freset=reset_to('state', True))
    flashing = Property(bool, isFlashing, setFlashing, freset=reset_to('flashing', False))
    flashRate = Property(int, getFlashRate, setFlashRate, freset=reset_to('flashRate', 200))

if __name__ == "__main__":

    import sys

    app = QApplication(sys.argv)
    led = LEDWidget()
    # led.setState(False)
    led.setColor(QColor('green'))
    led.setDiameter(16)
    led.show()
    sys.exit(app.exec())
