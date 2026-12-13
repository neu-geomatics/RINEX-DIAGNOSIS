"""Temporary RINEX views of Hatanaka/gzip observations, with immutable source files.

Each importing module owns a reference to the converted file. Releasing the last
reference removes only the file created here; its source mapping remains available
so that another processing run can recreate the same path.
"""

from __future__ import annotations

import atexit
import gzip
import hashlib
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Hashable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path


class ObservationImportError(RuntimeError):
    """A compressed observation could not safely be prepared for processing."""


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(path))


def is_compressed_observation(path: str | os.PathLike[str]) -> bool:
    return os.fspath(path).lower().endswith((".crx", ".crx.gz", ".rnx.gz"))


def _converter_path() -> Path:
    system = platform.system()
    relative = {
        "Windows": "windows/CRX2RNX.exe",
        "Linux": "linux/CRX2RNX",
        "Darwin": "mac/CRX2RNX",
    }.get(system)
    if relative is None:
        raise ObservationImportError(f"CRX2RNX is not supplied for {system}.")
    path = Path(__file__).parent / "tools" / "hatanaka" / relative
    if not path.is_file():
        raise ObservationImportError(f"The bundled CRX2RNX executable is missing: {path}")
    if system != "Windows" and not os.access(path, os.X_OK):
        try:
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        except OSError as exc:
            raise ObservationImportError(
                f"CRX2RNX needs executable permission: {path} ({exc})"
            ) from exc
    return path


def crx2rnx_executable() -> Path:
    """Return the bundled converter for this operating system."""
    return _converter_path()


