"""Shared storage for wheels selected by a resolver or a trusted project lock."""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import warnings
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from ..errors import Issue
from .store import atomic_write

if TYPE_CHECKING:
    from ..backends.targets import Source, Target

_SHA256 = re.compile(r"[0-9a-f]{64}")
_WHEEL = re.compile(r"[A-Za-z0-9_.!+-]+\.whl")
_ACCEPT = "application/vnd.pypi.simple.v1+json, application/vnd.pypi.simple.v1+html;q=0.2, text/html;q=0.1"
_CHUNK = 1024 * 1024
_LINK_UNAVAILABLE = {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP}
_preview_dir: ContextVar[Path | None] = ContextVar("preview_dir", default=None)


@contextmanager
def preview_wheels():
    """Keep new direct wheels private to this solve, with existing cache read-through."""
    with tempfile.TemporaryDirectory(prefix="rve-preview-") as scratch:
        token = _preview_dir.set(Path(scratch))
        try:
            yield
        finally:
            _preview_dir.reset(token)


@dataclass(frozen=True)
class _Candidate:
    filename: str
    location: Path | str
    sha256: str | None = None
    requires_python: str | None = None


def _digest(value):
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise Issue(3, "Invalid wheel SHA-256 digest")
    return value


def _filename(value):
    if not isinstance(value, str) or not _WHEEL.fullmatch(value):
        raise Issue(3, "Invalid wheel filename")
    try:
        parse_wheel_filename(value)
    except InvalidWheelFilename:
        raise Issue(3, "Invalid wheel filename") from None
    return value


def _data() -> Path:
    return Path.home().resolve() / ".local/share/rve"


def _trusted(path: Path, mode, label: str):
    return _trusted_stat(path.lstat(), mode, label)


