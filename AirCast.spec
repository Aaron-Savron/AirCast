# PyInstaller recipe for AirCast.exe (one file, no console window).
#   pyinstaller --noconfirm AirCast.spec      ->  dist/AirCast.exe
from PyInstaller.utils.hooks import collect_all

datas = [("app/ui", "ui")]
binaries = []
hiddenimports = ["mirror", "aircast", "app", "appsetup", "version", "tkinter", "tkinter.filedialog"]
for pkg in ("pyatv", "zeroconf", "srptools", "chacha20poly1305_reuseable"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(
    ["app/launcher.py"],
    pathex=["app", "."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["pytest", "IPython", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="AirCast",
    icon="app/aircast.ico",
    console=False,
    upx=False,
    runtime_tmpdir=None,
)
