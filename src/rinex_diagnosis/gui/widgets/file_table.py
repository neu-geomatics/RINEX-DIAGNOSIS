from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget


class FileTable(QTableWidget):
    def __init__(
        self,
        headers: list[str],
        parent=None,
    ) -> None:
        super().__init__(parent)

        self.setColumnCount(len(headers))
        self.setHorizontalHeaderLabels(headers)

        self.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )

        self.setAlternatingRowColors(True)
        self.setShowGrid(True)

        header = self.horizontalHeader()
        header.setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        header.setStretchLastSection(True)

        if headers:
            self.setColumnWidth(0, 400)
