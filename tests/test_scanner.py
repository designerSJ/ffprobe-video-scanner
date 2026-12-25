"""Run: python -m unittest discover tests

The tests make small videos with ffmpeg, damage copies of them, and scan both.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import scanner
from scanner import Cancelled, CancelToken, Status

FFPROBE = scanner.find_ffprobe()
FFMPEG = shutil.which("ffmpeg")
SECONDS = 20


def ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-v", "error", *map(str, args)], check=True, stdin=subprocess.DEVNULL)


def setUpModule():
    global temp, folder
    if not (FFPROBE and FFMPEG):
        raise unittest.SkipTest("ffmpeg and ffprobe are needed")
    temp = tempfile.TemporaryDirectory()
    folder = Path(temp.name)
    video = ["-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={SECONDS}"]
    tone = ["-f", "lavfi", "-i", f"sine=duration={SECONDS}"]
    ffmpeg(*video, *tone, "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", folder / "good.mp4")
    copy = ["-i", folder / "good.mp4", "-c", "copy"]
    jobs = [
        [*copy, "-movflags", "+faststart", folder / "faststart.mp4"],
        [*copy, folder / "good.mkv"],
        [*copy, folder / "good.ts"],
        ["-ss", "5", *copy, folder / "preroll.mp4"],
        [*video, "-c:v", "mpeg4", "-q:v", "5", folder / "good.avi"],
        [*tone, folder / "audio_only.mp4"],
        ["-f", "lavfi", "-i", "testsrc2=size=320x180:duration=6", *tone, folder / "long_audio.mkv"],
        ["-f", "lavfi", "-i", "testsrc2=size=320x180:duration=0.5", folder / "short 100% [é] 视频.mp4"],
    ]
    silence = ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=5.1:d={SECONDS}"]
    jobs += [
        [*video, "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "12M", folder / "large.mkv"],
        [*copy, "-reserve_index_space", "300000", folder / "reserved.mkv"],
        ["-i", folder / "good.mp4", *silence, "-map", "0:v", "-map", "1:a", "-c:v", "copy",
         "-c:a", "pcm_s24le", "-min_frag_duration", "0", "-chunk_duration", "500000",
         folder / "silent_pcm.mov"],
    ]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda job: ffmpeg(*job), jobs))


def tearDownModule():
    temp.cleanup()


def damaged(source, name, change):
    path = folder / name
    path.write_bytes(change((folder / source).read_bytes()))
    return path


def cut(share):
    return lambda data: data[: int(len(data) * share)]


def blank(begin, end):
    def change(data):
        a, b = int(len(data) * begin), int(len(data) * end)
        return data[:a] + bytes(b - a) + data[b:]

    return change


class ScanTests(unittest.TestCase):
    def check(self, path, status, text=""):
        result = scanner.scan(str(path), FFPROBE)
        details = f"{path}: {result.reasons} {result.log}"
        self.assertEqual(result.status, status, details)
        self.assertIn(text, " | ".join(result.reasons), details)
        return result

    def test_healthy_files(self):
        names = [
            "good.mp4", "faststart.mp4", "good.mkv", "good.ts", "good.avi",
            "preroll.mp4", "long_audio.mkv", "short 100% [é] 视频.mp4",
        ]
        for name in names:
            with self.subTest(name):
                result = self.check(folder / name, Status.OK)
                self.assertEqual(result.reasons, [])

    def test_info(self):
        result = self.check(folder / "good.mp4", Status.OK)
        self.assertAlmostEqual(result.duration, SECONDS, delta=0.2)
        self.assertEqual(result.video, "h264 640x360")

    def test_missing_index(self):
        self.check(damaged("good.mp4", "no_index.mp4", cut(0.6)), Status.CORRUPTED, "moov")

    def test_cut_off(self):
        for source in ("faststart.mp4", "good.mkv", "good.avi"):
            with self.subTest(source):
                path = damaged(source, "cut_" + source, cut(0.6))
                self.check(path, Status.CORRUPTED, "cut off")

    def test_blank_middle(self):
        for source in ("faststart.mp4", "good.mkv", "good.ts"):
            with self.subTest(source):
                path = damaged(source, "blank_" + source, blank(0.4, 0.6))
                self.check(path, Status.CORRUPTED, "blank")

    def test_small_repeating_holes(self):
        """Based on a real download with a 1 MB hole every 3 MB, between the decoded samples."""

        def change(data):
            data = bytearray(data)
            hole = 100 * 1024
            for start in range(int(len(data) * 0.31), int(len(data) * 0.44), 3 * hole):
                data[start : start + hole] = bytes(hole)
            return bytes(data)

        path = damaged("large.mkv", "holes.mkv", change)
        self.check(path, Status.CORRUPTED, "blank (at 3")

    def test_healthy_zeros(self):
        """Silent uncompressed audio and reserved index space contain long runs of zeros."""
        for name in ("silent_pcm.mov", "reserved.mkv"):
            with self.subTest(name):
                self.assertIn(bytes(64 * 1024), (folder / name).read_bytes())
                self.check(folder / name, Status.OK)

    def test_not_a_video(self):
        path = folder / "text.mp4"
        path.write_text("not a video\n" * 500)
        self.check(path, Status.CORRUPTED, "Cannot be opened")

    def test_empty_file(self):
        path = folder / "empty.mp4"
        path.write_bytes(b"")
        self.check(path, Status.CORRUPTED, "empty")

    def test_audio_only(self):
        self.check(folder / "audio_only.mp4", Status.SUSPICIOUS, "no video stream")

    def test_missing_file(self):
        self.check(folder / "nowhere.mp4", Status.ERROR, "Cannot read")

    def test_broken_ffprobe_path(self):
        result = scanner.scan(str(folder / "good.mp4"), str(folder / "no_ffprobe.exe"))
        self.assertEqual(result.status, Status.ERROR)

    def test_cancel(self):
        token = CancelToken()
        token.cancel()
        with self.assertRaises(Cancelled):
            scanner.scan(str(folder / "good.mp4"), FFPROBE, token)

    def test_find_videos(self):
        nested = folder / "tree" / "a" / "b"
        nested.mkdir(parents=True)
        (nested / "x.MKV").touch()
        (nested / "notes.txt").touch()
        (nested / "._x.MKV").touch()  # macOS metadata file
        self.assertEqual(list(scanner.find_videos(str(folder / "tree"))), [str(nested / "x.MKV")])


class WindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PySide6.QtCore import QSettings
        import app

        self.module = app
        settings = QSettings(str(folder / "settings.ini"), QSettings.Format.IniFormat)
        self.window = app.MainWindow(settings)
        self.window.show()
        self.addCleanup(self.window.close)
        self.drop_folder = folder / "drop"
        if not self.drop_folder.exists():
            (self.drop_folder / "sub").mkdir(parents=True)
            shutil.copy(folder / "good.mp4", self.drop_folder / "fine.mp4")
            data = (folder / "good.mp4").read_bytes()
            (self.drop_folder / "sub" / "broken.mp4").write_bytes(data[: len(data) // 2])

    def drop(self, *paths):
        from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
        from PySide6.QtGui import QDragEnterEvent, QDropEvent

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        buttons, keys = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
        enter = QDragEnterEvent(QPoint(200, 200), Qt.DropAction.CopyAction, mime, buttons, keys)
        self.app.sendEvent(self.window, enter)
        self.assertTrue(enter.isAccepted())
        event = QDropEvent(QPointF(200, 200), Qt.DropAction.CopyAction, mime, buttons, keys)
        self.app.sendEvent(self.window, event)

    def wait(self):
        deadline = time.time() + 30
        while time.time() < deadline:
            self.app.processEvents()
            pending = any(row.state in self.module.PENDING for row in self.window.model.rows)
            if not pending and not self.window.searching:
                return
            time.sleep(0.01)
        self.fail("the scan did not finish")

    def states(self):
        return {os.path.basename(row.path): row.state for row in self.window.model.rows}

    def test_drop_folder(self):
        self.drop(self.drop_folder)
        self.wait()
        self.assertEqual(self.states(), {"fine.mp4": "OK", "broken.mp4": "Corrupted"})
        self.window.problems_box.setChecked(True)
        self.assertEqual(self.window.filter.rowCount(), 1)
        self.window.table.selectRow(0)
        self.assertIn("moov", self.window.details.toPlainText())

    def test_drop_files_twice_and_skip_others(self):
        text = folder / "readme.txt"
        text.touch()
        for _ in range(2):
            self.drop(self.drop_folder / "fine.mp4", text)
            self.wait()
        self.assertEqual(self.states(), {"fine.mp4": "OK"})
        self.assertIn("Skipped 1 file", self.window.summary.text())

    def test_name_that_is_not_valid_unicode(self):
        self.window.add_paths([str(folder / "caf\udce9.mp4")])
        self.wait()
        self.assertEqual([row.state for row in self.window.model.rows], ["Not scanned"])
        self.window.table.selectRow(0)
        self.window.grab()

    def test_stop_then_scan_again(self):
        self.drop(self.drop_folder)
        while not self.window.model.rows:
            self.app.processEvents()
        self.window.stop()
        self.assertEqual(set(self.states().values()), {"Stopped"})
        self.window.table.selectAll()
        self.window.rescan_selected()
        self.wait()
        self.assertEqual(self.states(), {"fine.mp4": "OK", "broken.mp4": "Corrupted"})

    def test_stop_then_drop_again(self):
        self.drop(self.drop_folder)
        while not self.window.model.rows:
            self.app.processEvents()
        self.window.stop()
        self.drop(self.drop_folder)
        self.wait()
        self.assertEqual(self.states(), {"fine.mp4": "OK", "broken.mp4": "Corrupted"})

    def test_clear_during_scan(self):
        self.drop(self.drop_folder)
        while not self.window.model.rows:
            self.app.processEvents()
        self.window.clear()
        self.wait()
        self.assertEqual(self.states(), {})


if __name__ == "__main__":
    unittest.main()
