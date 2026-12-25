"""GUI for the video scanner. Run: python app.py [files or folders]"""

from __future__ import annotations

import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QObject, QSettings, QSortFilterProxyModel, Qt, QUrl, Signal,
)
from PySide6.QtGui import QAction, QColor, QDesktopServices, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSplitter,
    QTableView, QVBoxLayout, QWidget,
)

import scanner
from scanner import Cancelled, CancelToken, ScanResult, Status

WORKERS = max(2, min(4, (os.cpu_count() or 2) - 1))
WAITING, SCANNING, STOPPED = "Waiting", "Scanning…", "Stopped"
PENDING = {WAITING, SCANNING}
COLUMNS = ["Status", "File", "Result", "Duration", "Video", "Size"]
# Problems sort first.
SORT_ORDER = [s.value for s in (Status.CORRUPTED, Status.SUSPICIOUS, Status.ERROR)] + [
    SCANNING, WAITING, STOPPED, Status.OK.value,
]
PROBLEMS = {Status.CORRUPTED.value, Status.SUSPICIOUS.value, Status.ERROR.value}
COLORS = {
    Status.OK.value: "#1a9850",
    Status.SUSPICIOUS.value: "#d98200",
    Status.CORRUPTED.value: "#e0353b",
    Status.ERROR.value: "#8a63d2",
}
SORT_ROLE = Qt.ItemDataRole.UserRole


def path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


class Row:
    def __init__(self, path: str) -> None:
        self.path = path
        self.state = WAITING
        self.result: ScanResult | None = None


class ResultsModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[Row] = []
        self.by_key: dict[str, int] = {}

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return COLUMNS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        row, column = self.rows[index.row()], index.column()
        result = row.result
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return row.state
            if column == 1:
                return os.path.basename(row.path)
            if result is None:
                return ""
            if column == 2:
                return result.summary
            if column == 3:
                return scanner.clock(result.duration) if result.duration else ""
            if column == 4:
                return result.video
            return human_size(result.size)
        if role == SORT_ROLE:
            if column == 0:
                return SORT_ORDER.index(row.state)
            if column == 3:
                return (result.duration or 0.0) if result else -1.0
            if column == 5:
                return float(result.size) if result else -1.0
            return str(self.data(index)).lower()
        if role == Qt.ItemDataRole.ForegroundRole and column == 0 and row.state in COLORS:
            return QColor(COLORS[row.state])
        if role == Qt.ItemDataRole.FontRole and column == 0 and row.state in PROBLEMS:
            font = QApplication.font()
            font.setBold(True)
            return font
        if role == Qt.ItemDataRole.ToolTipRole:
            return row.path if column == 1 else self.data(index) or None
        if role == Qt.ItemDataRole.TextAlignmentRole and column in (3, 5):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def add(self, paths: list[str]) -> list[Row]:
        """Add the paths that are not listed yet and return their rows."""
        new = {path_key(p): p for p in paths if path_key(p) not in self.by_key}
        if not new:
            return []
        first = len(self.rows)
        self.beginInsertRows(QModelIndex(), first, first + len(new) - 1)
        for key, path in new.items():
            self.by_key[key] = len(self.rows)
            self.rows.append(Row(path))
        self.endInsertRows()
        return self.rows[first:]

    def update(self, path: str, state: str, result: ScanResult | None = None) -> None:
        position = self.by_key.get(path_key(path))
        if position is None:
            return
        self.rows[position].state = state
        self.rows[position].result = result
        self.dataChanged.emit(
            self.index(position, 0), self.index(position, len(COLUMNS) - 1)
        )

    def clear(self) -> None:
        self.beginResetModel()
        self.rows.clear()
        self.by_key.clear()
        self.endResetModel()


class ResultsFilter(QSortFilterProxyModel):
    problems_only = False

    def set_problems_only(self, enabled: bool) -> None:
        self.problems_only = enabled
        self.invalidate()

    def filterAcceptsRow(self, row, parent) -> bool:
        return not self.problems_only or self.sourceModel().rows[row].state in PROBLEMS


