"""A dock title that reserves the window actions when space is tight."""

from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QWidget


MIN_PANEL_WIDTH = 64


class DockHeader(QWidget):
    def __init__(self):
        super().__init__()
        self.setProperty('skinRole', 'dock-header')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(4)

        # Clip the leading controls inside their own area so they cannot cover
        # the dock and close buttons or dictate the width of the whole column.
        leading = QWidget()
        leading.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.controls = QHBoxLayout(leading)
        self.controls.setContentsMargins(0, 0, 0, 0)
        self.controls.setSpacing(layout.spacing())
        layout.addWidget(leading, 1)
