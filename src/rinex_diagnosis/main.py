import multiprocessing
import sys

from PySide6.QtWidgets import QApplication

from rinex_diagnosis.gui.main_window import MainWindow


def main() -> int:
    multiprocessing.freeze_support()

    app = QApplication(sys.argv)

    window = MainWindow()
    window.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
