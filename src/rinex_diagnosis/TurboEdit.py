import math
from dataclasses import dataclass
from datetime import datetime

SPEED_OF_LIGHT = 299792458.0


@dataclass
class TurboEditPoint:
    Epoch: datetime
    Seconds: float
    GeometryFree: float
    MelbourneWubbena: float
    Elevation: float | None


@dataclass(frozen=True)
class TurboEditThresholds:
    """Threshold-only profile for the common TurboEdit algorithm."""

    MSTPIR_SIGMA_FACTOR: float = 4.0
    IONO_LIMIT: float = 1.0
    IONO_RMS_LIMIT: float = 0.3
    IONO_BIAS_LIMIT: float = 0.3
    IONO_SIGMA_LIMIT: float = 0.3
    LFBMWA_LIMIT: float = 1.0
    WIDELANE_LIMIT: float = 3.0
    MW_EPOCH_DIFF_LIMIT: float = 0.5
    LFBMWA_LINEAR_CHANGE_LIMIT: float = 0.5
    MIN_ISOLATED_MW_JUMP: float | None = None
    # Final GF stage after MSTPIR. "step" fits a local quadratic plus a step
    # at each epoch and flags a step that is both large enough and well above
    # its own noise-based uncertainty. "polynomial" is the original PRIDE
    # check_ionosphere port, which uses the fixed IONO_* limits above.
    IONO_CHECK: str = "step"
    IONO_STEP_MIN: float = 0.4
    IONO_STEP_Z: float = 5.0


