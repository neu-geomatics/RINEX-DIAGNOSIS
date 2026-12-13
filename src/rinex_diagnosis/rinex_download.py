"""Daily RINEX archive search and cancellable native-curl downloads.

This module is independent of Qt so spawned download workers stay lightweight.
"""

from __future__ import annotations

import csv
import gzip
import multiprocessing
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zlib
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class Archive:
    name: str
    template: str
    tls: bool = False

    def url(self, day: date) -> str:
        return self.template.format(year=day.year, doy=day.timetuple().tm_yday, yy=day.year % 100)


ARCHIVES = (
    Archive(
        "CDDIS", "ftp://gdc.cddis.eosdis.nasa.gov/gps/data/daily/{year}/{doy:03d}/{yy:02d}d/", True
    ),
    Archive("Garner", "https://garner.ucsd.edu/pub/rinex/{year}/{doy:03d}/"),
    Archive("EPN", "https://epncb.oma.be/pub/RINEX/{year}/{doy:03d}/"),
    Archive("IGN", "ftp://igs.ign.fr/pub/igs/data/{year}/{doy:03d}/"),
)
CDDIS_HTTPS = Archive(
    "CDDIS", "https://cddis.nasa.gov/archive/gnss/data/daily/{year}/{doy:03d}/{yy:02d}d/"
)


@dataclass(frozen=True)
class DownloadSettings:
    output: str
    parallel: bool = False
    netrc: str = ""
    curl: str = "curl"
    archives: tuple[Archive, ...] = ARCHIVES


@dataclass(frozen=True)
class DownloadResult:
    station: str
    day: date
    status: str
    archive: str = ""
    filename: str = ""
    detail: str = ""


class DownloadCanceled(Exception):
    pass


def parse_stations(text: str) -> list[str]:
    stations = list(dict.fromkeys(s for s in re.split(r"[\s,;]+", text.strip().upper()) if s))
    if not text.strip():
        raise ValueError("Enter at least one station ID.")
    invalid = [s for s in stations if not re.fullmatch(r"[A-Z0-9]{4}(?:[A-Z0-9]{5})?", s)]
    if invalid:
        raise ValueError("Station IDs must contain 4 or 9 letters/digits: " + ", ".join(invalid))
    return stations


def station_file_text(path: str) -> str:
    """Match the MATLAB loader: text tokens or the first Excel column."""
    if Path(path).suffix.lower() == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            return "\n".join(
                str(row[0])
                for row in book.active.iter_rows(min_col=1, max_col=1, values_only=True)
                if row[0] is not None
            )
        finally:
            book.close()
    return Path(path).read_text(encoding="utf-8-sig")


def requested_days(start: date, end: date):
    if start > end:
        raise ValueError("Start date must not be after end date.")
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.names = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            for key, value in attrs:
                if key.lower() == "href" and value:
                    path = unquote(urlsplit(value).path)
                    if not path.endswith("/"):
                        self.names.append(path.rsplit("/", 1)[-1])


def listing_names(content: str, ftp: bool) -> list[str]:
    if ftp:
        names = [line.strip().rsplit("/", 1)[-1] for line in content.splitlines()]
    else:
        parser = _Links()
        parser.feed(content)
        names = parser.names
    return sorted({name for name in names if re.fullmatch(r"[A-Za-z0-9_.-]+", name)})


def _cddis_listing_names(content: str) -> list[str]:
    """Parse CDDIS *?list records (filename and byte size), not its web UI."""
    names = []
    has_summary = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            has_summary = True
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)\s+\d+", line)
        if match is None:
            raise ValueError(
                "CDDIS returned an unexpected directory listing; check Earthdata access."
            )
        names.append(match[1])
    if not names and not has_summary:
        raise ValueError("CDDIS returned an empty directory response.")
    return sorted(set(names))