def _trusted_stat(metadata, mode, label: str):
    if (
        not mode(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise Issue(3, f"Untrusted {label}")
    return metadata


def _directory(path: Path, *, create: bool) -> bool:
    home = Path.home().resolve()
    parts = path.relative_to(home).parts
    directories = [home, *(home.joinpath(*parts[:i]) for i in range(1, len(parts) + 1))]
    try:
        for directory in directories:
            if create:
                directory.mkdir(mode=0o700, exist_ok=True)
            _trusted(directory, stat.S_ISDIR, "artifact directory")
    except FileNotFoundError:
        return False
    except OSError:
        raise Issue(3, "Could not access the artifact directory") from None
    return True


@contextmanager
def _digest_lock(digest: str, *, create: bool = True):
    directory = _data() / "locks"
    if not _directory(directory, create=create):
        raise Issue(3, "Could not create the artifact lock directory")
    descriptor = None
    try:
        descriptor = os.open(
            directory / (digest + ".lock"),
            (os.O_CREAT if create else 0) | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        lock = _trusted_stat(os.fstat(descriptor), stat.S_ISREG, "artifact lock file")
        if lock.st_nlink != 1:
            raise Issue(3, "Untrusted artifact lock file")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    except (OSError, Issue) as error:
        if descriptor is not None:
            os.close(descriptor)
        if isinstance(error, Issue):
            raise
        raise Issue(3, "Could not acquire the artifact digest lock") from None
    try:
        yield
    finally:
        os.close(descriptor)


def _copy_and_hash(source, output=None) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    while data := source.read(_CHUNK):
        hasher.update(data)
        size += len(data)
        if output is not None:
            output.write(data)
    return hasher.hexdigest(), size


def _check_file(path: Path, digest: str, *, verify: bool) -> int:
    metadata = _trusted(path, stat.S_ISREG, "artifact file (expected a regular file)")
    if verify:
        with path.open("rb") as file:
            actual, _ = _copy_and_hash(file)
        if actual != digest:
            raise Issue(3, f"SHA-256 mismatch for {path.name} ({digest})")
    return metadata.st_size


def _path(digest: str, filename: str) -> Path:
    return _data() / "artifacts/sha256" / digest / filename


def _workspace_id(root: Path) -> str:
    return hashlib.sha256(os.fsencode(root.resolve())).hexdigest()


def _sidecar(path: Path) -> Path:
    # Keep the name bounded even for a wheel at the filesystem's name limit.
    key = hashlib.sha256(path.name.encode()).hexdigest()
    return path.with_name(f".owners-{key}.json")


def _ownership(path: Path, owners: set[str]) -> str:
    record = {
        "schema": 1,
        "sha256": path.parent.name,
        "filename": path.name,
        "owners": sorted(owners),
    }
    return json.dumps(record, sort_keys=True) + "\n"


def _owners(path: Path) -> set[str] | None:
    """Missing records are distinct from damaged ones. Neither authorizes deletion."""
    record = _sidecar(path)
    try:
        metadata = _trusted(record, stat.S_ISREG, "artifact ownership record")
        if metadata.st_nlink != 1:
            return None
        raw = record.read_text(encoding="utf-8")
        entries = json.loads(raw)["owners"]
        if not isinstance(entries, list) or not entries:
            return None
        owners = {_digest(entry) for entry in entries}
        # Require the exact canonical encoding, including wheel identity. Reject
        # duplicate keys, duplicate owners, unknown versions and partial writes.
        return owners if raw == _ownership(path, owners) else None
    except FileNotFoundError:
        return set()
    except (Issue, ValueError, KeyError, TypeError, RecursionError):
        return None


def _claim(path: Path, root: Path, *, published: bool = False):
    """Called under the digest lock, after verification and before returning a hit."""
    try:
        owners = _owners(path)
        # Never adopt a legacy hit: it could already be in use by other projects.
        if owners is None or (not owners and not published):
            return
        owner = _workspace_id(root)
        if owner not in owners:
            atomic_write(_sidecar(path), _ownership(path, owners | {owner}))
    except OSError:
        raise Issue(3, f"Could not register cached wheel {path.name}") from None


def _cached(path: Path, digest: str) -> int | None:
    try:
        if _directory(path.parent, create=False):
            return _check_file(path, digest, verify=True)
    except FileNotFoundError:
        return None
    except OSError:
        raise Issue(3, f"Could not read artifact {path.name} ({digest})") from None
    return None


def path_for(wheel: dict) -> Path:
    """Return a verified, regular file from a preview or the user's store."""
    filename = _filename(wheel.get("filename"))
    digest = _digest(wheel.get("sha256"))
    if (scratch := _preview_dir.get()) is not None:
        path = scratch / digest / filename
        if path.exists():
            _check_file(path, digest, verify=True)
            return path
    path = _path(digest, filename)
    if _cached(path, digest) is None:
        raise Issue(3, f"Missing cached wheel {filename} ({digest})")
    return path


def _stat(stats: dict, **values):
    for key, amount in values.items():
        stats[key] += amount


def _safe_url(url: str):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("invalid wheel index URL")
    return parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], fragment="")


def _credentials(clean_url, source: Source):
    configured = urlsplit(source.location)
    clean_source = _safe_url(source.location)
    if (
        configured.username is not None
        and clean_url.scheme == clean_source.scheme
        and clean_url.netloc == clean_source.netloc
    ):
        return unquote(configured.username), unquote(configured.password or "")


def _request(url: str, source: Source, *, accept: str | None = None):
    clean_url = _safe_url(url)
    request = Request(clean_url.geturl(), headers={"Accept": accept} if accept else {})
    if credentials := _credentials(clean_url, source):
        user, password = credentials
        token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        request.add_unredirected_header("Authorization", "Basic " + token)
    return urlopen(request, timeout=30)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            link = dict(attrs)
            if link.get("href"):
                self.links.append(link)


def _index_candidates(source: Source, name: str) -> list[_Candidate]:
    try:
        index = _safe_url(source.location)
        project = index._replace(path=index.path.rstrip("/") + "/" + name + "/")
        with _request(project.geturl(), source, accept=_ACCEPT) as response:
            content = response.read()
            base = _safe_url(response.geturl()).geturl()
            media_type = response.headers.get_content_type()
        if media_type == "application/vnd.pypi.simple.v1+json":
            return [
                _Candidate(
                    entry["filename"],
                    urljoin(base, entry["url"]),
                    entry.get("hashes", {}).get("sha256"),
                    entry.get("requires-python"),
                )
                for entry in json.loads(content)["files"]
            ]

        parser = _Links()
        parser.feed(content.decode("utf-8"))
        candidates = []
        for link in parser.links:
            url = urljoin(base, link["href"])
            parts = urlsplit(url)
            filename = unquote(parts.path.rsplit("/", 1)[-1])
            digest = parse_qs(parts.fragment).get("sha256", [None])[0]
            candidates.append(_Candidate(filename, url, digest, link.get("data-requires-python")))
        return candidates
    except HTTPError as error:
        raise Issue(
            3, f"Wheel index returned HTTP {error.code} for {name}", source=source.id
        ) from None
    except (OSError, HTTPException, ValueError, TypeError, KeyError):
        raise Issue(3, f"Could not read the wheel index for {name}", source=source.id) from None


def _source_candidates(source: Source, name: str, exact: str | None) -> list[_Candidate]:
    if source.kind == "index":
        return _index_candidates(source, name)
    if source.kind != "wheelhouse":
        raise Issue(3, "Unknown wheel source kind", source=source.id)
    directory = source.root / Path(source.location)
    try:
        if exact is not None:
            path = directory / exact
            path.lstat()
            return [_Candidate(exact, path)]
        return [_Candidate(path.name, path) for path in directory.glob("*.whl")]
    except FileNotFoundError:
        return []
    except OSError:
        raise Issue(3, "Could not read the configured wheelhouse", source=source.id) from None


def _rank(filename: str, name: str, version: Version, tags: dict[str, int]) -> int | None:
    try:
        if not _WHEEL.fullmatch(filename):
            return None
        wheel_name, wheel_version, _, supported = parse_wheel_filename(filename)
    except (InvalidWheelFilename, TypeError):
        return None
    if name != wheel_name or version != wheel_version:
        return None
    return min((tags[str(tag)] for tag in supported if str(tag) in tags), default=None)


def _pip_location(candidate: _Candidate, source: Source) -> str:
    if isinstance(candidate.location, Path):
        return candidate.location.absolute().as_uri()
    url = _safe_url(candidate.location)
    if unquote(url.path.rsplit("/", 1)[-1]) != candidate.filename:
        raise ValueError("Expected a direct wheel URL")
    if credentials := _credentials(url, source):
        user, password = (quote(value, safe="") for value in credentials)
        url = url._replace(netloc=f"{user}:{password}@{url.netloc}")
    # Only one literal URL may enter pip's requirements-file parser.
    location = url.geturl()
    if re.search(r"[\s\\]|\$\{", location):
        raise ValueError("Invalid wheel URL")
    return location


@contextmanager
def _open_candidate(candidate: _Candidate, source: Source, pip_target: Target | None = None):
    try:
        if isinstance(candidate.location, Path) and not stat.S_ISREG(
            candidate.location.lstat().st_mode
        ):
            raise Issue(
                3, f"Expected a regular source wheel for {candidate.filename}", source=source.id
            )
        if pip_target is not None:
            from ..backends import pip

            location = _pip_location(candidate, source)
            with pip.download(pip_target.path, location, candidate.filename, source) as file:
                yield file
            return
        if isinstance(candidate.location, Path):
            file = candidate.location.open("rb")
        else:
            file = _request(candidate.location, source)
        with file:
            yield file
    except (OSError, HTTPException, ValueError):
        raise Issue(3, f"Could not fetch wheel {candidate.filename}", source=source.id) from None


def _publish(
    candidate: _Candidate,
    digest: str,
    source,
    stats: dict,
    buffered=None,
    *,
    skip_mismatch=False,
    pip_target: Target | None = None,
):
    path = _path(digest, candidate.filename)
    with _digest_lock(digest):
        cached_size = _cached(path, digest)
        if cached_size is not None:
            _claim(path, source.root)
            if buffered is None:
                _stat(stats, hits=1, reused_bytes=cached_size)
            return True
        if not _directory(path.parent, create=True):
            raise Issue(3, "Could not create the artifact directory")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=".fetch-", delete=False
            ) as output:
                temporary = Path(output.name)
                if buffered is None:
                    with _open_candidate(candidate, source, pip_target) as file:
                        actual, size = _copy_and_hash(file, output)
                    _stat(stats, fetched=1, fetched_bytes=size)
                else:
                    buffered.seek(0)
                    actual, _ = _copy_and_hash(buffered, output)
                if actual != digest:
                    if skip_mismatch:
                        return False
                    raise Issue(
                        3, f"SHA-256 mismatch for {candidate.filename} ({digest})", source=source.id
                    )
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            _claim(path, source.root, published=True)
        except OSError:
            raise Issue(
                3, f"Could not store wheel {candidate.filename}", source=source.id
            ) from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return True


