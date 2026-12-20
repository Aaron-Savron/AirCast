"""Entry point of the packaged AirCast.exe.

`AirCast.exe`            opens the app
`AirCast.exe --mirror …` runs the casting engine (mirror.py) as a helper process of the app
"""
import os
import sys


def _std_streams() -> None:
    """A windowed exe starts with no sys.stdout; reattach the pipes the app hands its helpers."""
    for fd, name, mode in ((0, "stdin", "r"), (1, "stdout", "w"), (2, "stderr", "w")):
        if getattr(sys, name) is None:
            try:
                setattr(sys, name, open(fd, mode, buffering=1, encoding="utf-8", errors="replace", closefd=False))
            except OSError:
                setattr(sys, name, open(os.devnull, mode, encoding="utf-8"))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--mirror":
        _std_streams()
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:  # noqa: BLE001
            pass
        sys.argv = ["mirror.py", *sys.argv[2:]]
        import runpy
        runpy.run_module("mirror", run_name="__main__", alter_sys=True)
    else:
        import appsetup as _pk
        _pk.ensure_installed()
        import app
        app.main()