def matching_files(names: list[str], station: str, day: date) -> list[str]:
    marker = re.escape(station.upper()) + (r"[A-Z0-9]{5}" if len(station) == 4 else "")
    pattern = re.compile(
        rf"^{marker}_[RSU]_{day.year}{day.timetuple().tm_yday:03d}0000"
        r"_01D_[0-9]{2}[A-Z]_[MGREJCIS]O\.(?:crx|rnx)(?:\.gz)?$",
        re.I,
    )
    return sorted(
        (name for name in names if pattern.fullmatch(name)),
        key=lambda name: (
            "_30S_" not in name.upper(),
            "_MO." not in name.upper(),
            not name.lower().endswith(".crx.gz"),
            name.upper(),
        ),
    )


def valid_observation(path: Path, name: str, cancel=None) -> bool:
    """Reject HTML/login pages, empty files and truncated gzip downloads."""
    try:
        opener = gzip.open if name.lower().endswith(".gz") else open
        with opener(path, "rb") as stream:
            header = stream.read(16384)
            found = False
            for line in header.splitlines():
                if b"RINEX VERSION / TYPE" in line:
                    found = 3 <= float(line[:9]) < 5
                    break
            if not found:
                return False
            # Complete gzip validation catches truncation and verifies its CRC.
            if name.lower().endswith(".gz"):
                while stream.read(1024 * 1024):
                    if cancel is not None:
                        _check_cancel(cancel)
        return True
    except (OSError, EOFError, ValueError, zlib.error):
        return False


def _check_cancel(cancel):
    if cancel.is_set():
        raise DownloadCanceled()