def import_wheel(path: Path, target: Target, source: Source) -> tuple[str, str, dict]:
    """Snapshot an explicit local wheel in the same verified store as index downloads."""
    filename = _filename(path.name)
    name, version, _, tags = parse_wheel_filename(filename)
    if not set(map(str, tags)).intersection(target.tags):
        raise Issue(3, f"{filename} 与目标解释器或平台不兼容")
    if not path.is_file():
        raise Issue(2, f"找不到本地 wheel 文件 {filename}")
    with path.open("rb") as stream:
        digest, _ = _copy_and_hash(stream)
        if (scratch := _preview_dir.get()) is not None:
            (scratch / digest).mkdir(exist_ok=True)
            _verified_copy(path, scratch / digest / filename, digest)
        else:
            _publish(_Candidate(filename, path), digest, source, {}, buffered=stream)
    return name, str(version), {"filename": filename, "sha256": digest}


def _choose(candidates, name, version, tags, python, approved, exact):
    ranked = []
    for candidate in candidates:
        if exact is not None and candidate.filename != exact:
            continue
        if candidate.sha256 is not None and (
            not isinstance(candidate.sha256, str) or candidate.sha256 not in approved
        ):
            continue
        priority = _rank(candidate.filename, name, version, tags)
        if priority is None:
            continue
        if candidate.requires_python and python:
            try:
                if not SpecifierSet(candidate.requires_python).contains(python, prereleases=True):
                    continue
            except InvalidSpecifier:
                continue
        ranked.append((priority, candidate.filename, candidate.sha256 or "", candidate))
    return [item[-1] for item in sorted(ranked, key=lambda item: item[:3])]


