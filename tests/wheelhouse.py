import base64
import csv
import hashlib
import io
import re
import zipfile


def make_wheel(directory, name, version, requires=(), *, modules=None, tag="py3-none-any"):
    """Write a reproducible synthetic wheel with importable code and RECORD."""
    distribution = re.sub(r"[-_.]+", "_", name).lower()
    info = f"{distribution}-{version}.dist-info"
    if modules is None:
        modules = {f"{distribution}.py": f"__version__ = {version!r}\n"}
    metadata = f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\n"
    metadata += "".join(f"Requires-Dist: {requirement}\n" for requirement in requires)
    wheel = f"Wheel-Version: 1.0\nGenerator: rve-tests\nRoot-Is-Purelib: true\nTag: {tag}\n"
    files = {
        **modules,
        f"{info}/METADATA": metadata + "\n",
        f"{info}/WHEEL": wheel,
    }

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{distribution}-{version}-{tag}.whl"
    with zipfile.ZipFile(path, "w") as archive:
        record = io.StringIO()
        writer = csv.writer(record, lineterminator="\n")
        for filename, contents in sorted(files.items()):
            payload = contents.encode()
            archive.writestr(zipfile.ZipInfo(filename), payload)
            digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=")
            writer.writerow((filename, "sha256=" + digest.decode(), len(payload)))
        writer.writerow((f"{info}/RECORD", "", ""))
        archive.writestr(zipfile.ZipInfo(f"{info}/RECORD"), record.getvalue())
    return path