def _signature(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _convert(source: Path, output) -> None:
    if source.name.lower().endswith(".rnx.gz"):
        with gzip.open(source, "rb") as compressed:
            shutil.copyfileobj(compressed, output, length=1024 * 1024)
        output.flush()
        output.seek(0)
        if b"RINEX VERSION / TYPE" not in output.readline():
            raise ObservationImportError(
                f"Decompression produced no RINEX header for {source.name}."
            )
        return

    converter = _converter_path()
    with ExitStack() as stack:
        if source.name.lower().endswith(".gz"):
            compressed = stack.enter_context(gzip.open(source, "rb"))
            # A gzip reader's fileno refers to the compressed bytes. Spool its
            # decoded content to disk before passing a native stdin handle.
            input_stream = stack.enter_context(tempfile.TemporaryFile("w+b"))
            shutil.copyfileobj(compressed, input_stream, length=1024 * 1024)
            input_stream.seek(0)
        else:
            input_stream = stack.enter_context(source.open("rb"))
        errors = stack.enter_context(tempfile.TemporaryFile("w+b"))
        options = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            # No input filename and no -d/-f: the converter only reads stdin and
            # writes stdout, and cannot delete or overwrite an imported source.
            result = subprocess.run(
                [str(converter), "-"], stdin=input_stream, stdout=output,
                stderr=errors, check=False, **options,
            )
        except OSError as exc:
            raise ObservationImportError(
                f"Cannot run CRX2RNX on {platform.system()} ({platform.machine()}): {exc}"
            ) from exc
        if result.returncode != 0:
            errors.seek(0)
            detail = errors.read(8192).decode("utf-8", errors="replace").strip()
            raise ObservationImportError(
                f"CRX2RNX could not convert {source.name} "
                f"(exit code {result.returncode}). {detail}"
            )
        output.flush()
        output.seek(0)
        if b"RINEX VERSION / TYPE" not in output.readline():
            raise ObservationImportError(f"CRX2RNX produced no RINEX header for {source.name}.")


@dataclass
class _Observation:
    source: Path
    output: Path
    owners: set[Hashable] = field(default_factory=set)
    signature: tuple[int, int, int, int, int] | None = None


class ObservationImportManager:
    """Track converted paths and their importing/processing owners."""

    def __init__(self):
        self._sources: dict[str, _Observation] = {}
        self._outputs: dict[str, _Observation] = {}
        self._lock = threading.RLock()

    def _entry(self, path: str | os.PathLike[str]) -> _Observation | None:
        key = _key(path)
        if key in self._outputs:
            return self._outputs[key]
        if not is_compressed_observation(path):
            return None
        if key not in self._sources:
            source = Path(os.path.abspath(path))
            basename = source.name[:-7] if source.name.lower().endswith(".gz") else (
                source.name[:-4]
            )
            output = source.with_name(basename + ".rnx")
            if os.path.lexists(output) or _key(output) in self._outputs:
                # Stable after restart too: plots/reports use the effective name.
                digest = hashlib.sha256(os.fsencode(key)).hexdigest()[:10]
                output = source.with_name(f"{basename}.import-{digest}.rnx")
            while os.path.lexists(output) or _key(output) in self._outputs:
                output = source.with_name(f"{basename}.import-{uuid.uuid4().hex[:10]}.rnx")
            entry = _Observation(source, output)
            self._sources[key] = entry
            self._outputs[_key(output)] = entry
        return self._sources[key]

    def _materialize(self, entry: _Observation) -> None:
        existing = _signature(entry.output)
        if existing is not None:
            if entry.signature == existing:
                return
            raise ObservationImportError(
                f"The temporary observation path now contains a different file: {entry.output}. "
                "It has been preserved; import the compressed source again after moving that file."
            )
        entry.signature = None
        created = False
        created_identity = None
        try:
            with entry.output.open("x+b") as output:
                created = True
                info = os.fstat(output.fileno())
                created_identity = (info.st_dev, info.st_ino)
                _convert(entry.source, output)
            completed = _signature(entry.output)
            if completed is None or completed[:2] != created_identity:
                raise ObservationImportError(
                    f"The temporary observation was replaced during conversion: {entry.output}."
                )
            entry.signature = completed
        except Exception as exc:
            if created:
                current = _signature(entry.output)
                if current is not None and current[:2] == created_identity:
                    entry.output.unlink(missing_ok=True)
            if isinstance(exc, ObservationImportError):
                raise
            raise ObservationImportError(f"Cannot import {entry.source.name}: {exc}") from exc

    def prepare_path(self, path: str | os.PathLike[str], owner: Hashable) -> str:
        with self._lock:
            entry = self._entry(path)
            if entry is None:
                return os.fspath(path)
            self._materialize(entry)
            entry.owners.add(owner)
            return str(entry.output)

    def prepare(self, paths: Iterable[str | os.PathLike[str]], owner: Hashable) -> list[str]:
        with self._lock:
            acquired = []
            result = []
            try:
                for path in paths:
                    entry = self._entry(path)
                    new_owner = entry is not None and owner not in entry.owners
                    result.append(self.prepare_path(path, owner))
                    if new_owner:
                        acquired.append(entry)
            except Exception:
                for entry in acquired:
                    try:
                        self._release_entry(entry, owner)
                    except OSError:
                        pass  # Retain its identity for another cleanup attempt.
                raise
            return result

    def ensure(self, paths: Iterable[str | os.PathLike[str]], owner: Hashable) -> None:
        self.prepare(paths, owner)

    @staticmethod
    def _release_entry(entry: _Observation, owner: Hashable) -> None:
        entry.owners.discard(owner)
        if entry.owners or entry.signature is None:
            return
        if _signature(entry.output) == entry.signature:
            # On failure retain its identity, report the error, and allow a later
            # release/exit to retry once an open reader has closed the file.
            entry.output.unlink(missing_ok=True)
        entry.signature = None

    def release(self, owner: Hashable) -> None:
        with self._lock:
            errors = []
            for entry in self._sources.values():
                try:
                    self._release_entry(entry, owner)
                except OSError as exc:
                    errors.append(f"{entry.output}: {exc}")
            if errors:
                raise OSError("Could not remove temporary RINEX files: " + "; ".join(errors))

    def source_path(self, path: str | os.PathLike[str]) -> str:
        with self._lock:
            entry = self._outputs.get(_key(path))
            return str(entry.source) if entry else os.fspath(path)

    def close(self) -> None:
        with self._lock:
            for entry in self._sources.values():
                entry.owners.clear()
                try:
                    self._release_entry(entry, None)
                except OSError:
                    pass  # Process exit must not raise from an atexit handler.


_manager = ObservationImportManager()
atexit.register(_manager.close)


def prepare_observation_path(path: str | os.PathLike[str], owner: Hashable) -> str:
    return _manager.prepare_path(path, owner)


def ensure_observation_paths(paths: Iterable[str | os.PathLike[str]], owner: Hashable) -> None:
    _manager.ensure(paths, owner)


def release_observation_paths(owner: Hashable) -> None:
    _manager.release(owner)


def observation_source_path(path: str | os.PathLike[str]) -> str:
    return _manager.source_path(path)