def _fetch_one(name, lock, target, source, stats, *, use_pip):
    pip_target = target if use_pip else None
    version = Version(lock["version"])
    tags = {str(tag): priority for priority, tag in enumerate(target.tags)}
    exact = _filename(lock["filename"]) if "filename" in lock else None
    if exact is None:
        approved = {_digest(value) for value in lock["hashes"]}
    else:
        approved = {_digest(lock["sha256"])}
        if _rank(exact, name, version, tags) is None:
            raise Issue(
                3, f"Locked wheel {exact} is not compatible with the target", source=source.id
            )
        digest = next(iter(approved))
        with _digest_lock(digest):
            path = _path(digest, exact)
            cached_size = _cached(path, digest)
            if cached_size is not None:
                _claim(path, source.root)
                _stat(stats, hits=1, reused_bytes=cached_size)
                return {"version": lock["version"], "filename": exact, "sha256": digest}

    candidates = _choose(
        _source_candidates(source, name, exact),
        name,
        version,
        tags,
        target.identity.get("version"),
        approved,
        exact,
    )
    for candidate in candidates:
        digest = candidate.sha256
        if digest is None and len(approved) == 1:
            digest = next(iter(approved))
        if digest is None:
            # An index without a hash needs a buffered read before its digest lock is known.
            if isinstance(candidate.location, Path):
                with _open_candidate(candidate, source) as file:
                    digest, _ = _copy_and_hash(file)
                if digest not in approved:
                    continue
                _publish(candidate, digest, source, stats, pip_target=pip_target)
            else:
                with tempfile.TemporaryFile() as buffered:
                    with _open_candidate(candidate, source, pip_target) as file:
                        digest, size = _copy_and_hash(file, buffered)
                    _stat(stats, fetched=1, fetched_bytes=size)
                    if digest not in approved:
                        continue
                    _publish(candidate, digest, source, stats, buffered)
        else:
            ambiguous = exact is None and candidate.sha256 is None and len(candidates) > 1
            if not _publish(
                candidate, digest, source, stats, skip_mismatch=ambiguous, pip_target=pip_target
            ):
                continue
        return {"version": lock["version"], "filename": candidate.filename, "sha256": digest}

    details = exact or f"{name}=={lock['version']}"
    raise Issue(3, f"No compatible wheel with an approved SHA-256 for {details}", source=source.id)


