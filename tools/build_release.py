"""Build standalone ETS2CoachAnnouncer.exe and package a GitHub Release zip."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "ETS2CoachAnnouncer.spec"
DIST_EXE = ROOT / "dist" / "ETS2CoachAnnouncer.exe"
RELEASE_FILES = (
    "ETS2CoachSidecar.dll",
    "coach-settings.json",
    "README.md",
    "NOTICE-STATION-MAP.txt",
    "TRUCKDASH-LICENSE.txt",
    "sdk_license.txt",
)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="v0.4", help="release version tag for archive naming (default: v0.4)")
    parser.add_argument("--skip-build", action="store_true", help="reuse existing dist/ETS2CoachAnnouncer.exe")
    args = parser.parse_args()

    if not args.skip_build:
        cmd = [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", str(SPEC)]
        print("Running:", " ".join(cmd), flush=True)
        subprocess.run(cmd, cwd=ROOT, check=True)

    if not DIST_EXE.is_file():
        raise SystemExit(f"Missing built executable: {DIST_EXE}")

    release_dir = ROOT / "release"
    bundle_name = f"ETS2CoachAnnouncer-{args.version}-win64"
    stage_dir = release_dir / bundle_name
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(DIST_EXE, stage_dir / DIST_EXE.name)
    for rel in RELEASE_FILES:
        src = ROOT / rel
        if not src.is_file():
            raise SystemExit(f"Missing required release file: {src}")
        shutil.copy2(src, stage_dir / src.name)

    checksum_lines = [
        f"{sha256(p)}  {p.name}"
        for p in sorted(stage_dir.iterdir(), key=lambda x: x.name.lower())
        if p.is_file()
    ]
    (stage_dir / "RELEASE-SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    zip_path = release_dir / f"{bundle_name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for file_path in sorted(stage_dir.iterdir(), key=lambda x: x.name.lower()):
            if file_path.is_file():
                archive.write(file_path, arcname=f"{bundle_name}/{file_path.name}")

    exe_mb = DIST_EXE.stat().st_size / (1024 * 1024)
    zip_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"Built EXE: {DIST_EXE} ({exe_mb:.1f} MB)", flush=True)
    print(f"Built Release ZIP: {zip_path} ({zip_mb:.1f} MB)", flush=True)


if __name__ == "__main__":
    main()
