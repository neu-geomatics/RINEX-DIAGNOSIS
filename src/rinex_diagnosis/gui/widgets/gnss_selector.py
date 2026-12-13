from PySide6.QtWidgets import QCheckBox, QGridLayout, QWidget


class GnssSelector(QWidget):
    SYSTEMS = (
        "GPS",
        "GLONASS",
        "GALILEO",
        "BEIDOU-2",
        "BEIDOU-3",
        "QZSS",
        "IRNSS",
    )
    # Text shown on a check box when it differs from the internal system name.
    # The modules keep using the internal names from SYSTEMS.
    DISPLAY_NAMES = {"IRNSS": "NavIC"}

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.checkboxes: dict[str, QCheckBox] = {}

        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(2)

        for index, system in enumerate(self.SYSTEMS):
            checkbox = QCheckBox(self.DISPLAY_NAMES.get(system, system))
            checkbox.setChecked(True)

            self.checkboxes[system] = checkbox

            row = index % 4
            column = index // 4
            layout.addWidget(checkbox, row, column)

    def selected_systems(self) -> list[str]:
        return [
            system
            for system, checkbox in self.checkboxes.items()
            if checkbox.isChecked()
        ]