def fetch(
    lock: dict, target: Target, source: Source, *, stats: dict | None = None, use_pip: bool = False
) -> dict:
    """Fetch one verified wheel per package. Exact locks permit no substitutions."""
    counts = stats if stats is not None else {}
    for key in ("hits", "fetched", "fetched_bytes", "reused_bytes"):
        counts.setdefault(key, 0)
    wheels = {}
    for name, entry in sorted(lock.items()):
        if name != canonicalize_name(name) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise Issue(3, "Invalid package name in the wheel lock", source=source.id)
        try:
            wheels[name] = _fetch_one(name, entry, target, source, counts, use_pip=use_pip)
        except (InvalidVersion, KeyError, TypeError):
            raise Issue(3, f"Invalid wheel lock for {name}", source=source.id) from None
    return wheels


def _verified_copy(source: Path, destination: Path, digest: str):
    shutil.copyfile(source, destination)
    destination.chmod(0o600)
    _check_file(destination, digest, verify=True)


def stage(wheels: dict, directory: Path) -> Path:
    """Stage verified, relative wheel links in a private installation directory."""
    created = []
    copied = False
    files = [path_for(wheel) for wheel in wheels.values()]
    if len({file.name for file in files}) != len(files):
        raise Issue(3, "Wheel staging input contains duplicate filenames")
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _trusted(directory, stat.S_ISDIR, "staging directory")
        if any(directory.iterdir()):
            raise Issue(3, "Wheel staging directory must be empty")
        for artifact in files:
            link = directory / artifact.name
            try:
                link.symlink_to(os.path.relpath(artifact, directory.resolve()))
                created.append(link)
                if link.resolve(strict=True) != artifact:
                    raise Issue(3, f"Invalid staged link for {artifact.name}")
            except OSError as error:
                if error.errno not in _LINK_UNAVAILABLE or os.path.lexists(link):
                    raise
                created.append(link)
                _verified_copy(artifact, link, artifact.parent.name)
                copied = True
    except (OSError, Issue) as error:
        for path in created:
            path.unlink(missing_ok=True)
        if isinstance(error, Issue):
            raise
        raise Issue(3, "Could not stage verified wheels") from None
    if copied:
        warnings.warn(
            "Copied verified wheels because staging links are unavailable.",
            RuntimeWarning,
            stacklevel=2,
        )
    return directory


def _claimed_wheels(owner: str, protected: set[str]):
    directory = _data() / "artifacts/sha256"
    if not _directory(directory, create=False):
        return
    for folder in sorted(directory.iterdir()):
        if not _SHA256.fullmatch(folder.name) or folder.name in protected:
            continue
        try:
            _trusted(folder, stat.S_ISDIR, "artifact directory")
            paths = sorted(folder.glob("*.whl"))
        except (Issue, OSError):
            continue
        for path in paths:
            try:
                _filename(path.name)
                if owner in (_owners(path) or ()):
                    yield path
            except (Issue, OSError):
                continue


def _verified_claim(path: Path, owner: str):
    # The initial scan only avoids locking unrelated projects. Another fetch
    # may have registered a claim while we were waiting for the digest lock.
    try:
        if not _directory(path.parent, create=False):
            return None
        metadata = _trusted(path, stat.S_ISREG, "artifact file")
        if metadata.st_nlink != 1:
            return None
        _check_file(path, path.parent.name, verify=True)
        owners = _owners(path)
        if not owners or owner not in owners:
            return None
        # Reading can change atime. A new link, replacement or mutation must
        # invalidate this measurement even if the size is unchanged.
        current = path.lstat()
        if os.path.samestat(metadata, current) and metadata.st_ctime_ns == current.st_ctime_ns:
            return owners, metadata.st_blocks * 512
    except (Issue, OSError):
        return None


