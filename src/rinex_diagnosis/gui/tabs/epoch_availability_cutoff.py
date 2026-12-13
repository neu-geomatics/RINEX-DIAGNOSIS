from __future__ import annotations

import asyncio
import gzip
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.calculateCutOff import calculateCutOff
from rinex_diagnosis.curlDownloader import CurlDownloader, CurlDownloadResult
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.zUtil import zUtil


class EpochAvailabilityCutoffError(Exception):
    pass


@dataclass
class EpochAvailabilityNavigationResult:
    FailedDownloads: list[CurlDownloadResult]


def _throw_if_canceled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessingCanceled()


def _first_epoch_for_navigation(
    file_path: str,
    cancel_event=None,
) -> datetime | None:
    _throw_if_canceled(cancel_event)

    path = Path(file_path)
    suffix = path.suffix.upper()

    if suffix == ".CRX" or re.fullmatch(r"\.\d{2}D", suffix):
        converted = path.with_suffix(".rnx")
        converted_existed = converted.exists()

        completed = subprocess.run(
            [gVar.Crx2RnxPath, "-f", file_path],
            check=False,
        )

        if completed.returncode not in (0, 2):
            return None

        try:
            return zUtil.GetFirstEpochFromFile(str(converted))
        finally:
            if not converted_existed and converted.exists():
                try:
                    converted.unlink()
                except OSError:
                    pass

    return zUtil.GetFirstEpochFromFile(file_path)


def _broadcast_navigation_file_name(date: datetime) -> str:
    day_of_year = date.timetuple().tm_yday
    return (
        "BRDC00IGS_R_"
        + str(date.year)
        + f"{day_of_year:03d}"
        + "0000_01D_MN.rnx.gz"
    )


def _broadcast_navigation_url(date: datetime) -> str:
    return (
        "https://cddis.nasa.gov/archive/gnss/data/daily/"
        + str(date.year)
        + "/brdc/"
        + _broadcast_navigation_file_name(date)
    )


def _try_get_navigation_date_from_file_name(
    file_name: str,
) -> datetime | None:
    match = re.search(
        r"(?:^|_)(\d{4})(\d{3})\d{4}(?:_|\.|$)",
        file_name,
    )

    if match is None:
        return None

    try:
        year = int(match.group(1))
        doy = int(match.group(2))
        return datetime(year, 1, 1) + timedelta(days=doy - 1)
    except Exception:
        return None


def _remove_available_navigation_epochs(
    epochs: list[datetime],
    nav_folder: Path,
) -> None:
    if not nav_folder.is_dir():
        return

    covered_dates: set[datetime] = set()

    for nav_file in nav_folder.iterdir():
        if (
            not nav_file.is_file()
            or nav_file.suffix.casefold() != ".rnx"
            or nav_file.stat().st_size <= 0
        ):
            continue

        date = _try_get_navigation_date_from_file_name(nav_file.name)
        if date is not None:
            covered_dates.add(date)

    epochs[:] = [
        epoch
        for epoch in epochs
        if datetime(epoch.year, epoch.month, epoch.day)
        not in covered_dates
    ]


async def ensure_epoch_availability_navigation_files(
    rinex_file_paths: list[str],
    cancel_event=None,
) -> EpochAvailabilityNavigationResult:
    dates_by_folder: dict[str, tuple[str, list[datetime]]] = {}

    for file_path in rinex_file_paths or []:
        _throw_if_canceled(cancel_event)

        if not file_path.strip() or not Path(file_path).is_file():
            continue

        first_epoch = _first_epoch_for_navigation(
            file_path,
            cancel_event,
        )
        if first_epoch is None:
            continue

        folder = str(Path(file_path).parent)
        key = folder.casefold()

        if key not in dates_by_folder:
            dates_by_folder[key] = (folder, [])

        date = datetime(
            first_epoch.year,
            first_epoch.month,
            first_epoch.day,
        )

        dates = dates_by_folder[key][1]
        if date not in dates:
            dates.append(date)

    failed_downloads: list[CurlDownloadResult] = []

    for _, (folder, dates) in dates_by_folder.items():
        _throw_if_canceled(cancel_event)

        nav_folder = Path(folder) / "navdata"
        nav_folder.mkdir(parents=True, exist_ok=True)

        missing_dates = sorted(set(dates))
        _remove_available_navigation_epochs(
            missing_dates,
            nav_folder,
        )

        if not missing_dates:
            continue

        semaphore = asyncio.Semaphore(5)
        tasks = []

        for date in missing_dates:
            _throw_if_canceled(cancel_event)

            file_name = _broadcast_navigation_file_name(date)
            output_gz = nav_folder / file_name
            output_rnx = Path(str(output_gz)[:-3])

            if (
                output_rnx.is_file()
                and output_rnx.stat().st_size > 0
            ):
                continue

            if output_gz.is_file() and output_gz.stat().st_size > 0:
                continue

            tasks.append(
                CurlDownloader.DownloadFileWithCurlAsync(
                    _broadcast_navigation_url(date),
                    str(nav_folder),
                    file_name,
                    semaphore,
                    None,
                    cancel_event,
                )
            )

        if tasks:
            results = await asyncio.gather(*tasks)
            failed_downloads.extend(
                result for result in results if not result.Succeeded
            )

        _throw_if_canceled(cancel_event)

        for gz_file in list(nav_folder.glob("*.gz")):
            _throw_if_canceled(cancel_event)

            extracted_file = nav_folder / gz_file.stem

            try:
                with gzip.open(gz_file, "rb") as original:
                    with open(extracted_file, "wb") as decompressed:
                        while True:
                            _throw_if_canceled(cancel_event)
                            block = original.read(1024 * 1024)
                            if not block:
                                break
                            decompressed.write(block)

                gz_file.unlink()

            except ProcessingCanceled:
                raise

            except Exception as ex:
                failed_downloads.append(
                    CurlDownloadResult(
                        Succeeded=False,
                        FileName=gz_file.name,
                        OutputFilePath=str(extracted_file),
                        ErrorMessage=str(ex),
                    )
                )

    return EpochAvailabilityNavigationResult(
        FailedDownloads=failed_downloads
    )


