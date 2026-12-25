"""Create an HTTPS bootstrap and its .tar.gz from a trusted build_release.py bundle."""

import gzip
import json
import re
import sys
import tarfile
from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

# In isolated builds (-I) Python omits even the entry script's directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_release import FILENAME, REQUIRED_WHEELS, digest

TEMPLATE = Path(__file__).resolve().parents[1] / "packaging/online.sh"
URL = re.compile(
    r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?"
    r"(?:/[a-zA-Z0-9_~+.-]+)*/([a-zA-Z0-9][a-zA-Z0-9_+.-]*\.tar\.gz)"
)


def archive_name(url):
    # The literal also goes into a single-quoted shell argument. Exclude credentials,
    # query strings, curl globbing and shell metacharacters at the source.
    match = URL.fullmatch(url)
    if not match:
        raise ValueError("Expected a plain HTTPS URL ending in a .tar.gz filename.")
    parts = urlsplit(url)
    if (
        parts.port == 0
        or any(not label.strip("-") for label in parts.hostname.split("."))
        or any(part in (".", "..") for part in parts.path.split("/"))
    ):
        raise ValueError("Invalid HTTPS host, port or archive path.")
    return match[1]


def release_files(bundle):
    packaging = bundle / "packaging"
    manifest = packaging / "release.json"
    if packaging.is_symlink() or (packaging / "wheels").is_symlink():
        raise ValueError("Unexpected symlink in release bundle.")
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("Expected a regular release manifest.")
    data = json.loads(manifest.read_bytes())
    if (
        data["schema"] != 1
        or data["platform"] != "linux-x86_64"
        or data["runtime"] != "runtime.tar.gz"
        or not isinstance(data["wheels"], dict)
        or data["wheels"].keys() != REQUIRED_WHEELS
    ):
        raise ValueError("Expected a complete Linux x86_64 release bundle.")
    files = [bundle / "install.sh", packaging / "install.py", packaging / "bash_setup.py", manifest]
    pinned = {packaging / "runtime.tar.gz": data["runtime_sha256"]}
    for record in data["wheels"].values():
        name = record["filename"]
        if not FILENAME.fullmatch(name):
            raise ValueError(f"Invalid wheel filename: {name!r}")
        wheel = packaging / "wheels" / name
        if wheel in pinned:
            raise ValueError(f"Duplicate wheel filename: {name}")
        pinned[wheel] = record["sha256"]
    files.extend(pinned)
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular release file: {path}")
        if path in pinned and digest(path) != pinned[path]:
            raise ValueError(f"Release SHA-256 mismatch for {path.name}")
    return files


def pack(bundle, files, target):
    with (
        target.open("xb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w|") as archive,
    ):
        for path in files:
            info = tarfile.TarInfo(path.relative_to(bundle).as_posix())
            info.mode = 0o755 if path.name == "install.sh" else 0o644
            with path.open("rb") as stream:
                info.size = path.stat().st_size
                archive.addfile(info, stream)


def build(bundle, url, output):
    name = archive_name(url)
    destination = output.resolve()
    if output.is_symlink() or destination.exists() or destination.is_relative_to(bundle.resolve()):
        raise ValueError("Choose a new output directory outside the release bundle.")
    files = release_files(bundle)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        stage = Path(scratch) / "online"
        stage.mkdir()
        archive = stage / name
        pack(bundle, files, archive)
        script = TEMPLATE.read_text().replace("@ARCHIVE_URL@", url)
        installer = stage / "install.sh"
        installer.write_text(script.replace("@ARCHIVE_SHA256@", digest(archive)))
        installer.chmod(0o755)
        stage.rename(destination)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--url", required=True, help="Public HTTPS URL of the .tar.gz archive")
    parser.add_argument("--output", type=Path, required=True, help="New directory for both files")
    args = parser.parse_args()
    try:
        build(args.bundle, args.url, args.output)
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        parser.exit(1, f"build online installer: {exc}\n")


if __name__ == "__main__":
    main()