def clean_cache(root: Path, protected: set[str], *, apply: bool = False) -> dict:
    """Release this workspace's orphan claims, deleting only verified last copies.

    The caller holds the workspace writer lock while computing protection and
    applying it. The per-digest lock serializes claims by other workspaces.
    """
    report = {"count": 0, "bytes": 0, "shared": 0, "files": [], "released": 0}
    owner = _workspace_id(root)
    try:
        for path in _claimed_wheels(owner, protected):
            with _digest_lock(path.parent.name, create=False):
                claim = _verified_claim(path, owner)
                if claim is None:
                    continue
                owners, size = claim
                if len(owners) > 1:
                    report["shared"] += 1
                    if apply:
                        atomic_write(_sidecar(path), _ownership(path, owners - {owner}))
                        report["released"] += 1
                    continue
                if apply:
                    path.unlink()
                    _sidecar(path).unlink()
                report["files"].append(path.name)
                _stat(report, count=1, bytes=size)
    except OSError:
        raise Issue(3, "Could not clean the wheel cache") from None
    return report


def info(verify: bool = False) -> dict:
    """Read the inventory and optionally rehash every cached wheel."""
    root = _data() / "artifacts/sha256"
    report = {"count": 0, "bytes": 0, "issues": []}
    if not _directory(root, create=False):
        return report
    try:
        for directory in sorted(root.iterdir()):
            digest = directory.name
            if not _SHA256.fullmatch(digest):
                continue
            try:
                _trusted(directory, stat.S_ISDIR, "artifact directory")
                paths = sorted(directory.glob("*.whl"))
            except (OSError, Issue):
                report["issues"].append(
                    {"sha256": digest, "filename": "", "message": "Untrusted artifact directory"}
                )
                continue
            for path in paths:
                try:
                    _filename(path.name)
                    size = _check_file(path, digest, verify=verify)
                except (OSError, Issue) as error:
                    message = (
                        error.message if isinstance(error, Issue) else "Could not read cached wheel"
                    )
                    report["issues"].append(
                        {"sha256": digest, "filename": path.name, "message": message}
                    )
                else:
                    report["count"] += 1
                    report["bytes"] += size
    except OSError:
        raise Issue(3, "Could not read the artifact inventory") from None
    return report


def export_wheels(wheels: list[dict], dest: Path, lock_digest: str) -> dict:
    """Build a complete portable wheelhouse and publish it at a fresh path."""
    lock_digest = _digest(lock_digest)
    entries = {}
    filenames = {}
    for wheel in wheels:
        filename = _filename(wheel.get("filename"))
        digest = _digest(wheel.get("sha256"))
        if filenames.setdefault(filename, digest) != digest:
            raise Issue(3, f"Wheel export filename conflict for {filename}")
        entry = {key: wheel[key] for key in ("filename", "sha256", "version", "source")}
        entries[(filename, digest, entry["source"])] = entry
    report = {
        "schema": 1,
        "lock_digest": lock_digest,
        "wheels": [entries[key] for key in sorted(entries)],
    }
    files = [
        (path_for({"filename": filename, "sha256": digest}), digest)
        for filename, digest in filenames.items()
    ]
    staging = None
    try:
        if os.path.lexists(dest):
            raise Issue(3, "Wheel export destination already exists")
        staging = Path(tempfile.mkdtemp(dir=dest.parent, prefix="." + dest.name + "."))
        for source, digest in files:
            _verified_copy(source, staging / source.name, digest)
        (staging / "manifest.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if os.path.lexists(dest):
            raise Issue(3, "Wheel export destination already exists")
        staging.rename(dest)
        staging = None
    except OSError:
        raise Issue(3, "Could not export wheels to the requested directory") from None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
    return report


def project_usage(wheels):
    """Count unique cached bytes for the current selection without rereading payloads."""
    seen = set()
    report = {"count": 0, "bytes": 0, "missing": []}
    for wheel in wheels:
        digest, name = _digest(wheel["sha256"]), _filename(wheel["filename"])
        if digest in seen:
            continue
        seen.add(digest)
        path = _path(digest, name)
        try:
            if not _directory(path.parent, create=False):
                raise FileNotFoundError
            report["bytes"] += _check_file(path, digest, verify=False)
        except (FileNotFoundError, Issue):
            report["missing"].append(name)
        else:
            report["count"] += 1
    return report
