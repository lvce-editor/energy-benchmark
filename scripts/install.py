"""Download, verify and unpack the exact macOS releases in config/editors.lock.json."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "config/editors.lock.json"
APPS = ROOT / ".tmp/apps"


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(entry, archive):
    if not archive.exists():
        print(f"Downloading {entry['id']} {entry['version']}", flush=True)
        # Some CDNs (Cursor) reject urllib's default user agent.
        request = urllib.request.Request(entry["url"], headers={"User-Agent": "Mozilla/5.0"})
        partial = archive.with_suffix(archive.suffix + ".part")
        with urllib.request.urlopen(request) as response, partial.open("wb") as destination:
            shutil.copyfileobj(response, destination)
        partial.replace(archive)
    actual = checksum(archive)
    if actual != entry["sha256"]:
        raise ValueError(f"Checksum mismatch for {entry['id']}: {actual}")


def find_app(directory, wanted=None):
    apps = sorted(path for path in Path(directory).iterdir() if path.suffix == ".app")
    if wanted:
        apps = [path for path in apps if path.name == wanted]
    if len(apps) != 1:
        raise FileNotFoundError(f"expected exactly one .app in {directory}, found {[a.name for a in apps]}")
    return apps[0]


def check_entry_point(entry, app):
    """Prove that an Electron build such as LVCE's memory optimized one starts from the expected file."""
    expected = entry.get("electronMain")
    if not expected:
        return None
    package_json = app / "Contents/Resources/app/package.json"
    actual = json.loads(package_json.read_text()).get("main")
    if actual != expected:
        raise ValueError(f"{entry['id']} starts from {actual!r} instead of {expected!r}")
    if not (package_json.parent / expected).is_file():
        raise FileNotFoundError(f"{entry['id']} entry point is missing: {expected}")
    return actual


def app_executable(app):
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    executable = app / "Contents/MacOS" / info["CFBundleExecutable"]
    if not executable.exists():
        raise FileNotFoundError(f"bundle executable missing: {executable}")
    return executable, info


def extract(entry, archive, destination):
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    if archive.suffix == ".zip":
        subprocess.run(["ditto", "-x", "-k", str(archive), str(destination)], check=True)
    elif archive.suffix == ".dmg":
        mount = Path(tempfile.mkdtemp(prefix="energy-dmg-"))
        # "Y" accepts a license agreement if the image carries one.
        subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-noverify",
                        "-mountpoint", str(mount), str(archive)], input=b"Y\n", check=True,
                       stdout=subprocess.DEVNULL)
        try:
            app = find_app(mount, entry.get("app"))
            subprocess.run(["ditto", str(app), str(destination / app.name)], check=True)
        finally:
            subprocess.run(["hdiutil", "detach", "-force", str(mount)], check=False, stdout=subprocess.DEVNULL)
    else:
        raise ValueError(f"unsupported archive type: {archive.name}")
    app = find_app(destination, entry.get("app"))
    subprocess.run(["xattr", "-cr", str(app)], check=False)
    executable, info = app_executable(app)
    manifest = {"app": app.name, "executable": str(executable.relative_to(destination)),
                "bundleId": info.get("CFBundleIdentifier"), "bundleVersion": info.get("CFBundleShortVersionString"),
                # Shows whether the measured executable runs natively on the arm64 runner.
                "architectures": subprocess.run(["lipo", "-archs", str(executable)], capture_output=True,
                                                text=True, check=False).stdout.split()}
    electron_main = check_entry_point(entry, app)
    if electron_main:
        manifest["electronMain"] = electron_main
    (destination / "install.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--editors", default=None, help="comma-separated editor ids")
    args = parser.parse_args()
    entries = json.loads(LOCK.read_text())
    by_id = {entry["id"]: entry for entry in entries}
    ids = list(by_id) if args.editors is None else args.editors.split(",")
    if not ids or len(ids) != len(set(ids)) or set(ids) - by_id.keys():
        parser.error("unknown or duplicate editor")
    APPS.mkdir(parents=True, exist_ok=True)
    for editor_id in ids:
        entry = by_id[editor_id]
        archive = APPS / entry["archive"]
        download(entry, archive)
        manifest = extract(entry, archive, APPS / editor_id)
        print(f"Verified {editor_id} {entry['sha256']} -> {manifest}", flush=True)


if __name__ == "__main__":
    main()
