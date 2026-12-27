import os

from PySide6.QtWidgets import QPushButton
from PySide6.QtCore import Qt, Slot, Property, Signal, QSize
from PySide6.QtGui import QColor

from qtpyvcp.utilities.obj_status import HALStatus
from qtpyvcp.widgets.base_widgets.led_widget import LEDWidget
from qtpyvcp.widgets.base_widgets.base_widget import reset_to

IN_DESIGNER = os.getenv('DESIGNER') != None

hal_status = HALStatus()


class HALLEDButton(QPushButton):
    """HAL Led Button

    Button for displaying HAL pin values.

    """
    def __init__(self, parent=None):
        super(HALLEDButton, self).__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._alignment = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop
        self._pin_name = ''
        self._flash_pin_name = ''
        # self.setCheckable(True)
        self.led = LEDWidget(self)
        self.led.setDiameter(14)
        # self.toggled.connect(self.updateState)
        # self.updateState()
        self.placeLed()

    def placeLed(self):
        x = 0
        y = 0
        alignment = self._alignment
        ledDiameter = self.led.getDiameter()
        halfLed = ledDiameter / 2
        quarterLed = ledDiameter /4 # cheap hueristic to avoid borders

        if alignment & Qt.AlignmentFlag.AlignLeft:
            x = quarterLed
        elif alignment & Qt.AlignmentFlag.AlignRight:
            x = self.width() - ledDiameter - quarterLed
        elif alignment & Qt.AlignmentFlag.AlignHCenter:
            x = (self.width()/2) - halfLed
        elif alignment & Qt.AlignmentFlag.AlignJustify:
            x = 0

        if alignment & Qt.AlignmentFlag.AlignTop:
            y = quarterLed
        elif alignment & Qt.AlignmentFlag.AlignBottom:
            y = self.height() - ledDiameter - quarterLed
        elif alignment & Qt.AlignmentFlag.AlignVCenter:
            y = self.height()/2 - halfLed
        # print(x, y)
        self.led.move(int(x), int(y))
        self.updateGeometry()

    def resizeEvent(self, event):
        self.placeLed()

    def update(self):
        self.placeLed()
        super(HALLEDButton, self).update()

    def updateState(self, state):
        self.led.setState(state)

    def updateFlashing(self, flashing):
        self.led.setFlashing(flashing)

    def sizeHint(self):
        return QSize(80, 30)

    def getLedDiameter(self):
        return self.led.getDiameter()

    @Slot(int)
    def setLedDiameter(self, value):
        self.led.setDiameter(value)
        self.placeLed()

    def getLedColor(self):
        return self.led.getColor()

    @Slot(QColor)
    def setLedColor(self, value):
        self.led.setColor(value)

    def getAlignment(self):
        return self._alignment

    @Slot(Qt.Alignment)
    def setAlignment(self, value):
        self._alignment = Qt.Alignment(value)
        self.update()

    diameter = Property(int, getLedDiameter, setLedDiameter, freset=reset_to('diameter', 14))
    color = Property(QColor, getLedColor, setLedColor, freset=reset_to('color', lambda self: QColor('red')))
    alignment = Property(Qt.Alignment, getAlignment, setAlignment, freset=reset_to('alignment', Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop))

    @Property(str, freset=reset_to('flashPinName', ''))
    def flashPinName(self):
        """The `actionName` property for setting the action the button
            should trigger from within QtDesigner.

        Returns:
            str : The action name.
        """
        return self._flash_pin_name

    @flashPinName.setter
    def flashPinName(self, flash_pin_name):
        """Sets the name of the action the button should trigger and
            binds the widget to that action.

        Args:
            action_name (str) : A fully qualified action name.
        """
        self._flash_pin_name = flash_pin_name
        if IN_DESIGNER:  # no HAL to look the pin up in
            return
        try:
            hal_pin = hal_status.getHALPin(flash_pin_name)
        except ValueError:
            return
        hal_pin.connect(self.updateFlashing)
        # The pin only reports changes, so start from what it is now.
        self.updateFlashing(hal_pin.value)


    @Property(str, freset=reset_to('pinName', ''))
    def pinName(self):
        """The `actionName` property for setting the action the button
            should trigger from within QtDesigner.

        Returns:
            str : The action name.
        """
        return self._pin_name

    @pinName.setter
    def pinName(self, pin_name):
        """Sets the name of the action the button should trigger and
            binds the widget to that action.

        Args:
            action_name (str) : A fully qualified action name.
        """
        self._pin_name = pin_name
        if IN_DESIGNER:  # no HAL to look the pin up in
            return
        try:
            hal_pin = hal_status.getHALPin(pin_name)
        except ValueError:
            return
        hal_pin.connect(self.updateState)
        # The pin only reports changes, so show what it is now.
        self.updateState(hal_pin.value)
