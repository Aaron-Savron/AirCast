# AirCast TV

Plays the movies and shows on a Windows PC on an AirPlay TV (built for an Element / Xumo TV), with sound,
subtitles, resume, and a black-faced hi-fi style remote on screen. It also mirrors the PC screen.

![AirCast TV](app/icon_1024.png)

## Install

1. Download **AirCast.exe** from the [latest release](../../releases/latest).
2. Open it. It installs itself, adds **AirCast TV** to the Start menu, and opens.
   Windows may say it protected your PC the first time: click **More info**, then **Run anyway**.
3. Press **Pair**, choose the TV, and type the 4-digit code the TV shows.

The first start downloads ffmpeg (the video tools, about 150 MB) if the computer doesn't have it.

AirCast checks for a new version every few hours. A new version downloads in the background and starts the next
time AirCast opens, or straight away with **Restart now**.

## What it finds

Videos over 40 MB in Videos, Downloads and Movies, including episodes inside zip files (played straight from
the zip). Anything else: **Open a file…**.

## Developing

```
pip install -r requirements.txt
python app/app.py
```

- `app/app.py`: the local server, library, player and pairing; the window is Microsoft Edge in app mode.
- `app/ui/`: the page.
- `mirror.py`: the AirPlay 2 casting engine (screen mirroring stream with video and audio).
- `aircast.py`: pairing, TV discovery and a command line tool.
- `research/AIRPLAY_RESEARCH.md`: notes on the AirPlay endpoints and authentication.

### Releasing

```
git tag v1.0.1
git push origin v1.0.1
```

GitHub Actions builds `AirCast.exe` and publishes the release; installed copies pick it up on their own.
