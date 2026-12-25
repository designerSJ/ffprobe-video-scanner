"""Starts the app. The double-click files for Windows, macOS and Linux all run this.

If PySide6 is missing, it is installed once into a private environment in the
user's data folder, so the system Python is left alone.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WINDOWS = sys.platform == "win32"
MINIMUM = (3, 10)


class LaunchError(Exception):
    pass


def data_folder() -> Path:
    if WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "video-scanner"


def say(message: str) -> None:
    print(message, flush=True)
    # A script started from a Linux file manager may have no terminal to print to.
    if sys.platform.startswith("linux") and not sys.stdout.isatty() and shutil.which("notify-send"):
        subprocess.run(["notify-send", "Video Scanner", message], check=False)


def find_python() -> Path:
    """Return a Python that has PySide6, setting one up if needed."""
    if importlib.util.find_spec("PySide6") and importlib.util.find_spec("PySide6.QtWidgets"):
        return Path(sys.executable)

    env = data_folder() / "env"
    python = env / ("Scripts/python.exe" if WINDOWS else "bin/python")
    ready = env / "ready"  # written last, so an interrupted setup starts over
    # The second check catches a system update that removed the Python this was built with.
    if ready.exists() and python.exists():
        return python

    say("First start: downloading PySide6 (about 100 MB). This happens only once.")
    try:
        env.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([sys.executable, "-m", "venv", "--clear", str(env)], check=True)
        subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check",
             "-r", str(HERE / "requirements.txt")],
            check=True,
        )
        ready.touch()
    except (OSError, subprocess.CalledProcessError) as error:
        raise LaunchError(
            f"Setup failed: {error}\nCheck your internet connection and try again."
        ) from error
    return python


def start(python: Path, args: list) -> None:
    """Open the app so that it keeps running after this window closes."""
    options = {}
    if WINDOWS:
        windowless = python.with_name("pythonw.exe")
        python = windowless if windowless.exists() else python
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True

    log = Path(tempfile.gettempdir()) / f"video-scanner-{os.getpid()}.log"
    try:
        with open(log, "wb") as output:
            process = subprocess.Popen(
                [str(python), str(HERE / "app.py"), *args],
                stdin=subprocess.DEVNULL, stdout=output, stderr=output, **options,
            )
        try:
            code = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return  # still open, so it started properly
        if code:
            details = log.read_text("utf-8", "replace").strip()
            raise LaunchError(f"The app stopped with code {code}.\n{details}")
    finally:
        try:
            log.unlink()
        except OSError:
            pass  # Windows keeps the file while the app is open


def main() -> int:
    try:
        if sys.version_info < MINIMUM:
            raise LaunchError("Python 3.10 or newer is needed. This is " + sys.version.split()[0])
        start(find_python(), sys.argv[1:])
        return 0
    except LaunchError as error:
        say(str(error))
        if sys.stdin and sys.stdin.isatty():
            try:
                input("\nPress Enter to close.")
            except EOFError:
                pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
