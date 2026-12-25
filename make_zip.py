"""Build "Video Scanner.zip". Run it again after changing the app.

macOS and Linux only run a double-clicked file that is marked executable. Windows
cannot store that mark on disk, but a zip can carry it.
"""

import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXECUTABLE = ["Video Scanner.command", "Video Scanner.desktop", "video-scanner.sh"]
PLAIN = [
    "Video Scanner.bat", "launch.py", "app.py", "scanner.py", "requirements.txt", "README.md",
    "make_zip.py", "tests/test_scanner.py",
]
UNIX = 3

target = HERE / "Video Scanner.zip"
with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
    for name in EXECUTABLE + PLAIN:
        data = (HERE / name).read_bytes()
        if name in EXECUTABLE and b"\r" in data:
            raise SystemExit(f"{name} has Windows line endings, so it would not run")
        info = zipfile.ZipInfo(f"Video Scanner/{name}", time.localtime()[:6])
        info.create_system = UNIX
        info.external_attr = (0o100755 if name in EXECUTABLE else 0o100644) << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, data)
print(f"Created {target}")
