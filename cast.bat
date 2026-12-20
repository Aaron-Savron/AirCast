@echo off
rem Drag a video file onto this, or run: cast.bat "movie.mkv" [--audio-track 1] [--start 0:45:00]
rem Live lip-sync tweak while playing: edit av_offset.txt (ms, negative = audio earlier).
if "%~1"=="" (
  echo Mirroring the screen. Ctrl+C to stop.
  python "%~dp0mirror.py"
) else (
  python "%~dp0mirror.py" --file "%~1" %2 %3 %4 %5 %6
)
pause
