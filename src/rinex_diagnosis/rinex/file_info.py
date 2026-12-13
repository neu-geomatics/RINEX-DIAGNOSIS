from dataclasses import dataclass
from pathlib import Path

from rinex_diagnosis.rinex.version import (
    RinexVersion,
    parse_rinex_version_line,
)


class RinexFileError(ValueError):
    """Base exception for invalid RINEX files."""


class UnsupportedRinexFileTypeError(RinexFileError):
    """Raised when the selected RINEX file is not an observation file."""


@dataclass(frozen=True)
class RinexFileInfo:
    path: Path
    version: RinexVersion
    file_type: str
    satellite_system: str


def inspect_observation_file(
    file_path: str | Path,
) -> RinexFileInfo:
    path = Path(file_path)

    try:
        with path.open(
            "r",
            encoding="ascii",
            errors="replace",
        ) as file:
            first_line = file.readline()
    except OSError as exc:
        raise RinexFileError(
            f"Could not open file: {path}"
        ) from exc

    if not first_line:
        raise RinexFileError(
            f"File is empty: {path}"
        )

    first_line = first_line.rstrip("\r\n")

    version = parse_rinex_version_line(first_line)

    if len(first_line) < 41:
        raise RinexFileError(
            "Incomplete RINEX VERSION / TYPE record."
        )

    file_type = first_line[20].strip().upper()
    satellite_system = first_line[40].strip().upper()

    if file_type != "O":
        raise UnsupportedRinexFileTypeError(
            f"{path.name} is not a RINEX observation file."
        )

    return RinexFileInfo(
        path=path,
        version=version,
        file_type=file_type,
        satellite_system=satellite_system,
    )
