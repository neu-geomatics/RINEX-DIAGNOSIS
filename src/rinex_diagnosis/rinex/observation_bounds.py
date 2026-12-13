"""Inclusive pseudorange (metres), carrier-phase (cycles) and Doppler (Hz) bounds."""

OBSERVATION_RANGES = {
    b"G": ((9_500_000, 40_500_000), (3.5e7, 2.25e8)),
    b"R": ((9_000_000, 40_500_000), (3.5e7, 2.25e8)),
    b"E": ((8_000_000, 49_500_000), (3.0e7, 2.55e8)),
    b"C": ((10_500_000, 60_000_000), (4.0e7, 2.8e8)),
}
# Same limits for every frequency band. RINEX Repair applies them to the systems
# that have OBSERVATION_RANGES (GPS, GLONASS, Galileo, BeiDou-3 MEO); the Doppler
# ROTI (DI) excludes out-of-range Doppler pairs for every GNSS.
DOPPLER_RANGE = (-7500.0, 7500.0)
EXEMPT_SATELLITES = frozenset({b"C57", b"C58"})


def observation_bounds(
    satellite: bytes, block: str | None = None,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    if satellite[:1] == b"C":
        if satellite in EXEMPT_SATELLITES or not block:
            return None
        if not block.upper().removeprefix("C-").startswith(("BEIDOU-3M-", "BEIDOU-3SM-")):
            return None
    return OBSERVATION_RANGES.get(satellite[:1])


def phase_within_bounds(value: float, limits: tuple[float, float]) -> bool:
    return value < 0 or limits[0] <= value <= limits[1]
