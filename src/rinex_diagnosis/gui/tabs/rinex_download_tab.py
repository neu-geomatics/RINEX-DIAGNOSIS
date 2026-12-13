"""RINEX Download controls adapted from the supplied MATLAB downloader."""

import threading
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QDate, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.CddisCredentialManager import CddisCredentialManager
from rinex_diagnosis.curlDownloader import CurlDownloader
from rinex_diagnosis.rinex_download import (
    DownloadResult,
    DownloadSettings,
    parse_stations,
    requested_days,
    run_downloads,
    station_file_text,
)


class _DownloadWorker(QThread):
    update = Signal(object)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, settings, stations, start, end, parent=None):
        super().__init__(parent)
        self.settings, self.stations, self.start_date, self.end_date = (
            settings,
            stations,
            start,
            end,
        )
        self.cancel = threading.Event()

    def run(self):
        try:
            result = run_downloads(
                self.settings,
                self.stations,
                self.start_date,
                self.end_date,
                self.cancel,
                self.update.emit,
            )
            self.completed.emit(result)
        except Exception as error:
            self.failed.emit(str(error))


class RinexDownloadTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._worker = None
        self._rows = {}
        self._completed = set()
        layout = QHBoxLayout(self)
        inputs = QWidget()
        inputs.setFixedWidth(255)
        form = QVBoxLayout(inputs)
        form.setContentsMargins(0, 0, 0, 0)
        form.addWidget(QLabel("Station IDs (first 4 characters)"))
        self.station_input = QPlainTextEdit()
        self.station_input.setPlaceholderText(
            "NICO ABMF\nSeparate IDs with spaces, commas or lines."
        )
        self.station_input.setMaximumHeight(110)
        form.addWidget(self.station_input)
        self.load_button = QPushButton("Load Station List")
        self.load_button.clicked.connect(self.load_stations)
        form.addWidget(self.load_button)
        self.clear_button = QPushButton("Clear List")
        self.clear_button.clicked.connect(self.clear_list)
        form.addWidget(self.clear_button)
        dates = QFormLayout()
        self.start_date = QDateEdit(QDate.currentDate())
        self.end_date = QDateEdit(QDate.currentDate())
        for widget in (self.start_date, self.end_date):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd")
        dates.addRow("Start date", self.start_date)
        dates.addRow("End date", self.end_date)
        form.addLayout(dates)
        form.addWidget(QLabel("Output folder"))
        self.output_folder = QLineEdit()
        form.addWidget(self.output_folder)
        self.browse_button = QPushButton("Browse...")
        self.browse_button.clicked.connect(self.browse_folder)
        form.addWidget(self.browse_button)
        description = QLabel(
            "Daily RINEX 3/4 (any sampling interval)\n\n"
            "Search order:\nCDDIS → Garner → EPN → IGN"
        )
        description.setWordWrap(True)
        form.addWidget(description)
        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setToolTip(
            "Download station/day requests concurrently using separate processes."
        )
        form.addWidget(self.parallel_checkbox)
        self.start_button = QPushButton("START DOWNLOAD")
        self.start_button.setMinimumHeight(42)
        self.start_button.clicked.connect(self.start_download)
        form.addWidget(self.start_button)
        self.stop_button = QPushButton("Terminate Process")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_download)
        form.addWidget(self.stop_button)
        form.addStretch()
        layout.addWidget(inputs)
        results = QVBoxLayout()
        self.file_table = QTableWidget(0, 5)
        self.file_table.setHorizontalHeaderLabels(
            ["Station", "Date", "Archive", "Status", "Progress"]
        )
        self.file_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.file_table.horizontalHeader().setStretchLastSection(True)
        results.addWidget(self.file_table, 3)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat("Ready")
        results.addWidget(self.progress)
        self.status_text = QPlainTextEdit()
        self.status_text.setReadOnly(True)
        self.status_text.setMaximumBlockCount(1500)
        self.status_text.setPlainText("RINEX downloader ready.")
        results.addWidget(self.status_text, 1)
        layout.addLayout(results, 1)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_before_exit)

    def clear_list(self):
        if self._worker is not None:
            return
        self.station_input.clear()
        self.file_table.setRowCount(0)
        self._rows.clear()
        self._completed.clear()
        self.status_text.clear()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat("Ready")

    def load_stations(self):
        filename, _ = QFileDialog.getOpenFileName(
            self, "Load Station List", "", "Station lists (*.txt *.csv *.xlsx);;All files (*)"
        )
        if filename:
            try:
                stations = parse_stations(station_file_text(filename))
                self.station_input.setPlainText(" ".join(stations))
            except Exception as error:
                QMessageBox.warning(self, "Station List", str(error))

    def browse_folder(self):
        directory = QFileDialog.getExistingDirectory(self, "Select Download Folder")
        if directory:
            self.output_folder.setText(directory)

    def _set_running(self, running):
        for widget in (
            self.station_input,
            self.load_button,
            self.clear_button,
            self.start_date,
            self.end_date,
            self.output_folder,
            self.browse_button,
            self.parallel_checkbox,
            self.start_button,
        ):
            widget.setEnabled(not running)
        self.stop_button.setEnabled(running)

    def start_download(self):
        if self._worker is not None:
            return
        try:
            stations = parse_stations(self.station_input.toPlainText())
            prefixes = {s for s in stations if len(s) == 4}
            stations = [s for s in stations if len(s) == 4 or s[:4] not in prefixes]
            start, end = self.start_date.date().toPython(), self.end_date.date().toPython()
            days = list(requested_days(start, end))
            if not self.output_folder.text().strip():
                raise ValueError("Select an output folder.")
            output = Path(self.output_folder.text().strip()).expanduser().resolve()
            output.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "RINEX Download", str(error))
            return
        # Reuse the existing application credential setup for HTTPS fallback only.
        CddisCredentialManager.TryEnsureNetrc()
        settings = DownloadSettings(
            str(output), self.parallel_checkbox.isChecked(), CurlDownloader.FindNetrcPath() or ""
        )
        self._rows.clear()
        self._completed.clear()
        self.file_table.setRowCount(0)
        for day in days:
            for station in stations:
                row = self.file_table.rowCount()
                self.file_table.insertRow(row)
                self._rows[(station, day)] = row
                for col, text in enumerate((station, day.isoformat(), "", "Waiting")):
                    self.file_table.setItem(row, col, QTableWidgetItem(text))
                bar = QProgressBar()
                bar.setValue(0)
                bar.setFormat("Waiting")
                self.file_table.setCellWidget(row, 4, bar)
        self.progress.setRange(0, len(self._rows))
        self.progress.setValue(0)
        self.progress.setFormat("%v / %m requests completed")
        self.status_text.setPlainText("Searching CDDIS → Garner → EPN → IGN.")
        self._set_running(True)
        worker = _DownloadWorker(settings, stations, start, end, self)
        self._worker = worker
        worker.update.connect(self._update)
        worker.completed.connect(self._download_completed)
        worker.failed.connect(self._download_failed)
        worker.finished.connect(self._finished)
        worker.start()

    def _update(self, event):
        if isinstance(event, DownloadResult):
            key = event.station, event.day
            row = self._rows[key]
            self._completed.add(key)
            self.file_table.item(row, 2).setText(event.archive)
            self.file_table.item(row, 3).setText(event.status)
            self.file_table.item(row, 3).setToolTip(event.filename + "\n" + event.detail)
            bar = self.file_table.cellWidget(row, 4)
            bar.setRange(0, 100)
            bar.setValue(100 if event.status in {"Downloaded", "Existing"} else 0)
            bar.setFormat(event.status)
            self.progress.setValue(len(self._completed))
            self.status_text.appendPlainText(
                f"{event.day} {event.station}: {event.status} {event.filename} {event.detail}"
            )
        else:
            station, day, status, archive, size = event
            key = station, day
            if key in self._completed:
                return
            row = self._rows[key]
            self.file_table.item(row, 2).setText(archive)
            self.file_table.item(row, 3).setText(status)
            bar = self.file_table.cellWidget(row, 4)
            bar.setRange(0, 0)
            self.file_table.item(row, 3).setText(
                f"{status} ({size / 1048576:.1f} MB)" if size else status
            )

    def _download_completed(self, result):
        outcomes, logfile, missing_log = result
        counts = Counter(item.status for item in outcomes)
        summary = ", ".join(f"{count} {status.lower()}" for status, count in counts.items())
        self.status_text.appendPlainText(
            f"Finished: {summary}\nLog: {logfile}\nMissing: {missing_log}"
        )

    def _download_failed(self, message):
        self.status_text.appendPlainText("Error: " + message)
        QMessageBox.warning(self, "RINEX Download", message)

    def _finished(self):
        if self._worker is not None:
            self._worker.wait()
            self._worker.deleteLater()
            self._worker = None
        for key, row in self._rows.items():
            if key not in self._completed:
                self.file_table.item(row, 3).setText("Stopped")
                bar = self.file_table.cellWidget(row, 4)
                bar.setRange(0, 100)
                bar.setValue(0)
                bar.setFormat("Stopped")
        self._set_running(False)

    def stop_download(self):
        if self._worker is not None:
            self._worker.cancel.set()
            self.stop_button.setEnabled(False)
            self.status_text.appendPlainText("Stopping active downloads...")

    def _stop_before_exit(self):
        if self._worker is not None:
            self._worker.cancel.set()
            self._worker.wait()
