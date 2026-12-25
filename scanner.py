"""Quick video corruption check built on ffprobe. No GUI code lives here.

A full decode of a long video takes minutes. Instead, scan() makes a few short
ffprobe calls:

1. Read the container and stream info. A file that cannot be opened stops here.
2. Read the last few seconds of packets, to see whether the file was cut off.
3. Decode a handful of frames at the start, 25%, 50%, 75% and near the end.
4. Read up to 2,000 tiny blocks across the file, to find blank areas left by failed downloads.

Damage that falls between the sampled points is not seen.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

VIDEO_EXTENSIONS = frozenset(
    ".mp4 .m4v .mkv .webm .mov .avi .wmv .asf .flv .f4v .mpg .mpeg .m2v .vob .ts .m2ts .mts "
    ".3gp .3g2 .ogv .ogm .rm .rmvb .divx .mxf .dv .h264 .264 .h265 .hevc".split()
)

SAMPLE_PACKETS = 12  # packets decoded at each sample point
TAIL_SECONDS = 3.0  # how far before the end the tail check starts reading
RETRY_PACKETS = 300  # longer read for healthy files that need a run-up before the first picture
KEYFRAME_WINDOW = 12.0  # seconds searched for a keyframe in formats that seek by position
CALL_TIMEOUT = 60  # seconds allowed for one ffprobe call
SHORT_GAP = 1.0  # missing seconds at the end that make a file suspicious
MAX_LOG_LINES = 40
BLOCK = 4096  # bytes read at each spot when looking for blank areas
BLANK_SPOTS = 2000
BLANK_PASSES = (0, 4, 2, 6, 1, 5, 3, 7)  # each pass covers the whole file, between the earlier ones
BLANK_TIME = 3.0  # seconds after which a slow drive gets no further passes
BLANK_SIZE = 64 * 1024  # zero bytes in a row that count as a blank area
BLANK_SIZE_PCM = 1024 * 1024  # uncompressed audio stores silence as zeros
# These codecs pad simple pictures with zeros, so blank blocks are normal.
PADDED_CODECS = {"rawvideo", "v210", "dnxhd", "prores", "dvvideo", "cfhd", "huffyuv", "ffv1"}

# These formats seek by position, so a sample may begin between two keyframes.
UNALIGNED_FORMATS = {"mpegts", "mpeg"}
# Elementary streams have no container, so a missing duration is normal.
RAW_FORMATS = {"h264", "hevc", "mpegvideo", "m4v", "av1", "obu", "ivf", "dv", "gif"}

# Messages healthy files produce after a seek.
BENIGN = re.compile(
    r"co located POCs unavailable|mmco: unref short failure|Missing reference picture"
    r"|reference picture missing during reorder|Could not find ref with POC"
    r"|Error constructing the frame RPS"
    r"|number of reference frames .* exceeds max|Unsupported codec with id"
    r"|Last message repeated",
    re.I,
)
# Messages expected when decoding starts between keyframes.
BENIGN_UNALIGNED = re.compile(
    r"non-existing [SPV]PS|[SPV]PS id out of range|[SPV]PS \d+ does not exist"
    r"|decode_slice_header error|no frame!|Header missing|Invalid frame dimensions 0x0"
    r"|Error parsing NAL unit|Skipping invalid undecodable NALU",
    re.I,
)
DAMAGE = re.compile(
    r"error|invalid|corrupt|damaged|overflow|truncat|partial file|prematurely|mismatch"
    r"|bad header|missing|failed|illegal|not all references|resync|out of range"
    r"|outside the valid|unavailable|Unknown OBU|slice end not reached",
    re.I,
)
NO_DECODER = re.compile(r"Unsupported codec|Decoder .*not found|no decoder", re.I)


class Status(Enum):
    OK = "OK"
    SUSPICIOUS = "Suspicious"
    CORRUPTED = "Corrupted"
    ERROR = "Not scanned"


@dataclass
class ScanResult:
    path: str
    status: Status = Status.OK
    reasons: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    duration: float | None = None
    video: str = ""
    size: int = 0

    @property
    def summary(self) -> str:
        return self.reasons[0] if self.reasons else "No problems found"

    def add(self, status: Status, reason: str) -> None:
        """Record a finding. The most serious finding becomes the summary."""
        rank = [Status.OK, Status.SUSPICIOUS, Status.CORRUPTED, Status.ERROR]
        if reason in self.reasons:
            return
        if rank.index(status) > rank.index(self.status):
            self.status = status
            self.reasons.insert(0, reason)
        else:
            self.reasons.append(reason)


class Cancelled(Exception):
    pass


class CancelToken:
    """Stops a group of scans, including the ffprobe processes already running."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen] = set()
        self.cancelled = False

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            for process in self._processes:
                process.kill()

    def start(self, args: list[str]) -> subprocess.Popen:
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        with self._lock:
            if self.cancelled:
                raise Cancelled
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            self._processes.add(process)
            return process

    def finish(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(process)
            if self.cancelled:
                raise Cancelled


@dataclass
class Output:
    code: int
    stdout: str
    errors: list[str]
    timed_out: bool = False


def find_ffprobe(saved: str = "") -> str | None:
    """Look at the saved path, then next to this app, then PATH, then common folders."""
    name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    for candidate in (saved, str(Path(__file__).resolve().parent / name)):
        if candidate and os.path.isfile(candidate):
            return candidate
    found = shutil.which("ffprobe")
    if found:
        return found
    common = [r"C:\ffmpeg\bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
    return next((p for p in (os.path.join(d, name) for d in common) if os.path.isfile(p)), None)


def find_videos(folder: str, token: CancelToken | None = None):
    """Yield the path of every video file under folder."""
    for root, dirs, files in os.walk(folder):
        dirs.sort(key=str.lower)
        for name in sorted(files, key=str.lower):
            if token and token.cancelled:
                return
            if is_video(name):
                yield os.path.join(root, name)


def is_video(path: str) -> bool:
    name = os.path.basename(path)
    # macOS adds "._name" files with metadata on USB and network drives. They are not videos.
    return not name.startswith("._") and os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS


def clock(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def number(value) -> float | None:
    """Parse a number or an "H:MM:SS.sss" string. Return None for N/A or missing values."""
    try:
        if isinstance(value, str) and ":" in value:
            total = 0.0
            for part in value.split(":"):
                total = total * 60 + float(part)
            return total
        return float(value)
    except (TypeError, ValueError):
        return None


def scan(path: str, ffprobe: str, token: CancelToken | None = None) -> ScanResult:
    """Check one file. Raises Cancelled if the token is cancelled."""
    return _Scan(path, ffprobe, token or CancelToken()).run()


class _Scan:
    def __init__(self, path: str, ffprobe: str, token: CancelToken) -> None:
        self.path = os.path.abspath(path)
        self.ffprobe = ffprobe
        self.token = token
        self.result = ScanResult(self.path)
        self.unaligned = False
        self.has_pcm = False

    def run(self) -> ScanResult:
        result = self.result
        try:
            result.size = os.path.getsize(self.path)
            with open(self.path, "rb"):
                pass
        except OSError as error:
            result.add(Status.ERROR, f"Cannot read the file: {error.strerror or error}")
            return result
        if result.size == 0:
            result.add(Status.CORRUPTED, "The file is empty (0 bytes)")
            return result

        try:
            stream, container = self.read_info()
            if stream is None:
                return result
            self.check_content(stream, container)
            self.check_blank_areas(stream)
        except OSError as error:
            result.add(Status.ERROR, f"Cannot run ffprobe: {error.strerror or error}")
        return result

    # ffprobe calls

    def call(self, *args: str) -> Output:
        process = self.token.start(
            # The whitelist stops playlist-like files from opening network addresses.
            [self.ffprobe, "-hide_banner", "-v", "error", "-protocol_whitelist", "file"]
            + [*args, "-i", self.path]
        )
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=CALL_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            stdout, stderr = process.communicate()
        finally:
            self.token.finish(process)
        lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines()]
        return Output(
            process.returncode,
            stdout.decode("utf-8", "replace"),
            [line for line in lines if line],
            timed_out,
        )

    def read_info(self) -> tuple[dict | None, dict]:
        output = self.call("-show_format", "-show_streams", "-of", "json")
        if output.timed_out:
            self.note_timeout("reading the file info")
            return None, {}
        try:
            info = json.loads(output.stdout)
        except ValueError:
            info = {}
        streams = info.get("streams", [])
        container = info.get("format", {})
        if output.code != 0 or not streams:
            self.log("file info", output.errors)
            self.result.add(Status.CORRUPTED, self.explain_unreadable(output.errors))
            return None, container

        self.result.duration = number(container.get("duration"))
        formats = set(container.get("format_name", "").split(","))
        self.unaligned = bool(formats & UNALIGNED_FORMATS)
        self.formats = formats

        self.has_pcm = any(s.get("codec_name", "").startswith("pcm_") for s in streams)

        errors = self.relevant(output.errors)
        if errors:
            self.log("file info", errors)
            self.result.add(Status.SUSPICIOUS, "ffprobe reported errors while opening the file")

        for stream in streams:
            cover_art = stream.get("disposition", {}).get("attached_pic")
            if stream.get("codec_type") == "video" and not cover_art:
                width, height = stream.get("width"), stream.get("height")
                size = f" {width}x{height}" if width and height else ""
                self.result.video = f"{stream.get('codec_name', 'unknown')}{size}"
                return stream, container
        self.result.add(Status.SUSPICIOUS, "The file has no video stream")
        return None, container

    @staticmethod
    def explain_unreadable(errors: list[str]) -> str:
        text = "\n".join(errors)
        if "moov atom not found" in text:
            return "Cannot be opened: the index (moov atom) is missing, so the file is incomplete"
        if "EBML header parsing failed" in text:
            return "Cannot be opened: the file header is damaged"
        return "Cannot be opened: the file is damaged or is not a video"

    # Checks

    def check_content(self, stream: dict, container: dict) -> None:
        index = str(stream["index"])
        start = number(container.get("start_time")) or 0.0
        end = self.expected_end(stream, container, start)

        if end is None:
            if not self.formats & RAW_FORMATS:
                self.result.add(
                    Status.SUSPICIOUS,
                    "The duration is missing, so the file may be incomplete. "
                    "Only the start was checked",
                )
            self.sample(index, "the start", None)
            return

        self.check_frame_count(stream)
        self.check_tail(index, start, end)

        length = end - start
        self.sample(index, "the start", None)
        if length > TAIL_SECONDS * 2:
            for fraction in (0.25, 0.5, 0.75):
                self.sample(index, clock(length * fraction), start + length * fraction)
            self.sample(index, "the end", end - TAIL_SECONDS)

    @staticmethod
    def expected_end(stream: dict, container: dict, start: float) -> float | None:
        """Timestamp where the video should end, or None if the file does not say."""
        ends = []
        duration = number(container.get("duration"))
        if duration:
            ends.append(start + duration)
        tags = {key.upper(): value for key, value in stream.get("tags", {}).items()}
        duration = number(stream.get("duration")) or number(tags.get("DURATION"))
        if duration:
            ends.append((number(stream.get("start_time")) or start) + duration)
        return min(ends) if ends else None

    def check_frame_count(self, stream: dict) -> None:
        """ffprobe shortens the duration of a cut-off AVI, but the header keeps the frame count."""
        if "avi" not in self.formats:
            return
        frames = number(stream.get("nb_frames"))
        duration = number(stream.get("duration"))
        top, _, bottom = stream.get("avg_frame_rate", "").partition("/")
        top, bottom = number(top), number(bottom)
        if not (frames and duration and top and bottom):
            return
        promised = frames * bottom / top
        if promised - duration > SHORT_GAP:
            self.note_cut_off(duration, promised, certain=True)

    def check_tail(self, index: str, start: float, end: float) -> None:
        last, cut_packet, errors, timed_out = self.read_tail(end, index)
        if timed_out:
            self.note_timeout("reading the end of the video")
            return
        if last is None or end - last > SHORT_GAP:
            # Audio or subtitles may simply run longer than the video.
            other, *_ = self.read_tail(end, None)
            if other is not None and (last is None or other > last):
                last = other

        errors = self.relevant(errors)
        self.log("end of file", errors)
        damaged = any(DAMAGE.search(line) for line in errors)
        gap = None if last is None else end - last
        if gap is None:
            self.result.add(Status.CORRUPTED, "The file is cut off: there is no data near the end")
        elif gap > SHORT_GAP:
            large = gap > max(5.0, (end - start) * 0.02)
            certain = large or cut_packet or damaged
            self.note_cut_off(last - start, end - start, certain)
        elif cut_packet and not self.unaligned:
            self.result.add(Status.CORRUPTED, "The file is cut off: the last frame is incomplete")
        elif damaged:
            self.result.add(Status.CORRUPTED, "Damaged data near the end")
        elif errors:
            self.result.add(Status.SUSPICIOUS, "ffprobe reported errors near the end")

    def read_tail(self, end: float, index: str | None):
        """Return (last timestamp, last packet incomplete, errors, timed out)."""
        select = ["-select_streams", index] if index is not None else []
        output = self.call(
            *select,
            *("-show_entries", "packet=pts_time,dts_time,duration_time,flags"),
            *("-of", "json=compact=1"),
            *("-read_intervals", f"{max(0.0, end - TAIL_SECONDS):.3f}%"),
        )
        try:
            packets = json.loads(output.stdout).get("packets", [])
        except ValueError:
            packets = []
        last = None
        for packet in packets:
            moment = number(packet.get("pts_time"))
            if moment is None:
                moment = number(packet.get("dts_time"))
            if moment is not None:
                moment += number(packet.get("duration_time")) or 0.0
                last = moment if last is None else max(last, moment)
        cut = any("C" in packet.get("flags", "") for packet in packets[-3:])
        return last, cut, output.errors, output.timed_out

    def sample(self, index: str, label: str, position: float | None) -> None:
        """Decode a few frames at position (None means the very start)."""
        if position is not None and self.unaligned:
            position = self.find_keyframe(index, position)
        place = "" if position is None else f"{position:.3f}"
        frames, output = self.decode(index, f"{place}%+#{SAMPLE_PACKETS}")
        if frames == 0 and not output.timed_out:
            if not any(DAMAGE.search(line) for line in self.relevant(output.errors)):
                frames, output = self.decode(index, f"{place}%+#{RETRY_PACKETS}")

        if output.timed_out:
            self.note_timeout(f"decoding at {label}")
            return
        if frames == 0:
            self.log(label, output.errors)
            if any(NO_DECODER.search(line) for line in output.errors):
                self.result.add(
                    Status.SUSPICIOUS, "This ffprobe cannot decode the video format, so frames were not checked"
                )
            else:
                self.result.add(Status.CORRUPTED, f"No frames can be decoded at {label}")
            return
        errors = self.relevant(output.errors)
        self.log(label, errors)
        if any(DAMAGE.search(line) for line in errors):
            self.result.add(Status.CORRUPTED, f"Damaged data at {label}")
        elif errors:
            self.result.add(Status.SUSPICIOUS, f"ffprobe reported errors at {label}")

    def find_keyframe(self, index: str, position: float) -> float:
        """Return the time of the keyframe nearest to position, or position if there is none."""
        begin = max(0.0, position - KEYFRAME_WINDOW)
        output = self.call(
            *("-select_streams", index, "-show_entries", "packet=pts_time,dts_time,flags"),
            *("-of", "json=compact=1", "-read_intervals", f"{begin:.3f}%+{2 * KEYFRAME_WINDOW:.0f}"),
        )
        try:
            packets = json.loads(output.stdout).get("packets", [])
        except ValueError:
            return position
        times = [
            number(packet.get("dts_time")) or number(packet.get("pts_time"))
            for packet in packets
            if "K" in packet.get("flags", "")
        ]
        return min((t for t in times if t), key=lambda t: abs(t - position), default=position)

    def check_blank_areas(self, stream: dict) -> None:
        size = self.result.size
        if stream.get("codec_name") in PADDED_CODECS:
            return
        needed = BLANK_SIZE_PCM if self.has_pcm else BLANK_SIZE
        spots = self.read_spots(size, needed)
        blank = [offset for offset, is_blank in spots if is_blank]
        # Some apps reserve blank space for an index right after the header, which is
        # harmless. The very first bytes are never part of that.
        if blank and 0 < blank[0] <= max(2 * BLANK_SIZE, size * 0.01):
            end = next((o for o, is_blank in spots if o > blank[0] and not is_blank), size)
            blank = [offset for offset in blank if offset > end]
        if not blank:
            return

        # A blank end can be harmless padding, but a hole with data after it cannot.
        last_data = max((offset for offset, is_blank in spots if not is_blank), default=0)
        inside = blank[0] < last_data
        areas = [[blank[0], blank[0]]]
        for offset in blank[1:]:
            if offset - areas[-1][1] > size * 0.01:
                areas.append([offset, offset])
            areas[-1][1] = offset
        names = []
        for first, last in areas[:4]:
            first, last = first * 100 // size, last * 100 // size
            names.append(f"{first}%" if first == last else f"{first}% to {last}%")
        if len(areas) > 4:
            names.append("and more")
        self.result.add(
            Status.CORRUPTED if inside else Status.SUSPICIOUS,
            f"Parts of the file are blank (at {', '.join(names)}), as after an incomplete download",
        )

    def read_spots(self, size: int, needed: int) -> list[tuple[int, bool]]:
        """Read spots across the file. Return (offset, is blank) pairs in file order."""
        count = min(BLANK_SPOTS, size // BLANK_SIZE)
        zeros = bytes(BLOCK)
        spots = []
        started = time.monotonic()
        with open(self.path, "rb", buffering=0) as file:
            for number_of_pass, first in enumerate(BLANK_PASSES):
                if number_of_pass and time.monotonic() - started > BLANK_TIME:
                    break
                for spot in range(first, count, len(BLANK_PASSES)):
                    if self.token.cancelled:
                        raise Cancelled
                    # Holes can repeat at a fixed distance, and evenly spaced spots could
                    # step over all of them. The golden ratio makes the spacing uneven.
                    place = (spot + spot * 0.618034 % 1) / count
                    offset = int(place * (size - BLOCK)) // BLOCK * BLOCK
                    file.seek(offset)
                    empty = file.read(BLOCK) == zeros
                    spots.append((offset, empty and self.is_blank(file, offset, needed)))
        return sorted(spots)

    @staticmethod
    def is_blank(file, offset: int, needed: int) -> bool:
        """Check that the zeros around offset continue for the needed length."""
        begin = max(0, offset - needed)
        file.seek(begin)
        data = file.read(2 * needed)
        middle = offset - begin
        before = middle - len(data[:middle].rstrip(b"\0"))
        after = len(data) - middle - len(data[middle:].lstrip(b"\0"))
        return before + after >= needed

    def decode(self, index: str, interval: str) -> tuple[int, Output]:
        output = self.call(
            *("-threads", "1", "-select_streams", index, "-show_entries", "frame=pict_type"),
            *("-of", "csv", "-read_intervals", interval),
        )
        frames = sum(line.startswith("frame,") for line in output.stdout.splitlines())
        return frames, output

    # Findings

    def relevant(self, errors: list[str]) -> list[str]:
        return [
            line
            for line in errors
            if not BENIGN.search(line)
            and not (self.unaligned and BENIGN_UNALIGNED.search(line))
        ]

    def note_cut_off(self, actual: float, expected: float, certain: bool) -> None:
        self.result.add(
            Status.CORRUPTED if certain else Status.SUSPICIOUS,
            f"{'The file is cut off' if certain else 'The file may be cut off'}: "
            f"readable data ends at {clock(actual)}, expected {clock(expected)}",
        )

    def note_timeout(self, action: str) -> None:
        self.result.add(Status.SUSPICIOUS, f"ffprobe took over {CALL_TIMEOUT} seconds {action}")

    def log(self, label: str, lines: list[str]) -> None:
        room = MAX_LOG_LINES - len(self.result.log)
        # Memory addresses differ on every run and mean nothing to the reader.
        cleaned = [re.sub(r" @ (0x)?[0-9a-f]+\]", "]", line) for line in lines]
        for line in list(dict.fromkeys(cleaned))[: max(0, min(room, 8))]:
            self.result.log.append(f"[{label}] {line}")