class TurboEditDetector:
    """Dual-frequency MW/GF cycle-slip detector.

    The processing order mirrors the supplied TurboEdit routines. Missing
    four-observation sets are kept as unusable points so moving windows and
    polynomial differences can skip them without inventing measurements.
    """

    LFBMWA_WINDOW = 30
    LFBMWA_IGNORE_EDGE = 15
    COARSE_GF_RATE_LIMIT = 50.0
    COARSE_MW_JUMP_LIMIT = 50.0
    GAP_SECONDS = 600.0
    MSTPIR_WINDOW = 50
    MSTPIR_STEP = 20

    # Option 2 keeps the historical detector thresholds, except that the
    # final GF stage uses the step check (IONO_CHECK="step") instead of the
    # fixed-limit polynomial check, which flagged ionospheric variation.
    STRICT_THRESHOLDS = TurboEditThresholds()

    # The additional Cycle Slip GUI option uses the same processing chain,
    # outputs, and visualization, but with deliberately looser thresholds for
    # high-ionospheric-activity/scintillation periods.
    LOOSE_THRESHOLDS = TurboEditThresholds(
        # Each tested difference contributes to its own window sigma.
        # A 4.25-sigma threshold remains attainable in short MSTPIR windows.
        MSTPIR_SIGMA_FACTOR=4.25,
        IONO_LIMIT=4.0,
        IONO_RMS_LIMIT=1.2,
        IONO_BIAS_LIMIT=1.2,
        IONO_SIGMA_LIMIT=1.2,
        LFBMWA_LIMIT=4.0,
        WIDELANE_LIMIT=12.0,
        MW_EPOCH_DIFF_LIMIT=2.0,
        LFBMWA_LINEAR_CHANGE_LIMIT=2.0,
        MIN_ISOLATED_MW_JUMP=10.5,
        # The Loose option keeps the original polynomial ionosphere check.
        IONO_CHECK="polynomial",
    )

    # Compatibility aliases for callers/tests that reference the historical
    # strict constants directly.
    LFBMWA_LIMIT = STRICT_THRESHOLDS.LFBMWA_LIMIT
    WIDELANE_LIMIT = STRICT_THRESHOLDS.WIDELANE_LIMIT
    IONO_LIMIT = STRICT_THRESHOLDS.IONO_LIMIT
    IONO_RMS_LIMIT = STRICT_THRESHOLDS.IONO_RMS_LIMIT

    @staticmethod
    def _resolve_thresholds(
        threshold_profile: str | TurboEditThresholds | None,
    ) -> TurboEditThresholds:
        if isinstance(threshold_profile, TurboEditThresholds):
            return threshold_profile
        if threshold_profile in (None, "strict"):
            return TurboEditDetector.STRICT_THRESHOLDS
        if threshold_profile == "loose":
            return TurboEditDetector.LOOSE_THRESHOLDS
        raise ValueError(
            "Unknown TurboEdit threshold profile: "
            + str(threshold_profile)
        )

    @staticmethod
    def detect(
        points: list[TurboEditPoint | None],
        nominal_interval: float,
        threshold_profile: str | TurboEditThresholds | None = "strict",
    ) -> set[int]:
        if not points:
            return set()

        thresholds = TurboEditDetector._resolve_thresholds(
            threshold_profile
        )

        valid = [point is not None for point in points]
        gaps: set[int] = set()
        lw_jumps: set[int] = set()
        lg_jumps: set[int] = set()

        # The first usable point starts an ambiguity arc. A new arc is also
        # started when two usable observations are separated by >600 s.
        last_valid = None
        for index, point in enumerate(points):
            if point is None:
                continue
            if last_valid is None:
                gaps.add(index)
            else:
                previous = points[last_valid]
                assert previous is not None
                if (
                    point.Seconds - previous.Seconds
                    > TurboEditDetector.GAP_SECONDS
                ):
                    gaps.add(index)
            last_valid = index

        # Coarse geometry-free and MW jumps are formed before the refined
        # forward/backward and polynomial-difference stages.
        TurboEditDetector._coarse_screen(
            points,
            lw_jumps,
            lg_jumps,
        )
        TurboEditDetector._lfbmwa(
            points,
            valid,
            gaps,
            lw_jumps,
            thresholds,
            nominal_interval=nominal_interval,
        )
        TurboEditDetector._edit_widelane(
            points,
            valid,
            gaps,
            lw_jumps,
            thresholds,
        )
        TurboEditDetector._mstpir(
            points,
            valid,
            gaps,
            lw_jumps,
            lg_jumps,
            nominal_interval,
            thresholds,
        )
        TurboEditDetector._ionosphere_check(
            points,
            valid,
            lg_jumps,
            nominal_interval,
            thresholds,
        )

        # PRIDE carries arc boundaries through MSTPIR/check_ionosphere, but
        # the raPPPid preprocessor must not export the first/reacquisition
        # point as a cycle slip.  Match store_cycle_slips_data.m: a reported
        # event must have a valid observation at the immediately preceding
        # nominal epoch.
        continuity_tolerance = max(0.25, 0.25 * nominal_interval)
        previous_continuous = [False] * len(points)
        for index in range(1, len(points)):
            current = points[index]
            previous = points[index - 1]
            if current is None or previous is None:
                continue
            previous_continuous[index] = (
                abs(
                    (current.Seconds - previous.Seconds)
                    - nominal_interval
                )
                <= continuity_tolerance
            )

        reported = {
            index
            for index in (lw_jumps | lg_jumps)
            if valid[index] and previous_continuous[index]
        }

        # The Loose GUI option is intended for severe scintillation, where
        # rapid ionospheric GF excursions can otherwise create many false
        # flags.  For an isolated cycle slip on only one of the two carriers,
        # the Melbourne-Wubbena discontinuity is approximately the slip size
        # itself in cycles (|dMW| ~= |dN1| or |dN2|), independent of the GNSS
        # carrier frequencies.  Therefore require a genuinely large direct
        # MW step before exporting a Loose-profile event.  Strict processing
        # has MIN_ISOLATED_MW_JUMP=None and is completely unchanged.
        if thresholds.MIN_ISOLATED_MW_JUMP is not None:
            minimum_jump = thresholds.MIN_ISOLATED_MW_JUMP
            reported = {
                index
                for index in reported
                if index > 0
                and points[index] is not None
                and points[index - 1] is not None
                and abs(
                    points[index].MelbourneWubbena
                    - points[index - 1].MelbourneWubbena
                ) > minimum_jump
            }

        return reported

    @staticmethod
    def _coarse_screen(
        points: list[TurboEditPoint | None],
        lw_jumps: set[int],
        lg_jumps: set[int],
    ) -> None:
        last_valid = None
        for index, point in enumerate(points):
            if point is None:
                continue
            if last_valid is None:
                last_valid = index
                continue

            previous = points[last_valid]
            assert previous is not None
            dt = point.Seconds - previous.Seconds
            if dt > 0.0:
                gf_rate = abs(
                    point.GeometryFree - previous.GeometryFree
                ) / dt
                if gf_rate > TurboEditDetector.COARSE_GF_RATE_LIMIT:
                    lg_jumps.add(index)

            if abs(
                point.MelbourneWubbena
                - previous.MelbourneWubbena
            ) > TurboEditDetector.COARSE_MW_JUMP_LIMIT:
                lw_jumps.add(index)

            last_valid = index

    @staticmethod
    def _make_flags(
        valid: list[bool],
        boundaries: set[int],
    ) -> list[int]:
        return [
            2 if not valid[index] else (1 if index in boundaries else 0)
            for index in range(len(valid))
        ]

    @staticmethod
    def _segment_end(flags: list[int], start: int) -> int:
        end = start
        for index in range(start + 1, len(flags)):
            if flags[index] == 1:
                break
            if flags[index] != 2:
                end = index
        return end

    @staticmethod
    def _weighted_mean(
        points: list[TurboEditPoint | None],
        indices: list[int],
    ) -> float | None:
        weighted_sum = 0.0
        total_weight = 0.0
        for index in indices:
            point = points[index]
            if point is None:
                continue
            weight = 1.0
            if point.Elevation is not None and point.Elevation < 10.0:
                weight = 0.3
            weighted_sum += point.MelbourneWubbena * weight
            total_weight += weight
        if total_weight == 0.0:
            return None
        return weighted_sum / total_weight

    @staticmethod
    def _linearfit_requires_boundary(
        x: list[float],
        y: list[float],
        total_change_limit: float = 0.5,
    ) -> bool:
        if len(x) < 2 or len(x) != len(y) or x[-1] <= x[0]:
            return False
        # Date-based seconds have a large common offset relative to the fit span.
        origin = x[len(x) // 2]
        x = [value - origin for value in x]
        n = float(len(x))
        sum_x = sum(x)
        sum_y = sum(y)
        sum_xx = sum(value * value for value in x)
        sum_xy = sum(a * b for a, b in zip(x, y))
        denominator = n * sum_xx - sum_x * sum_x
        if abs(denominator) < 1.0e-20:
            return False
        intercept = (
            sum_y * sum_xx - sum_x * sum_xy
        ) / denominator
        slope = (
            n * sum_xy - sum_x * sum_y
        ) / denominator
        residuals = [
            intercept + slope * xx - yy
            for xx, yy in zip(x, y)
        ]
        rms = math.sqrt(
            sum(value * value for value in residuals) / len(residuals)
        )
        return (
            rms < 2.0e-2
            and abs(slope)
            > total_change_limit / (x[-1] - x[0])
        )

    @staticmethod
    def _resolve_linearfit_tie(
        candidate: int,
        forward: dict[int, float],
        backward: dict[int, float],
        points: list[TurboEditPoint | None],
        nominal_interval: float,
    ) -> int:
        peak = abs(forward[candidate] - backward[candidate])

        def tied(i: int) -> bool:
            return i in forward and i in backward and math.isclose(
                abs(forward[i] - backward[i]), peak, rel_tol=1e-12, abs_tol=1e-12
            )

        pair = [i for i in (candidate - 1, candidate, candidate + 1) if tied(i)]
        if len(pair) != 2:
            return candidate
        first, second = pair
        if tied(first - 1) or tied(second + 1) or first - 1 not in backward:
            return candidate

        # Compare splits only across consecutive, nominally spaced observations.
        if not 0.0 < nominal_interval < math.inf:
            return candidate
        tol = min(0.01, 0.01 * nominal_interval)
        for i in pair:
            previous, current = points[i - 1], points[i]
            if previous is None or current is None:
                return candidate
            dt = current.Seconds - previous.Seconds
            if not nominal_interval - tol <= dt <= nominal_interval + tol:
                return candidate

        # B ends before the proposed boundary; F starts at the boundary.
        first_score = abs(forward[first] - backward[first - 1])
        second_score = abs(forward[second] - backward[first])
        if math.isclose(first_score, second_score, rel_tol=1e-12, abs_tol=1e-12):
            return candidate
        return first if first_score > second_score else second

    @staticmethod
    def _lfbmwa(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        gaps: set[int],
        lw_jumps: set[int],
        thresholds: TurboEditThresholds | None = None,
        *,
        nominal_interval: float,
    ) -> None:
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        window = TurboEditDetector.LFBMWA_WINDOW
        limit = thresholds.LFBMWA_LIMIT
        restart_limit = max(100, len(points) * 5)
        restarts = 0
        index = 0

        while index < len(points):
            # A full flags vector is only needed once an actual segment is
            # entered.  Rebuilding all N flags merely to test this single
            # index made the outer scan O(N^2) for a satellite track.
            # _make_flags() returns 1 here exactly when this epoch is valid
            # and is a gap/MW boundary, so test that condition directly.
            if (
                not valid[index]
                or (index not in gaps and index not in lw_jumps)
            ):
                index += 1
                continue

            start = index
            while restarts < restart_limit:
                restarts += 1
                flags = TurboEditDetector._make_flags(
                    valid,
                    gaps | lw_jumps,
                )
                end = TurboEditDetector._segment_end(flags, start)
                if end - start < window:
                    break

                usable = [
                    i
                    for i in range(start, end + 1)
                    if flags[i] != 2
                ]
                if len(usable) < window:
                    break

                forward_means: dict[int, float] = {}
                backward_means: dict[int, float] = {}

                # Forward 30-point moving averages.
                for pos, current in enumerate(usable):
                    sample = usable[pos : pos + window]
                    if len(sample) < window:
                        break
                    mean = TurboEditDetector._weighted_mean(points, sample)
                    if mean is not None:
                        forward_means[current] = mean

                changed = False
                forward_end = list(forward_means)
                for count, current in enumerate(
                    reversed(forward_end),
                    start=1,
                ):
                    if count <= TurboEditDetector.LFBMWA_IGNORE_EDGE:
                        continue
                    point = points[current]
                    assert point is not None
                    mean = forward_means[current]
                    previous_good = next(
                        (
                            j
                            for j in range(current + 1, end + 1)
                            if flags[j] == 0
                        ),
                        None,
                    )
                    condition = abs(
                        point.MelbourneWubbena - mean
                    ) > 3.0 * limit
                    if previous_good is not None:
                        previous_point = points[previous_good]
                        assert previous_point is not None
                        condition = condition or (
                            abs(point.MelbourneWubbena - mean)
                            > 4.2 * limit
                            and abs(
                                point.MelbourneWubbena
                                - previous_point.MelbourneWubbena
                            )
                            > thresholds.MW_EPOCH_DIFF_LIMIT
                        )
                    if condition:
                        lw_jumps.add(
                            previous_good
                            if previous_good is not None
                            else current
                        )
                        changed = True
                        break
                if changed:
                    continue

                # Backward 30-point moving averages.
                for pos, current in enumerate(usable):
                    sample = usable[max(0, pos - window + 1) : pos + 1]
                    if len(sample) < window:
                        continue
                    mean = TurboEditDetector._weighted_mean(points, sample)
                    if mean is not None:
                        backward_means[current] = mean

                changed = False
                for count, current in enumerate(
                    backward_means,
                    start=1,
                ):
                    if count <= TurboEditDetector.LFBMWA_IGNORE_EDGE:
                        continue
                    point = points[current]
                    assert point is not None
                    mean = backward_means[current]
                    previous_good = next(
                        (
                            j
                            for j in range(current - 1, start - 1, -1)
                            if flags[j] == 0
                        ),
                        None,
                    )
                    condition = abs(
                        point.MelbourneWubbena - mean
                    ) > 3.0 * limit
                    if previous_good is not None:
                        previous_point = points[previous_good]
                        assert previous_point is not None
                        condition = condition or (
                            abs(point.MelbourneWubbena - mean)
                            > 4.2 * limit
                            and abs(
                                point.MelbourneWubbena
                                - previous_point.MelbourneWubbena
                            )
                            > thresholds.MW_EPOCH_DIFF_LIMIT
                        )
                    if condition:
                        lw_jumps.add(current)
                        changed = True
                        break
                if changed:
                    continue

                common = [
                    current
                    for current in forward_means
                    if current in backward_means
                ]
                if common:
                    candidate = max(
                        common,
                        key=lambda current: abs(
                            backward_means[current]
                            - forward_means[current]
                        ),
                    )
                    right = [
                        current
                        for current in usable
                        if current >= candidate
                        and current in backward_means
                    ][:window]
                    left = [
                        current
                        for current in usable
                        if current <= candidate
                        and current in forward_means
                    ][-window:]

                    right_flag = False
                    left_flag = False
                    if len(right) >= 2:
                        right_flag = (
                            TurboEditDetector._linearfit_requires_boundary(
                                [points[i].Seconds for i in right],
                                [backward_means[i] for i in right],
                                thresholds.LFBMWA_LINEAR_CHANGE_LIMIT,
                            )
                        )
                    if len(left) >= 2:
                        left_flag = (
                            TurboEditDetector._linearfit_requires_boundary(
                                [points[i].Seconds for i in left],
                                [forward_means[i] for i in left],
                                thresholds.LFBMWA_LINEAR_CHANGE_LIMIT,
                            )
                        )
                    if right_flag or left_flag:
                        candidate = TurboEditDetector._resolve_linearfit_tie(
                            candidate, forward_means, backward_means, points, nominal_interval
                        )
                        lw_jumps.add(candidate)
                        continue
                break

            flags = TurboEditDetector._make_flags(
                valid,
                gaps | lw_jumps,
            )
            index = TurboEditDetector._segment_end(flags, start) + 1

    @staticmethod
    def _edit_widelane(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        gaps: set[int],
        lw_jumps: set[int],
        thresholds: TurboEditThresholds | None = None,
    ) -> None:
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        flags = TurboEditDetector._make_flags(
            valid,
            gaps | lw_jumps,
        )
        limit = thresholds.WIDELANE_LIMIT
        kobs = 0
        mean = 0.0
        variance = 0.0
        last = None

        for index, point in enumerate(points):
            if point is None or flags[index] == 2:
                continue
            if flags[index] == 1:
                kobs = 0
            if kobs == 0:
                mean = point.MelbourneWubbena
                variance = 0.0
                last = index
                kobs = 1
                continue
            if kobs == 1:
                if abs(point.MelbourneWubbena - mean) <= limit:
                    kobs += 1
                    difference = point.MelbourneWubbena - mean
                    mean += difference / kobs
                    variance += (
                        difference * difference - variance
                    ) / kobs
                else:
                    lw_jumps.add(index)
                    flags[index] = 1
                    mean = point.MelbourneWubbena
                    variance = 0.0
                    kobs = 1
                last = index
                continue

            difference = point.MelbourneWubbena - mean
            last_difference = math.inf
            if last is not None and points[last] is not None:
                last_difference = abs(
                    point.MelbourneWubbena
                    - points[last].MelbourneWubbena
                )
            accepted = (
                abs(difference) <= limit
                or (
                    abs(difference) <= 1.4 * limit
                    and last_difference <= thresholds.MW_EPOCH_DIFF_LIMIT
                )
            )
            if accepted:
                kobs += 1
                mean += difference / kobs
                variance += (
                    difference * difference - variance
                ) / kobs
            else:
                lw_jumps.add(index)
                flags[index] = 1
                mean = point.MelbourneWubbena
                variance = 0.0
                kobs = 1
            last = index

    @staticmethod
    def _mstpir(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        gaps: set[int],
        lw_jumps: set[int],
        lg_jumps: set[int],
        nominal_interval: float,
        thresholds: TurboEditThresholds | None = None,
    ) -> None:
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        nwin = TurboEditDetector.MSTPIR_WINDOW
        step = TurboEditDetector.MSTPIR_STEP
        restart_limit = max(100, len(points) * 5)
        restarts = 0
        index = 0
        provisional: set[int] = set()
        # Allow timestamp jitter up to 10 ms, capped at 1% for high-rate data.
        tolerance = min(0.01, 0.01 * nominal_interval)
        min_spacing = nominal_interval - tolerance
        max_spacing = nominal_interval + tolerance

        while 0.0 < nominal_interval < math.inf and index < len(points):
            # Provisional MSTPIR flags are value 3, never segment boundaries.
            # The old code rebuilt the complete N-element flags list at every
            # outer-loop epoch only to ask whether flags[index] == 1.  That is
            # exactly equivalent to testing validity + boundary membership.
            if (
                not valid[index]
                or (
                    index not in gaps
                    and index not in lw_jumps
                    and index not in lg_jumps
                )
            ):
                index += 1
                continue
            start = index

            while restarts < restart_limit:
                restarts += 1
                flags = TurboEditDetector._make_flags(
                    valid,
                    gaps | lw_jumps | lg_jumps,
                )
                for candidate in provisional:
                    if flags[candidate] == 0:
                        flags[candidate] = 3
                end = TurboEditDetector._segment_end(flags, start)
                if end - start < 3:
                    break

                dd = [math.nan] * len(points)
                dd_valid = [False] * len(points)
                previous_index = [-1] * len(points)
                for current in range(start + 1, end):
                    if flags[current] == 2 or points[current] is None:
                        continue
                    previous = current
                    for candidate in range(current - 1, start - 1, -1):
                        if flags[candidate] < 2:
                            previous = candidate
                            break
                    following = current
                    for candidate in range(current + 1, end + 1):
                        if flags[candidate] == 0:
                            following = candidate
                            break
                    if previous < start or following > end:
                        continue
                    if previous == current or following == current:
                        continue
                    left_dt = points[current].Seconds - points[previous].Seconds
                    right_dt = points[following].Seconds - points[current].Seconds
                    if not (
                        min_spacing <= left_dt <= max_spacing
                        and min_spacing <= right_dt <= max_spacing
                    ):
                        continue
                    dd[current] = (
                        points[following].GeometryFree
                        - 2.0 * points[current].GeometryFree
                        + points[previous].GeometryFree
                    )
                    dd_valid[current] = math.isfinite(dd[current])
                    previous_index[current] = previous

                windows: list[tuple[int, int]] = []
                if end - start <= nwin:
                    windows.append((start, end))
                else:
                    window_start = start
                    while window_start < end - nwin:
                        windows.append(
                            (window_start, min(window_start + nwin, end))
                        )
                        window_start += step

                restarted = False
                for window_start, window_end in windows:
                    # Both window types use only computed, finite differences.
                    # A genuine value of 999 remains valid; epoch indices stay intact.
                    values = [
                        dd[i]
                        for i in range(window_start, window_end + 1)
                        if dd_valid[i]
                    ]
                    if len(values) < 2:
                        continue
                    mean = sum(values) / len(values)
                    variance = (
                        sum(value * value for value in values)
                        / len(values)
                        - mean * mean
                    )
                    sigma = math.sqrt(max(variance, 0.0))
                    if sigma == 0.0:
                        continue

                    for current in range(window_start, window_end + 1):
                        if not dd_valid[current]:
                            continue
                        if (
                            abs(dd[current] - mean)
                            <= thresholds.MSTPIR_SIGMA_FACTOR * sigma
                        ):
                            continue
                        previous = previous_index[current]
                        if previous in provisional:
                            lg_jumps.add(current)
                            restarted = True
                            break
                        provisional.add(current)
                    if restarted:
                        break
                if restarted:
                    continue
                break

            flags = TurboEditDetector._make_flags(
                valid,
                gaps | lw_jumps | lg_jumps,
            )
            for candidate in provisional:
                if flags[candidate] == 0:
                    flags[candidate] = 3
            index = TurboEditDetector._segment_end(flags, start) + 1

        # PRIDE mstpir initializes flg==1 for every existing LG jump, MW
        # jump and gap boundary, then exports every final flg==1 value as an
        # LG jump.  This promotion is important because check_ionosphere
        # subsequently uses LG jumps as its internal boundaries.
        lg_jumps.update(
            candidate
            for candidate in (gaps | lw_jumps)
            if 0 <= candidate < len(valid) and valid[candidate]
        )

    @staticmethod
    def _solve_linear_system(
        matrix: list[list[float]],
        vector: list[float],
    ) -> list[float] | None:
        size = len(vector)
        if size == 0:
            return []
        augmented = [
            list(matrix[row]) + [vector[row]]
            for row in range(size)
        ]
        for column in range(size):
            pivot = max(
                range(column, size),
                key=lambda row: abs(augmented[row][column]),
            )
            if abs(augmented[pivot][column]) < 1.0e-20:
                return None
            if pivot != column:
                augmented[column], augmented[pivot] = (
                    augmented[pivot],
                    augmented[column],
                )
            divisor = augmented[column][column]
            for item in range(column, size + 1):
                augmented[column][item] /= divisor
            for row in range(size):
                if row == column:
                    continue
                factor = augmented[row][column]
                for item in range(column, size + 1):
                    augmented[row][item] -= (
                        factor * augmented[column][item]
                    )
        return [augmented[row][size] for row in range(size)]

    @staticmethod
    def _polydf(
        x: list[float],
        y: list[float],
        flags: list[int],
        degree: int,
    ) -> tuple[list[float], float, list[int], int]:
        n = len(x)
        residuals = [0.0] * n
        previous_indices = [0] * n
        usable = [i for i in range(n) if flags[i] <= 1]
        if len(usable) < 2:
            return residuals, 999.0, previous_indices, 1
        xmin = min(x[i] for i in usable)
        xmax = max(x[i] for i in usable)
        if xmin == xmax:
            return residuals, 999.0, previous_indices, 1
        center = (xmax + xmin) / 2.0
        scale = 2.0 / (xmax - xmin)

        normal = [[0.0] * degree for _ in range(degree)]
        rhs = [0.0] * degree
        neff = 0
        for j in range(n - 1, 0, -1):
            if flags[j] != 0:
                continue
            previous = j - 1
            while previous >= 0 and flags[previous] > 1:
                previous -= 1
            if previous < 0:
                continue
            neff += 1
            xj = (x[j] - center) * scale
            xp = (x[previous] - center) * scale
            row = [
                xp ** power - xj ** power
                for power in range(1, degree + 1)
            ]
            for a in range(degree):
                rhs[a] += row[a] * (y[previous] - y[j])
                for b in range(degree):
                    normal[a][b] += row[a] * row[b]

        if neff < degree:
            return residuals, 999.0, previous_indices, 2
        coefficients = TurboEditDetector._solve_linear_system(
            normal,
            rhs,
        )
        if coefficients is None:
            return residuals, 999.0, previous_indices, 3

        sum_squared = 0.0
        max_squared = 0.0
        for j in range(n - 1, 0, -1):
            if flags[j] > 1:
                continue
            previous = j - 1
            while previous >= 0 and flags[previous] > 1:
                previous -= 1
            if previous < 0:
                continue
            xj = (x[j] - center) * scale
            xp = (x[previous] - center) * scale
            fitted = 0.0
            for power, coefficient in enumerate(coefficients, start=1):
                fitted += coefficient * (
                    xp ** power - xj ** power
                )
            residual = fitted - (y[previous] - y[j])
            residuals[j] = residual
            previous_indices[j] = previous + 1
            if flags[j] == 0:
                squared = residual * residual
                sum_squared += squared
                max_squared = max(max_squared, squared)

        dof = neff - degree
        if dof <= 0 or sum_squared <= 0.0:
            return residuals, 999.0, previous_indices, 4
        rms = math.sqrt(sum_squared / dof)
        reduced = sum_squared - max_squared
        if dof - 1 > 0 and reduced > 0.0:
            rms1 = math.sqrt(reduced / (dof - 1))
            if rms1 > 0.0 and rms / rms1 > 2.0:
                rms = rms1
        return residuals, rms, previous_indices, 0

    @staticmethod
    def _check_for_jump(
        x: list[float],
        y: list[float],
        flags: list[int],
        max_degree: int,
        max_iterations: int,
        bias_limit: float,
        sigma_limit: float,
    ) -> tuple[list[int], list[float], float, int]:
        # In PRIDE check_for_jump.f90, flg is modified by reference.  Keep
        # those internal edits and return them to check_ionosphere so later
        # local polynomial fits see the same working state.
        working = list(flags)
        degree = 0
        previous_rms = 1.0e10

        # The original Fortran loop is driven by newly flagged points and
        # gradual degree increases.  Keep a defensive bound equivalent to
        # the MATLAB port rather than truncating after only two passes.
        max_outer = max(5, max_iterations * (max_degree + 2) + 5)
        outer = 0
        again = True
        residuals = [0.0] * len(y)
        rms = 999.0
        error = 0

        while again and outer < max_outer:
            outer += 1
            residuals, rms, previous_indices, error = (
                TurboEditDetector._polydf(
                    x,
                    y,
                    working,
                    degree,
                )
            )
            if error != 0:
                return working, residuals, rms, error

            newly_flagged = 0
            for index in range(len(working)):
                if previous_indices[index] == 0:
                    continue
                if abs(residuals[index]) > max(
                    3.0 * rms,
                    bias_limit,
                ):
                    if working[index] == 0:
                        working[index] = 1
                        newly_flagged += 1

            again = False
            if newly_flagged != 0:
                again = True
            elif rms > sigma_limit:
                again = True
                if previous_rms > 0.0 and rms / previous_rms > 0.95:
                    degree += 1
                if degree > max_degree:
                    again = False
            previous_rms = rms

        # PRIDE returns residuals from a final degree-1 difference fit using
        # the internally edited flg state.
        residuals, rms, _, error = TurboEditDetector._polydf(
            x,
            y,
            working,
            1,
        )
        return working, residuals, rms, error

    @staticmethod
    def _check_ionosphere(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        lg_jumps: set[int],
        nominal_interval: float,
        thresholds: TurboEditThresholds | None = None,
    ) -> None:
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        ratio = (
            nominal_interval / 30.0
            if nominal_interval > 30.0
            else 1.0
        )
        limit = thresholds.IONO_LIMIT * ratio
        rms_limit = thresholds.IONO_RMS_LIMIT * ratio
        npt0 = 3
        nwithin = 8

        # PRIDE check_ionosphere.f90 builds one internal flg vector from the
        # LG-jump state present on entry.  check_for_jump modifies this flg
        # vector by reference, and those internal edits persist into later
        # polynomial fits.  New outer set=true decisions are exported to
        # flagall as LG jumps but do NOT modify this internal flg vector.
        flags = [
            2 if not valid[index] else (1 if index in lg_jumps else 0)
            for index in range(len(points))
        ]

        for current, point in enumerate(points):
            if point is None or not valid[current]:
                continue

            before: list[int] = []
            for candidate in range(current - 1, -1, -1):
                if current - candidate > nwithin:
                    break
                if flags[candidate] < 2:
                    before.append(candidate)
                    if len(before) == npt0:
                        break

            # PRIDE sets the external LG-jump flag when no usable point
            # exists before the current epoch.  The later continuity filter
            # suppresses natural first/reacquisition boundaries from the
            # reported cycle-slip output.
            if not before:
                lg_jumps.add(current)
                continue

            after: list[int] = []
            for candidate in range(current, len(points)):
                if candidate - current >= nwithin:
                    break
                if flags[candidate] < 2:
                    after.append(candidate)
                    if len(after) == npt0:
                        break

            start = before[-1]
            end = after[-1] if after else current
            local_indices = list(range(start, end + 1))
            x = [
                points[index].Seconds
                if points[index] is not None
                else 0.0
                for index in local_indices
            ]
            y = [
                points[index].GeometryFree
                if points[index] is not None
                else 0.0
                for index in local_indices
            ]
            local_flags = [flags[index] for index in local_indices]
            (
                edited_local_flags,
                residuals,
                rms,
                error,
            ) = TurboEditDetector._check_for_jump(
                x,
                y,
                local_flags,
                max_degree=2,
                max_iterations=2,
                bias_limit=thresholds.IONO_BIAS_LIMIT,
                sigma_limit=thresholds.IONO_SIGMA_LIMIT,
            )

            # check_for_jump's flg edits are internal working-state changes
            # and must persist for later epochs, exactly as Fortran pass-by-
            # reference semantics do.
            for offset, index in enumerate(local_indices):
                flags[index] = edited_local_flags[offset]

            local_current = current - start
            should_flag = error != 0
            if not should_flag and local_current < len(residuals):
                residual = residuals[local_current]
                should_flag = (
                    rms > rms_limit
                    or abs(residual) > max(3.0 * rms, limit)
                )
            if should_flag:
                # Export the outer decision only.  Do not set flags[current]
                # here: the original Fortran updates flagall, not local flg.
                lg_jumps.add(current)

    @staticmethod
    def _ionosphere_check(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        lg_jumps: set[int],
        nominal_interval: float,
        thresholds: TurboEditThresholds | None = None,
    ) -> None:
        """Run the final GF stage selected by ``thresholds.IONO_CHECK``."""
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        if thresholds.IONO_CHECK == "polynomial":
            TurboEditDetector._check_ionosphere(
                points, valid, lg_jumps, nominal_interval, thresholds,
            )
        elif thresholds.IONO_CHECK == "step":
            TurboEditDetector._check_ionosphere_step(
                points, valid, lg_jumps, nominal_interval, thresholds,
            )
        else:
            raise ValueError(
                "Unknown TurboEdit ionosphere check: "
                + str(thresholds.IONO_CHECK)
            )

    # Step check window: up to 5 epochs before and 5 from the tested epoch,
    # at least 2 on each side and 6 in total (two degrees of freedom).
    STEP_MAX_SIDE = 5
    STEP_MIN_SIDE = 2
    STEP_MIN_TOTAL = 6
    STEP_SIGMA_FLOOR = 0.02

    @staticmethod
    def _step_statistics(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        nominal_interval: float,
    ) -> dict[int, tuple[float, float]]:
        """Return {epoch: (GF step estimate, step / its standard error)}.

        For every usable epoch k whose predecessor is usable and nominally
        spaced, GF over up to five contiguous nominally spaced epochs before
        k and up to five from k on is fitted by least squares with
        ``a + b x + c x^2 + s H(x >= 0)`` (x in epochs). The uncertainty of
        the step s comes from the fit residual, so ionospheric irregularity
        and low-elevation noise raise the bar instead of producing flags,
        while smooth ionospheric variation is absorbed by the quadratic.
        """
        tolerance = max(0.25, 0.25 * nominal_interval)

        def nominal(earlier: int, later: int) -> bool:
            return abs(
                points[later].Seconds
                - points[earlier].Seconds
                - nominal_interval
            ) <= tolerance

        stats: dict[int, tuple[float, float]] = {}
        count = len(points)
        max_side = TurboEditDetector.STEP_MAX_SIDE
        for current in range(1, count):
            if not (valid[current] and valid[current - 1]):
                continue
            if not nominal(current - 1, current):
                continue

            before = [current - 1]
            candidate = current - 2
            while (
                candidate >= 0
                and len(before) < max_side
                and valid[candidate]
                and nominal(candidate, before[-1])
            ):
                before.append(candidate)
                candidate -= 1

            after = [current]
            candidate = current + 1
            while (
                candidate < count
                and len(after) < max_side
                and valid[candidate]
                and nominal(after[-1], candidate)
            ):
                after.append(candidate)
                candidate += 1

            shape = _step_shape(len(before), len(after))
            if shape is None:
                continue

            values = [points[i].GeometryFree for i in reversed(before)]
            values += [points[i].GeometryFree for i in after]
            origin = values[0]
            values = [value - origin for value in values]

            step = sum(
                weight * value
                for weight, value in zip(shape.Weights, values)
            )
            rss = sum(
                value * sum(r * v for r, v in zip(row, values))
                for value, row in zip(values, shape.Residual)
            )
            sigma = math.sqrt(
                max(rss, 0.0) / shape.Dof * shape.VarianceFactor
            )
            stats[current] = (
                step,
                abs(step) / max(sigma, TurboEditDetector.STEP_SIGMA_FLOOR),
            )
        return stats

    @staticmethod
    def _check_ionosphere_step(
        points: list[TurboEditPoint | None],
        valid: list[bool],
        lg_jumps: set[int],
        nominal_interval: float,
        thresholds: TurboEditThresholds | None = None,
    ) -> None:
        """Flag GF steps that are large and well above their uncertainty.

        An epoch is flagged when |s| >= IONO_STEP_MIN, |s| / sigma_s >=
        IONO_STEP_Z, and that ratio is not smaller at either neighbouring
        epoch, so one step yields one flag at the epoch where it starts.
        """
        thresholds = thresholds or TurboEditDetector.STRICT_THRESHOLDS
        if not 0.0 < nominal_interval < math.inf:
            return
        stats = TurboEditDetector._step_statistics(
            points, valid, nominal_interval,
        )
        for current, (step, ratio) in stats.items():
            if abs(step) < thresholds.IONO_STEP_MIN:
                continue
            if ratio < thresholds.IONO_STEP_Z:
                continue
            if (
                ratio < stats.get(current - 1, (0.0, 0.0))[1]
                or ratio < stats.get(current + 1, (0.0, 0.0))[1]
            ):
                continue
            lg_jumps.add(current)


@dataclass(frozen=True)
class _StepShape:
    """Least-squares operators for one step-check window shape."""

    Weights: tuple[float, ...]  # step estimate s = sum(w * y)
    Residual: tuple[tuple[float, ...], ...]  # I - H
    VarianceFactor: float  # (A^T A)^-1 entry of the step parameter
    Dof: int


def _invert_matrix(matrix: list[list[float]]) -> list[list[float]]:
    size = len(matrix)
    work = [
        row[:] + [1.0 if i == j else 0.0 for j in range(size)]
        for i, row in enumerate(matrix)
    ]
    for column in range(size):
        pivot = max(range(column, size), key=lambda row: abs(work[row][column]))
        work[column], work[pivot] = work[pivot], work[column]
        divisor = work[column][column]
        work[column] = [value / divisor for value in work[column]]
        for row in range(size):
            factor = work[row][column]
            if row != column and factor:
                work[row] = [
                    a - factor * b for a, b in zip(work[row], work[column])
                ]
    return [row[size:] for row in work]


_STEP_SHAPES: dict[tuple[int, int], _StepShape] = {}


def _step_shape(before: int, after: int) -> _StepShape | None:
    """Return (and cache) the operators for a window, or None if too small."""
    if (
        before < TurboEditDetector.STEP_MIN_SIDE
        or after < TurboEditDetector.STEP_MIN_SIDE
        or before + after < TurboEditDetector.STEP_MIN_TOTAL
    ):
        return None
    key = (before, after)
    shape = _STEP_SHAPES.get(key)
    if shape is not None:
        return shape

    xs = [float(x) for x in range(-before, after)]
    rows = [[1.0, x, x * x, 1.0 if x >= 0 else 0.0] for x in xs]
    size = len(rows)
    normal = [
        [sum(r[i] * r[j] for r in rows) for j in range(4)]
        for i in range(4)
    ]
    inverse = _invert_matrix(normal)
    pinv = [
        [sum(inverse[i][k] * rows[t][k] for k in range(4)) for t in range(size)]
        for i in range(4)
    ]
    hat = [
        [sum(rows[a][i] * pinv[i][b] for i in range(4)) for b in range(size)]
        for a in range(size)
    ]
    shape = _StepShape(
        Weights=tuple(pinv[3]),
        Residual=tuple(
            tuple((1.0 if a == b else 0.0) - hat[a][b] for b in range(size))
            for a in range(size)
        ),
        VarianceFactor=inverse[3][3],
        Dof=size - 4,
    )
    _STEP_SHAPES[key] = shape
    return shape


class TurboEditFrequency:
    """Resolve carrier frequencies from RINEX 3.05 signal definitions.

    The lookup is intentionally tied to the complete RINEX observation
    signal suffix (for example ``1X`` or ``5Q``), not merely to a generic
    frequency-band number.  This keeps TurboEdit configuration validation
    consistent with the observation-code tables used by the application.

    GLONASS legacy G1/G2 remain the only FDMA signals: their frequencies
    require the satellite-specific channel number from the same-day
    broadcast navigation file.  GLONASS G1a/G2a/G3 and all supported
    signals of the other constellations use the fixed carrier frequencies
    listed by RINEX 3.05.
    """

    # Fixed-frequency signal suffixes from the RINEX 3.05 observation-code
    # tables.  A code and carrier-phase observation with the same suffix
    # (e.g. C1X/L1X) therefore resolve to exactly the same carrier frequency.
    # SBAS is intentionally omitted from TurboEdit support.
    _FIXED_SIGNAL_HZ = {
        "G": {
            # GPS L1 / 1575.42 MHz
            "1C": 1575.42e6,
            "1S": 1575.42e6,
            "1L": 1575.42e6,
            "1X": 1575.42e6,
            "1P": 1575.42e6,
            "1W": 1575.42e6,
            "1Y": 1575.42e6,
            "1M": 1575.42e6,
            # GPS L2 / 1227.60 MHz
            "2C": 1227.60e6,
            "2D": 1227.60e6,
            "2S": 1227.60e6,
            "2L": 1227.60e6,
            "2X": 1227.60e6,
            "2P": 1227.60e6,
            "2W": 1227.60e6,
            "2Y": 1227.60e6,
            "2M": 1227.60e6,
            # GPS L5 / 1176.45 MHz
            "5I": 1176.45e6,
            "5Q": 1176.45e6,
            "5X": 1176.45e6,
        },
        "E": {
            # Galileo E1 / 1575.42 MHz
            "1A": 1575.42e6,
            "1B": 1575.42e6,
            "1C": 1575.42e6,
            "1X": 1575.42e6,
            "1Z": 1575.42e6,
            # Galileo E5a / 1176.45 MHz
            "5I": 1176.45e6,
            "5Q": 1176.45e6,
            "5X": 1176.45e6,
            # Galileo E5b / 1207.140 MHz
            "7I": 1207.140e6,
            "7Q": 1207.140e6,
            "7X": 1207.140e6,
            # Galileo E5(E5a+E5b) / 1191.795 MHz
            "8I": 1191.795e6,
            "8Q": 1191.795e6,
            "8X": 1191.795e6,
            # Galileo E6 / 1278.75 MHz
            "6A": 1278.75e6,
            "6B": 1278.75e6,
            "6C": 1278.75e6,
            "6X": 1278.75e6,
            "6Z": 1278.75e6,
        },
        "C2": {
            # BDS-2 B1 / 1561.098 MHz
            "2I": 1561.098e6,
            "2Q": 1561.098e6,
            "2X": 1561.098e6,
            # BDS-2 B2 / 1207.140 MHz
            "7I": 1207.140e6,
            "7Q": 1207.140e6,
            "7X": 1207.140e6,
            # BDS-2 B3 / 1268.52 MHz
            "6I": 1268.52e6,
            "6Q": 1268.52e6,
            "6X": 1268.52e6,
        },
        "C3": {
            # BDS-3 B1 legacy-compatible signal / 1561.098 MHz
            "2I": 1561.098e6,
            "2Q": 1561.098e6,
            "2X": 1561.098e6,
            # BDS-3 B1C and B1A / 1575.42 MHz
            "1D": 1575.42e6,
            "1P": 1575.42e6,
            "1X": 1575.42e6,
            "1S": 1575.42e6,
            "1L": 1575.42e6,
            "1Z": 1575.42e6,
            # BDS-3 B2a / 1176.45 MHz
            "5D": 1176.45e6,
            "5P": 1176.45e6,
            "5X": 1176.45e6,
            # BDS-3 B2b / 1207.140 MHz
            "7D": 1207.140e6,
            "7P": 1207.140e6,
            "7Z": 1207.140e6,
            # BDS-3 B2(B2a+B2b) / 1191.795 MHz
            "8D": 1191.795e6,
            "8P": 1191.795e6,
            "8X": 1191.795e6,
            # BDS-3 B3 / 1268.52 MHz and B3A / 1268.52 MHz
            "6I": 1268.52e6,
            "6Q": 1268.52e6,
            "6X": 1268.52e6,
            "6D": 1268.52e6,
            "6P": 1268.52e6,
            "6Z": 1268.52e6,
        },
        "J": {
            # QZSS L1 / 1575.42 MHz
            "1C": 1575.42e6,
            "1S": 1575.42e6,
            "1L": 1575.42e6,
            "1X": 1575.42e6,
            "1Z": 1575.42e6,
            "1B": 1575.42e6,
            # QZSS L2 / 1227.60 MHz
            "2S": 1227.60e6,
            "2L": 1227.60e6,
            "2X": 1227.60e6,
            # QZSS L5 / 1176.45 MHz
            "5I": 1176.45e6,
            "5Q": 1176.45e6,
            "5X": 1176.45e6,
            "5D": 1176.45e6,
            "5P": 1176.45e6,
            "5Z": 1176.45e6,
            # QZSS L6 / 1278.75 MHz
            "6S": 1278.75e6,
            "6L": 1278.75e6,
            "6X": 1278.75e6,
            "6E": 1278.75e6,
            "6Z": 1278.75e6,
        },
        "I": {
            # NavIC/IRNSS L5 / 1176.45 MHz
            "5A": 1176.45e6,
            "5B": 1176.45e6,
            "5C": 1176.45e6,
            "5X": 1176.45e6,
            # NavIC/IRNSS S / 2492.028 MHz
            "9A": 2492.028e6,
            "9B": 2492.028e6,
            "9C": 2492.028e6,
            "9X": 2492.028e6,
        },
    }

    # GLONASS G1/G2 FDMA signals.  The pair stores (base Hz, channel step Hz).
    _GLONASS_FDMA_HZ = {
        "1C": (1602.0e6, 0.5625e6),
        "1P": (1602.0e6, 0.5625e6),
        "2C": (1246.0e6, 0.4375e6),
        "2P": (1246.0e6, 0.4375e6),
    }

    # GLONASS CDMA signals have fixed carrier frequencies and do not require
    # the frequency-slot number from the broadcast navigation file.
    _GLONASS_FIXED_HZ = {
        "4A": 1600.995e6,
        "4B": 1600.995e6,
        "4X": 1600.995e6,
        "6A": 1248.06e6,
        "6B": 1248.06e6,
        "6X": 1248.06e6,
        "3I": 1202.025e6,
        "3Q": 1202.025e6,
        "3X": 1202.025e6,
    }

    @staticmethod
    def _signal_suffix(obs_type: str) -> str | None:
        if (
            len(obs_type) != 3
            or obs_type[0] not in {"C", "L"}
        ):
            return None
        return obs_type[1:]

    @staticmethod
    def is_supported_observation(
        constellation: str,
        obs_type: str,
    ) -> bool:
        """Return whether a Cxx/Lxx observation is in the supported table."""
        suffix = TurboEditFrequency._signal_suffix(obs_type)
        if suffix is None:
            return False

        if constellation == "R":
            return (
                suffix in TurboEditFrequency._GLONASS_FDMA_HZ
                or suffix in TurboEditFrequency._GLONASS_FIXED_HZ
            )

        return suffix in TurboEditFrequency._FIXED_SIGNAL_HZ.get(
            constellation,
            {},
        )

    @staticmethod
    def frequency_hz(
        constellation: str,
        obs_type: str,
        glonass_channel: int | None = None,
    ) -> float | None:
        suffix = TurboEditFrequency._signal_suffix(obs_type)
        if suffix is None:
            return None

        if constellation == "R":
            fdma = TurboEditFrequency._GLONASS_FDMA_HZ.get(suffix)
            if fdma is not None:
                if glonass_channel is None:
                    return None
                base_hz, step_hz = fdma
                return base_hz + glonass_channel * step_hz

            return TurboEditFrequency._GLONASS_FIXED_HZ.get(suffix)

        return TurboEditFrequency._FIXED_SIGNAL_HZ.get(
            constellation,
            {},
        ).get(suffix)

    @staticmethod
    def is_glonass_cdma_observation(obs_type: str) -> bool:
        """Return True for GLONASS G3, G1a or G2a observations."""
        suffix = TurboEditFrequency._signal_suffix(obs_type)
        return (
            suffix is not None
            and suffix in TurboEditFrequency._GLONASS_FIXED_HZ
        )

    @staticmethod
    def requires_glonass_fdma_channel(obs_type: str) -> bool:
        """Return True for legacy GLONASS G1/G2 FDMA observations."""
        suffix = TurboEditFrequency._signal_suffix(obs_type)
        return (
            suffix is not None
            and suffix in TurboEditFrequency._GLONASS_FDMA_HZ
        )

    @staticmethod
    def form_observables(
        phase1_cycles: float,
        phase2_cycles: float,
        code1_m: float,
        code2_m: float,
        frequency1_hz: float,
        frequency2_hz: float,
    ) -> tuple[float, float] | None:
        if (
            frequency1_hz <= 0.0
            or frequency2_hz <= 0.0
            or frequency1_hz == frequency2_hz
        ):
            return None

        lambda1 = SPEED_OF_LIGHT / frequency1_hz
        lambda2 = SPEED_OF_LIGHT / frequency2_hz
        lambda_w = SPEED_OF_LIGHT / (
            frequency1_hz - frequency2_hz
        )
        ratio = frequency1_hz / frequency2_hz

        geometry_free = (
            lambda1 * phase1_cycles
            - lambda2 * phase2_cycles
        ) / (lambda2 - lambda1)

        melbourne_wubbena = (
            phase1_cycles
            - phase2_cycles
            - (
                ratio * code1_m + code2_m
            )
            / (1.0 + ratio)
            / lambda_w
        )

        return geometry_free, melbourne_wubbena