def _curl_transfer(url, target, settings, cancel, report, *, listing=False, tls=False):
    """Stream with curl; terminate promptly without a shell or visible console."""
    args = [
        settings.curl,
        "--fail",
        "--location",
        "--silent",
        "--show-error",
        "--connect-timeout",
        "8",
        "--max-time",
        "25" if listing else "300",
        "--speed-limit",
        "1024",
        "--speed-time",
        "20",
        "--retry",
        "1",
        "--retry-delay",
        "1",
        "--retry-max-time",
        "30",
        "--proto",
        "=http,https,ftp,ftps",
        "--proto-redir",
        "=http,https,ftp,ftps",
        "--user-agent",
        "RINEX-Diagnosis/0.2",
        "--output",
        str(target),
    ]
    if tls:
        args += ["--ssl-reqd", "--user", "anonymous:oztangurkan@gmail.com"]
    elif urlsplit(url).hostname == "igs.ign.fr" and urlsplit(url).scheme in ("ftp", "ftps"):
        # IGN rejects curl's default anonymous password (ftp@example.com).
        args += ["--user", "anonymous:anonymous"]
    if listing and url.startswith("ftp"):
        args += ["--list-only"]
    # Earthdata credentials are used only for CDDIS HTTPS, never other archives.
    if settings.netrc and urlsplit(url).hostname == "cddis.nasa.gov":
        args += ["--netrc-file", settings.netrc, "--cookie", ""]
    with tempfile.TemporaryFile("w+b") as errors:
        _check_cancel(cancel)
        process = subprocess.Popen(
            args + [url],
            stdout=subprocess.DEVNULL,
            stderr=errors,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            while process.poll() is None:
                if cancel.wait(0.15):
                    raise DownloadCanceled()
                if not listing:
                    try:
                        report(target.stat().st_size)
                    except FileNotFoundError:
                        pass
            _check_cancel(cancel)
            if process.returncode:
                errors.seek(0)
                detail = errors.read(2048).decode("utf-8", errors="replace").strip()
                raise OSError(detail or f"curl exited with code {process.returncode}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _listing(archive, day, settings, cancel, cache, lock):
    url = archive.url(day)
    while True:
        _check_cancel(cancel)
        with lock:
            cached = cache.get(url)
            if cached is None:
                cache[url] = ("pending", time.monotonic())
                break
        if cached[0] == "ok":
            return cached[1]
        if cached[0] == "error":
            raise OSError(cached[1])
        if time.monotonic() - cached[1] > 65:
            raise OSError("Archive listing timed out in another worker.")
        cancel.wait(0.1)
    try:
        with tempfile.TemporaryDirectory(prefix="rinex-list-") as folder:
            path = Path(folder) / "listing.txt"
            cddis_https = urlsplit(url).hostname == "cddis.nasa.gov" and url.startswith("https:")
            listing_url = url + "*?list" if cddis_https else url
            _curl_transfer(
                listing_url, path, settings, cancel, lambda size: None,
                listing=True, tls=archive.tls,
            )
            content = path.read_text(encoding="utf-8", errors="replace")
            if "earthdata login" in content.lower() or "urs.earthdata.nasa.gov/login" in content:
                raise OSError("CDDIS HTTPS requires valid Earthdata credentials.")
            names = (
                _cddis_listing_names(content) if cddis_https
                else listing_names(content, url.startswith("ftp"))
            )
            cache[url] = ("ok", names)
            return names
    except Exception as error:
        cache[url] = ("error", str(error))
        raise


def download_one(station, day, settings, cancel, cache, lock, emit):
    details = []
    errors = False
    try:
        # A validated local daily observation avoids all archive requests on reruns.
        local = matching_files([p.name for p in Path(settings.output).iterdir()], station, day)
        for name in local:
            _check_cancel(cancel)
            if valid_observation(Path(settings.output) / name, name, cancel):
                return DownloadResult(station, day, "Existing", "Local", name)
        for archive in settings.archives:
            _check_cancel(cancel)
            emit((station, day, "Searching", archive.name, 0))
            locations = [archive]
            if archive.name == "CDDIS" and archive.tls and settings.netrc:
                locations.insert(0, CDDIS_HTTPS)
            for location in locations:
                try:
                    names = _listing(location, day, settings, cancel, cache, lock)
                except DownloadCanceled:
                    raise
                except Exception as error:
                    errors = True
                    details.append(f"{archive.name}: {error}")
                    continue
                matches = matching_files(names, station, day)
                if not matches:
                    details.append(f"{archive.name}: no daily observation")
                for name in matches:
                    _check_cancel(cancel)
                    destination = Path(settings.output) / name
                    # Keep native curl's output path short even for long RINEX basenames.
                    descriptor, part = tempfile.mkstemp(
                        prefix=".rinex-", suffix=".part", dir=settings.output
                    )
                    os.close(descriptor)
                    temporary = Path(part)
                    try:
                        emit((station, day, "Downloading", archive.name, 0))
                        _curl_transfer(
                            location.url(day) + name,
                            temporary,
                            settings,
                            cancel,
                            lambda size: emit((station, day, "Downloading", archive.name, size)),
                            tls=location.tls,
                        )
                        if not valid_observation(temporary, name, cancel):
                            raise OSError(
                                "Downloaded content is not a complete RINEX 3/4 observation."
                            )
                        _check_cancel(cancel)
                        # Keep pre-existing files intact, including an invalid local namesake.
                        if destination.exists():
                            if valid_observation(destination, name, cancel):
                                return DownloadResult(station, day, "Existing", "Local", name)
                            raise OSError(f"Existing invalid file was preserved: {name}")
                        # Windows rename and POSIX link fail rather than overwrite a namesake.
                        if os.name == "nt":
                            temporary.rename(destination)
                        else:
                            os.link(temporary, destination)
                        return DownloadResult(station, day, "Downloaded", archive.name, name)
                    except DownloadCanceled:
                        raise
                    except Exception as error:
                        errors = True
                        details.append(f"{archive.name}/{name}: {error}")
                    finally:
                        temporary.unlink(missing_ok=True)
        return DownloadResult(
            station, day, "Unavailable" if errors else "Missing", detail="; ".join(details)
        )
    except DownloadCanceled:
        return DownloadResult(station, day, "Canceled")


_worker_state = None


def _initialize_worker(settings, cancel, cache, lock, events):
    global _worker_state
    _worker_state = settings, cancel, cache, lock, events


def _download_worker(task):
    settings, cancel, cache, lock, events = _worker_state
    return download_one(*task, settings, cancel, cache, lock, events.put)


def run_downloads(settings, stations, start, end, cancel, emit):
    """Write one durable outcome per station/day; emit Qt-independent events."""
    stations = parse_stations(" ".join(stations))
    # A 9-character marker already covered by a four-character request is redundant.
    prefixes = {station for station in stations if len(station) == 4}
    stations = [s for s in stations if len(s) == 4 or s[:4] not in prefixes]
    tasks = [(station, day) for day in requested_days(start, end) for station in stations]
    output = Path(settings.output)
    output.mkdir(parents=True, exist_ok=True)
    if not shutil.which(settings.curl):
        raise ValueError("curl was not found. Install curl and make it available on PATH.")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    log = output / f"rinex_download_{stamp}.txt"
    missing = output / f"rinex_download_{stamp}_missing.txt"
    results = []
    with (
        log.open("w", newline="", encoding="utf-8-sig") as all_stream,
        missing.open("w", newline="", encoding="utf-8-sig") as missing_stream,
    ):
        writer, missing_writer = csv.writer(all_stream), csv.writer(missing_stream)
        header = ["Station", "Date", "Year", "DOY", "Status", "Archive", "File", "Details"]
        writer.writerow(header)
        missing_writer.writerow(header)

        def record(result):
            results.append(result)
            row = [
                result.station,
                result.day.isoformat(),
                result.day.year,
                f"{result.day.timetuple().tm_yday:03d}",
                result.status,
                result.archive,
                result.filename,
                result.detail,
            ]
            writer.writerow(row)
            all_stream.flush()
            if result.status in {"Missing", "Unavailable", "Failed"}:
                missing_writer.writerow(row)
                missing_stream.flush()
            emit(result)

        pending_tasks = tasks
        for attempt in range(2):
            retry_results = []

            def complete(result):
                if attempt == 0 and result.status in {"Missing", "Unavailable", "Failed"}:
                    retry_results.append(result)
                    emit((result.station, result.day, "Retry pending", "", 0))
                else:
                    record(result)

            # Each pass has a fresh listing cache, including in spawned workers.
            _run_download_pass(settings, pending_tasks, cancel, emit, complete)
            if not retry_results:
                break
            if cancel.wait(1.0):
                for result in retry_results:
                    record(DownloadResult(result.station, result.day, "Canceled"))
                break
            pending_tasks = [(result.station, result.day) for result in retry_results]
            for station, day in pending_tasks:
                emit((station, day, "Retrying (2/2)", "", 0))
    return results, str(log), str(missing)


def _run_download_pass(settings, tasks, cancel, emit, record):
    """Execute one pass with a new shared listing cache; report one result per task."""
    workers = min(len(tasks), 16, max(1, (os.cpu_count() or 1) - 1))
    if not settings.parallel or workers <= 1:
        cache, lock = {}, threading.Lock()
        for station, day in tasks:
            try:
                record(download_one(station, day, settings, cancel, cache, lock, emit))
            except Exception as error:
                record(DownloadResult(station, day, "Failed", detail=str(error)))
    else:
        context = multiprocessing.get_context("spawn")
        with context.Manager() as manager:
            process_cancel = manager.Event()
            events = manager.Queue()
            with ProcessPoolExecutor(
                max_workers=workers,
                mp_context=context,
                initializer=_initialize_worker,
                initargs=(settings, process_cancel, manager.dict(), manager.RLock(), events),
            ) as pool:
                todo = iter(tasks)
                pending = {}
                exhausted = False
                while pending or not exhausted:
                    if cancel.is_set():
                        process_cancel.set()
                    while not exhausted and len(pending) < workers * 2:
                        task = next(todo, None)
                        if task is None:
                            exhausted = True
                        elif cancel.is_set():
                            record(DownloadResult(*task, "Canceled"))
                        else:
                            try:
                                pending[pool.submit(_download_worker, task)] = task
                            except Exception as error:
                                record(DownloadResult(*task, "Failed", detail=str(error)))
                    while True:
                        try:
                            emit(events.get_nowait())
                        except queue.Empty:
                            break
                    done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        task = pending.pop(future)
                        try:
                            record(future.result())
                        except Exception as error:
                            record(DownloadResult(*task, "Failed", detail=str(error)))
