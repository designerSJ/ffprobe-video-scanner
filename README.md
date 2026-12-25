# Video Scanner

A desktop app that uses ffprobe to check quickly whether videos are corrupted.

## Start

Double-click the file for your system:

| System | File | Install first |
| --- | --- | --- |
| Windows | `Video Scanner.bat` | [Python](https://www.python.org/downloads/) and [FFmpeg](https://ffmpeg.org/download.html) |
| macOS | `Video Scanner.command` | [Python](https://www.python.org/downloads/), then `brew install ffmpeg` |
| Linux | `Video Scanner.desktop` | On CachyOS: `sudo pacman -S --needed python ffmpeg` |

You need Python 3.10 or newer. A terminal window opens briefly each time. On macOS you may have to close it yourself.

If PySide6 is missing, the first start downloads it (about 100 MB) into a private folder. To avoid the download on CachyOS, run `sudo pacman -S pyside6`. Delete the folder to undo the setup:

- Windows: `%LOCALAPPDATA%\video-scanner`
- macOS: `~/Library/Application Support/video-scanner`
- Linux: `~/.local/share/video-scanner`

### Moving the app to macOS or Linux

Copy `Video Scanner.zip` and unpack it there. The zip keeps the executable marks that a plain copy from Windows loses. If you copied the files another way, open a terminal in the folder and run `chmod +x *.command *.desktop *.sh` once.

- **macOS** may block the first start because the app is not signed. Open System Settings > Privacy & Security and choose Open Anyway.
- **Linux** may ask whether you trust the file the first time. Keep `Video Scanner.desktop` in the app folder, because it looks for the app next to itself. If your file manager opens it as text, run `video-scanner.sh` instead.

After changing the app, run `python make_zip.py` to rebuild the zip.

## Use

Drop videos or folders on the window. Scanning starts at once, and folders include their subfolders. Right-click a video to play it, show it in its folder, copy its path or scan it again.

| Status | Meaning |
| --- | --- |
| OK | No problem in the parts that were checked |
| Suspicious | Something is unusual. Play the file to be sure |
| Corrupted | The file cannot be opened, is cut off, or has damaged data |
| Not scanned | The file could not be read, or ffprobe could not run |

The app only reads your videos. It never changes them.

## What the quick scan checks

1. The file opens and contains video.
2. The video data continues to the expected end.
3. A few frames decode at the start, 25%, 50%, 75% and near the end.
4. No part of the file is blank. The app reads up to 2,000 tiny spots, so it can miss a small hole in a large file.

## What it can miss

- Small damage between the checked points. Only decoding the whole video finds that: `ffmpeg -v error -i video.mp4 -f null -`
- `.ts` and `.mpg` files that were cut short. These formats do not record their full length, and what is left plays normally.
- Damaged audio.

## If drag and drop does nothing

Windows blocks drops from File Explorer onto apps that run as administrator. Start the app normally.

## Tests

`python -m unittest discover tests` (needs ffmpeg as well)