class ResultsTable(QTableView):
    """Table that shows a hint while it is empty. The main window handles drops."""

    hint = ""
    highlighted = False

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.model().rowCount() and not self.highlighted:
            return
        painter = QPainter(self.viewport())
        area = self.viewport().rect().adjusted(12, 12, -12, -12)
        if self.highlighted:
            color = self.palette().highlight().color()
            painter.setPen(color)
            painter.drawRect(area)
            color.setAlpha(40)
            painter.fillRect(area, color)
        if not self.model().rowCount():
            painter.setPen(self.palette().placeholderText().color())
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, self.hint)

    def highlight(self, enabled: bool) -> None:
        self.highlighted = enabled
        self.viewport().update()


class Worker(QObject):
    """Runs scans on background threads and reports back through Qt signals."""

    # Paths are sent as plain objects, because Linux allows file names that Qt text cannot hold.
    found = Signal(object, object)  # token, list of video paths
    searched = Signal(object, int)  # token, number of files skipped
    started = Signal(object, object)  # token, path
    finished = Signal(object, object, object)  # token, path, ScanResult

    def __init__(self) -> None:
        super().__init__()
        self.scans = ThreadPoolExecutor(WORKERS)
        self.search = ThreadPoolExecutor(1)

    def add(self, paths: list[str], token: CancelToken) -> None:
        self.search.submit(self._search, paths, token)

    def scan(self, path: str, ffprobe: str, token: CancelToken) -> None:
        self.scans.submit(self._scan, path, ffprobe, token)

    def _search(self, paths: list[str], token: CancelToken) -> None:
        batch, skipped = [], 0
        for path in paths:
            if token.cancelled:
                break
            if not os.path.isdir(path):
                if scanner.is_video(path):
                    batch.append(path)
                else:
                    skipped += 1
                continue
            for video in scanner.find_videos(path, token):
                batch.append(video)
                if len(batch) >= 200:
                    self.found.emit(token, batch)
                    batch = []
        if batch:
            self.found.emit(token, batch)
        self.searched.emit(token, skipped)

    def _scan(self, path: str, ffprobe: str, token: CancelToken) -> None:
        if token.cancelled:
            return
        self.started.emit(token, path)
        try:
            result = scanner.scan(path, ffprobe, token)
        except Cancelled:
            return
        except Exception as error:  # one odd file must not leave its row stuck on "Scanning"
            result = ScanResult(path)
            result.add(Status.ERROR, f"The scan failed: {type(error).__name__}: {error}")
        self.finished.emit(token, path, result)

    def close(self) -> None:
        self.search.shutdown(cancel_futures=True)
        self.scans.shutdown(cancel_futures=True)