class EpochAvailabilityCutoffEvaluator:
    def __init__(
        self,
        file_path: str,
        first_epoch: datetime,
        cutoff_input: int,
        receiver_x: float,
        receiver_y: float,
        receiver_z: float,
    ) -> None:
        self.cutoff_input = cutoff_input
        self.receiver_x = receiver_x
        self.receiver_y = receiver_y
        self.receiver_z = receiver_z

        orbit_folder = Path(file_path).parent / "navdata"
        mapper = OrbFileMapper(str(orbit_folder))
        nav_file = mapper.GetFileForDate(first_epoch)

        if not nav_file or not Path(nav_file).is_file():
            raise EpochAvailabilityCutoffError(
                "Navigation data file not found for "
                + first_epoch.strftime("%Y-%m-%d")
                + "."
            )

        ephemerides = RinexNavParser.LoadEphemerides(nav_file)
        glonass_ephemerides = (
            RinexNavParser.LoadGlonassEphemerides(nav_file)
        )

        self.ephemerides_by_prn: dict[str, list] = {}
        for eph in ephemerides:
            self.ephemerides_by_prn.setdefault(eph.PRN, []).append(eph)

        self.glonass_ephemerides_by_prn: dict[str, list] = {}
        for eph in glonass_ephemerides:
            self.glonass_ephemerides_by_prn.setdefault(
                eph.PRN,
                [],
            ).append(eph)

    @staticmethod
    def _find_closest_ephemeris(
        candidates,
        target_epoch: datetime,
    ):
        closest = None
        closest_seconds = None

        for candidate in candidates:
            difference_seconds = abs(
                (candidate.Epoch - target_epoch).total_seconds()
            )

            if (
                closest_seconds is None
                or difference_seconds < closest_seconds
            ):
                closest = candidate
                closest_seconds = difference_seconds

        return closest

    @staticmethod
    def _normalize_prn(satellite_line: str) -> str:
        raw_prn = satellite_line[0:3]
        system = raw_prn[0]
        number_part = raw_prn[1:].strip()
        return f"{system}{int(number_part):02d}"

    def is_above_cutoff(
        self,
        satellite_line: str,
        epoch_date: datetime,
    ) -> bool:
        prn = self._normalize_prn(satellite_line)

        if prn.startswith("S"):
            return False

        sat_x = 0.0
        sat_y = 0.0
        sat_z = 0.0

        if prn.startswith("R"):
            candidates = self.glonass_ephemerides_by_prn.get(
                prn,
                (),
            )
            eph = self._find_closest_ephemeris(
                candidates,
                epoch_date,
            )

            if eph is not None:
                sat_x, sat_y, sat_z = RinexNavParser.ComputeRECEF(
                    eph,
                    epoch_date,
                )

        else:
            candidates = self.ephemerides_by_prn.get(prn, ())
            eph = self._find_closest_ephemeris(
                candidates,
                epoch_date,
            )

            if eph is not None:
                if prn.startswith("C"):
                    beidou_block = (
                        atxProcessor
                        .GetCorrespondingBlock(
                            gVar.dateRanges,
                            epoch_date,
                            prn,
                        )
                    )

                    if (
                        RinexNavParser
                        .GetBeiDouOrbitTypeFromBlock(
                            beidou_block
                        )
                        is None
                    ):
                        return False

                    sat_x, sat_y, sat_z = (
                        RinexNavParser.ComputeECEF(
                            eph,
                            epoch_date,
                            beidou_block,
                        )
                    )
                else:
                    sat_x, sat_y, sat_z = (
                        RinexNavParser.ComputeECEF(
                            eph,
                            epoch_date,
                        )
                    )

        elevation = calculateCutOff.calculate(
            sat_x * 1000,
            sat_y * 1000,
            sat_z * 1000,
            self.receiver_x,
            self.receiver_y,
            self.receiver_z,
            epoch_date,
            prn,
        )

        return elevation >= self.cutoff_input
