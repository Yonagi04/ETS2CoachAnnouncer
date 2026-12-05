# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone ETS2CoachAnnouncer.exe (Windows x64)."""
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "coach-settings.json"), "."),
    (str(ROOT / "announcements.json"), "."),
    (str(ROOT / "station-names.json"), "."),
    (str(ROOT / "station-map-ets2-1.62.tsv"), "."),
]
binaries = []
hiddenimports = [
    "webui",
    "speech",
    "edge_tts",
    "aiohttp",
    "certifi",
    "soundfile",
    "cffi",
    "_cffi_backend",
    "winsound",
    "webbrowser",
]

datas += collect_data_files("certifi")
sf_datas, sf_binaries, sf_hidden = collect_all("_soundfile_data")
datas += sf_datas
binaries += sf_binaries
hiddenimports += sf_hidden

EXCLUDES = [
    "torch", "torchaudio", "torchvision",
    "tensorflow", "keras", "tensorboard", "h5py", "onnx",
    "scipy", "matplotlib", "seaborn", "pandas", "sklearn", "scikit-learn",
    "cv2", "PIL", "Pillow", "dlib", "face_recognition", "ultralytics",
    "librosa", "numba", "llvmlite", "soxr", "pydub", "audioread",
    "PyQt5", "PyQt6", "PySide2", "PySide6", "tkinter", "_tkinter", "wx",
    "openai", "anthropic", "google", "zhipuai", "lmstudio",
    "selenium", "boto3", "botocore", "sympy", "networkx",
    "uvicorn", "starlette", "pydantic", "fastmcp", "mcp", "grpc",
    "pytest", "IPython", "jupyter", "notebook", "zmq", "redis", "scapy",
    "lxml", "bs4", "beautifulsoup4", "requests", "httpx", "websockets",
    "cryptography", "Authlib", "jwt", "PyJWT", "pyinstaller",
]

a = Analysis(
    [str(ROOT / "coach.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="ETS2CoachAnnouncer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