class MainWindow(QMainWindow):
    def __init__(self, settings: QSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or QSettings("VideoScanner", "VideoScanner")
        self.ffprobe = scanner.find_ffprobe(str(self.settings.value("ffprobe", "")))
        self.token = CancelToken()
        self.searching = 0
        self.note = ""

        self.worker = Worker()
        self.worker.found.connect(self.on_found)
        self.worker.searched.connect(self.on_searched)
        self.worker.started.connect(self.on_started)
        self.worker.finished.connect(self.on_finished)

        self.model = ResultsModel()
        self.filter = ResultsFilter()
        self.filter.setSourceModel(self.model)
        self.filter.setSortRole(SORT_ROLE)

        self.build_ui()
        self.refresh()

    def build_ui(self) -> None:
        self.setWindowTitle("Video Scanner")
        self.resize(1080, 680)
        self.setAcceptDrops(True)

        self.files_button = QPushButton("Add files…")
        self.files_button.setShortcut(QKeySequence.StandardKey.Open)
        self.files_button.clicked.connect(self.choose_files)
        self.folder_button = QPushButton("Add folder…")
        self.folder_button.clicked.connect(self.choose_folder)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.stop)
        self.clear_button = QPushButton("Clear list")
        self.clear_button.clicked.connect(self.clear)
        self.problems_box = QCheckBox("Show only problems")
        self.problems_box.toggled.connect(self.toggle_problems)

        buttons = QHBoxLayout()
        for button in (self.files_button, self.folder_button, self.stop_button, self.clear_button):
            buttons.addWidget(button)
        buttons.addStretch()
        buttons.addWidget(self.problems_box)

        self.table = ResultsTable()
        self.table.setModel(self.filter)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        for column, width in enumerate((100, 270, 0, 80, 140, 85)):
            if width:
                header.resizeSection(column, width)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_menu)
        self.table.doubleClicked.connect(self.open_selected)
        self.table.selectionModel().selectionChanged.connect(self.show_details)

        self.details = QPlainTextEdit(readOnly=True)
        self.details.setPlaceholderText("Select a video to see the details.")

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.details)
        splitter.setSizes([500, 150])
        splitter.setCollapsible(0, False)

        self.summary = QLabel()
        self.progress = QProgressBar()
        self.progress.setFixedWidth(260)
        bottom = QHBoxLayout()
        bottom.addWidget(self.summary, 1)
        bottom.addWidget(self.progress)

        layout = QVBoxLayout()
        layout.addLayout(buttons)
        layout.addWidget(splitter, 1)
        layout.addLayout(bottom)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        rescan = QAction("Scan again", self, shortcut=QKeySequence("F5"))
        rescan.triggered.connect(self.rescan_selected)
        self.addAction(rescan)

    # Adding videos

    def choose_files(self) -> None:
        # Some Linux file dialogs treat .mp4 and .MP4 as different.
        extensions = sorted(scanner.VIDEO_EXTENSIONS)
        patterns = " ".join(f"*{ext} *{ext.upper()}" for ext in extensions)
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add videos", str(self.settings.value("folder", "")), f"Videos ({patterns})"
        )
        if paths:
            self.settings.setValue("folder", os.path.dirname(paths[0]))
            self.add_paths(paths)

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Add a folder and its subfolders", str(self.settings.value("folder", ""))
        )
        if folder:
            self.settings.setValue("folder", folder)
            self.add_paths([folder])

    def add_paths(self, paths: list[str]) -> None:
        if not self.ffprobe and not self.locate_ffprobe():
            return
        self.note = ""
        self.searching += 1
        self.worker.add([os.path.normpath(path) for path in paths], self.token)
        self.refresh()

    def locate_ffprobe(self) -> bool:
        install = {
            "win32": "Download it from ffmpeg.org/download.html.",
            "darwin": "With Homebrew, run: brew install ffmpeg",
        }.get(sys.platform, "On CachyOS or Arch, run: sudo pacman -S ffmpeg")
        QMessageBox.information(
            self,
            "ffprobe is needed",
            "ffprobe was not found. It is part of FFmpeg.\n"
            f"{install}\n\n"
            "If it is already on this computer, select it in the next window.",
        )
        path, _ = QFileDialog.getOpenFileName(self, "Find ffprobe", "", "ffprobe (ffprobe*)")
        if not path:
            return False
        self.ffprobe = path
        self.settings.setValue("ffprobe", path)
        return True

    def dragEnterEvent(self, event) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.table.highlight(True)

    def dragMoveEvent(self, event) -> None:
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragLeaveEvent(self, event) -> None:
        self.table.highlight(False)

    def dropEvent(self, event) -> None:
        self.table.highlight(False)
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.add_paths(paths)

    # Messages from the worker. Those with an old token belong to a stopped batch.

    def on_found(self, token: CancelToken, paths: list[str]) -> None:
        if token is not self.token:
            return
        listed = (self.model.by_key.get(path_key(path)) for path in paths)
        stopped = [self.model.rows[i] for i in listed if i is not None]
        stopped = [row for row in stopped if row.state == STOPPED]
        for row in stopped:
            self.model.update(row.path, WAITING)
        for row in stopped + self.model.add(paths):
            self.worker.scan(row.path, self.ffprobe, token)
        self.refresh()

    def on_searched(self, token: CancelToken, skipped: int) -> None:
        if token is not self.token:
            return
        self.searching -= 1
        if skipped == 1:
            self.note = "Skipped 1 file that is not a video"
        elif skipped:
            self.note = f"Skipped {skipped} files that are not videos"
        elif not self.model.rows:
            self.note = "No videos found"
        self.refresh()

    def on_started(self, token: CancelToken, path: str) -> None:
        if token is self.token:
            self.model.update(path, SCANNING)

    def on_finished(self, token: CancelToken, path: str, result: ScanResult) -> None:
        if token is not self.token:
            return
        self.model.update(path, result.status.value, result)
        self.refresh()
        self.show_details()

    # Actions

    def cancel(self) -> None:
        self.token.cancel()
        self.token = CancelToken()
        self.searching = 0

    def stop(self) -> None:
        self.cancel()
        for row in self.model.rows:
            if row.state in PENDING:
                self.model.update(row.path, STOPPED)
        self.refresh()

    def clear(self) -> None:
        self.cancel()
        self.model.clear()
        self.note = ""
        self.details.clear()
        self.refresh()

    def toggle_problems(self, enabled: bool) -> None:
        self.filter.set_problems_only(enabled)
        self.refresh()

    def selected_rows(self) -> list[Row]:
        indexes = self.table.selectionModel().selectedRows()
        return [self.model.rows[self.filter.mapToSource(index).row()] for index in indexes]

    def rescan_selected(self) -> None:
        for row in self.selected_rows():
            if row.state not in PENDING:
                self.model.update(row.path, WAITING)
                self.worker.scan(row.path, self.ffprobe, self.token)
        self.refresh()

    def open_selected(self) -> None:
        rows = self.selected_rows()
        if rows:
            QDesktopServices.openUrl(QUrl.fromLocalFile(rows[0].path))

    def show_in_folder(self) -> None:
        path = self.selected_rows()[0].path
        if sys.platform == "win32":
            subprocess.Popen(f'explorer /select,"{path}"')
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def copy_paths(self) -> None:
        QApplication.clipboard().setText("\n".join(row.path for row in self.selected_rows()))

    def show_menu(self, position) -> None:
        if not self.selected_rows():
            return
        menu = QMenu(self)
        menu.addAction("Play", self.open_selected)
        menu.addAction("Show in folder", self.show_in_folder)
        menu.addAction("Copy path", self.copy_paths)
        menu.addSeparator()
        menu.addAction("Scan again\tF5", self.rescan_selected)
        menu.exec(self.table.viewport().mapToGlobal(position))

    # Display

    def show_details(self, *_) -> None:
        rows = self.selected_rows()
        text = ""
        if len(rows) == 1:
            row, result = rows[0], rows[0].result
            lines = [row.path, ""]
            if result:
                lines += [f"{result.status.value}: {result.summary}"]
                lines += [f"  • {reason}" for reason in result.reasons[1:]]
                if result.log:
                    lines += ["", "ffprobe messages:"] + [f"  {line}" for line in result.log]
            else:
                lines.append(row.state)
            text = "\n".join(lines)
        elif rows:
            text = f"{len(rows)} videos selected"
        if text != self.details.toPlainText():
            self.details.setPlainText(text)

    def refresh(self) -> None:
        counts = Counter(row.state for row in self.model.rows)
        total = len(self.model.rows)
        pending = sum(counts[state] for state in PENDING)
        busy = pending > 0 or self.searching > 0

        parts = [f"{counts[s.value]} {s.value.lower()}" for s in
                 (Status.CORRUPTED, Status.SUSPICIOUS, Status.ERROR) if counts[s.value]]
        if counts[Status.OK.value]:
            parts.append(f"{counts[Status.OK.value]} OK")
        if counts[STOPPED]:
            parts.append(f"{counts[STOPPED]} stopped")
        if self.searching and not total:
            parts = ["Looking for videos…"]
        if self.note:
            parts.append(self.note)
        self.summary.setText("  ·  ".join(parts))

        self.progress.setVisible(busy)
        self.progress.setRange(0, total)  # 0 to 0 shows a moving bar while searching
        self.progress.setValue(total - pending)
        self.progress.setFormat("%v of %m")
        self.stop_button.setEnabled(busy)
        self.clear_button.setEnabled(total > 0)

        if total and self.filter.problems_only:
            self.table.hint = "No problems found so far" if busy else "No problems found"
        else:
            self.table.hint = "Drop videos or folders here"
        if not self.filter.rowCount():
            self.table.viewport().update()

    def closeEvent(self, event) -> None:
        self.cancel()
        self.worker.close()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    if len(sys.argv) > 1:
        window.add_paths(sys.argv[1:])
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
