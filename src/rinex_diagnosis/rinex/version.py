from dataclasses import dataclass


class RinexVersionError(ValueError):
    """Base exception for RINEX version problems."""


class InvalidRinexHeaderError(RinexVersionError):
    """Raised when the first line is not a valid RINEX version record."""


class UnsupportedRinexVersionError(RinexVersionError):
    """Raised when the RINEX major version is not supported."""


@dataclass(frozen=True)
class RinexVersion:
    text: str
    major: int
    minor: int

    @property
    def is_supported(self) -> bool:
        return self.major in (3, 4)


def parse_rinex_version_line(line: str) -> RinexVersion:
    if len(line) < 60:
        raise InvalidRinexHeaderError(
            "The first line is too short to be a valid RINEX header."
        )

    label = line[60:].strip()

    if label != "RINEX VERSION / TYPE":
        raise InvalidRinexHeaderError(
            "The first record is not 'RINEX VERSION / TYPE'."
        )

    version_text = line[0:9].strip()

    if not version_text:
        raise InvalidRinexHeaderError(
            "RINEX version field is empty."
        )

    parts = version_text.split(".")

    if len(parts) != 2:
        raise InvalidRinexHeaderError(
            f"Invalid RINEX version: {version_text}"
        )

    try:
        major = int(parts[0])
        minor = int(parts[1])
    except ValueError as exc:
        raise InvalidRinexHeaderError(
            f"Invalid RINEX version: {version_text}"
        ) from exc

    version = RinexVersion(
        text=version_text,
        major=major,
        minor=minor,
    )

    if not version.is_supported:
        raise UnsupportedRinexVersionError(
            f"RINEX {version_text} is not supported. "
            "RINEX Diagnosis supports RINEX 3.x and 4.x."
        )

    return version
