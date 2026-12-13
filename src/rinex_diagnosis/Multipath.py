import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import get_special_event_record_count
from rinex_diagnosis.CycleSlips import (
    CycleSlipFreeArc,
    CycleSlips,
    TurboEditConfig,
)
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.TurboEdit import SPEED_OF_LIGHT, TurboEditFrequency


@dataclass(frozen=True)
class MultipathEpochValue:
    Constellation: str
    SatId: str
    Epoch: datetime
    EpochIndex: int
    ArcIndex: int
    MP1Cm: float
    MP2Cm: float
    Elevation: float | None


@dataclass(frozen=True)
class MultipathFileResult:
    FilePath: str
    OutputPath: str
    Values: tuple[MultipathEpochValue, ...]
    SummaryOutputPath: str = ""
    RawOutputPath: str = ""


@dataclass(frozen=True)
class _RawMultipathPoint:
    Epoch: datetime
    EpochIndex: int
    MP1M: float
    MP2M: float
    Elevation: float | None


@dataclass(frozen=True)
class _MultipathSeries:
    MP1Values: tuple[MultipathEpochValue, ...]
    MP2Values: tuple[MultipathEpochValue, ...]
    MP1MergedRms: float | None = None
    MP2MergedRms: float | None = None


class Multipath:
    """Dual-frequency code multipath computation on TurboEdit-clean arcs."""

    _REPORT_ORDER = ("G", "R", "E", "C2", "C3", "J", "I")
    _REPORT_CODES = {
        "G": "G",
        "R": "R",
        "E": "E",
        "C2": "C2",
        "C3": "C3",
        "J": "Q",
        "I": "I",
    }
    _GROSS_ERROR_BOUNDS = {
        "G": ((9_500_000, 40_500_000), (3.5e7, 2.25e8)),
        "R": ((9_000_000, 40_500_000), (3.5e7, 2.25e8)),
        "E": ((8_000_000, 49_500_000), (3.0e7, 2.55e8)),
        "C3": ((10_500_000, 60_000_000), (4.0e7, 2.8e8)),
    }

    @staticmethod
    def _format_epoch(epoch: datetime) -> str:
        base = epoch.strftime("%Y-%m-%d %H:%M:%S")
        if epoch.microsecond:
            return base + f".{epoch.microsecond:06d}".rstrip("0")
        return base

    @staticmethod
    def _report_satellite_id(constellation: str, sat_id: str) -> str:
        if constellation == "J" and sat_id.startswith("J"):
            return "Q" + sat_id[1:]
        return sat_id

    @staticmethod
    def _header_metadata(lines: list[str]) -> tuple[str, str]:
        receiver = "Unknown"
        antenna = "Unknown"

        for line in lines:
            if "REC # / TYPE / VERS" in line:
                value = line[20:60].rstrip() if len(line) >= 20 else ""
                if value.strip():
                    receiver = value.strip()
            elif "ANT # / TYPE" in line:
                value = line[20:40].rstrip() if len(line) >= 20 else ""
                if value.strip():
                    antenna = value.strip()
            elif "END OF HEADER" in line:
                break

        return receiver, antenna

    @staticmethod
    def _prepare_observation_indices(
        configs: dict[str, TurboEditConfig],
        selected_systems: list[str],
        header_obs_types: dict[str, list[str]],
    ) -> dict[str, tuple[TurboEditConfig, tuple[tuple[str, int], ...]]]:
        prepared_by_system: dict[
            str,
            tuple[TurboEditConfig, tuple[tuple[str, int], ...]],
        ] = {}

        for constellation in selected_systems:
            configured = configs.get(constellation)
            header_list = header_obs_types.get(constellation)
            if configured is None or header_list is None:
                continue

            config = CycleSlips._select_turboedit_config_for_header(
                constellation,
                configured,
                header_list,
            )
            if config is None:
                continue

            prepared: list[tuple[str, int]] = []
            for obs_type in config.ObservationTypes:
                try:
                    obs_index = header_list.index(constellation + "_" + obs_type)
                except ValueError:
                    prepared = []
                    break
                prepared.append((obs_type, obs_index))

            if len(prepared) == 4:
                prepared_by_system[constellation] = (config, tuple(prepared))

        return prepared_by_system

    @staticmethod
    def _build_arc_lookup(
        arcs: dict[tuple[str, str], list[CycleSlipFreeArc]],
    ) -> dict[tuple[str, str], dict[int, int]]:
        lookup: dict[tuple[str, str], dict[int, int]] = {}

        for key, satellite_arcs in arcs.items():
            epoch_to_arc: dict[int, int] = {}
            for arc_index, arc in enumerate(satellite_arcs):
                for epoch_index in arc.EpochIndices:
                    epoch_to_arc[epoch_index] = arc_index
            if epoch_to_arc:
                lookup[key] = epoch_to_arc

        return lookup

    @staticmethod
    def _split_raw_arcs_on_observation_interruptions(
        raw_by_arc: dict[
            tuple[str, str, int], list[_RawMultipathPoint]
        ],
        required_obs_valid_epochs: dict[
            tuple[str, str], set[int]
        ],
        nominal_interval_seconds: float,
    ) -> dict[tuple[str, str, int], list[_RawMultipathPoint]]:
        """Split TurboEdit arcs at observation or whole-epoch interruptions.

        TurboEdit's detector intentionally suppresses a jump when the
        immediately preceding nominal epoch has no complete four-observation
        set.  That convention is useful for the visible Cycle Slip report,
        but Multipath must not carry a carrier-phase ambiguity across a loss
        and reacquisition of any configured C1/C2/L1/L2 observation.

        Two continuity checks are used here:

        * a recorded RINEX epoch between two retained MP points is missing one
          or more of the four configured observations; or
        * one or more *whole* nominal RINEX epochs are absent from the file,
          detected from the elapsed epoch time versus the number of recorded
          epoch-index steps.

        Because the first check uses raw four-observation availability, an
        epoch excluded only by the elevation cut-off does *not* split the
        ambiguity arc when all four raw observations are still present.
        """
        refined: dict[
            tuple[str, str, int], list[_RawMultipathPoint]
        ] = {}
        next_arc_index: dict[tuple[str, str], int] = {}

        for (constellation, sat_id, original_arc_index), points in sorted(
            raw_by_arc.items(),
            key=lambda item: (item[0][0], item[0][1], item[0][2]),
        ):
            if not points:
                continue

            sat_key = (constellation, sat_id)
            valid_epochs = required_obs_valid_epochs.get(sat_key, set())
            ordered = sorted(points, key=lambda point: point.EpochIndex)

            segments: list[list[_RawMultipathPoint]] = []
            current: list[_RawMultipathPoint] = []
            previous: _RawMultipathPoint | None = None

            for point in ordered:
                starts_new_arc = False
                if previous is not None:
                    # If even one recorded normal RINEX epoch between two
                    # retained MP points lacks the complete configured
                    # observation set, the carrier ambiguity cannot be
                    # assumed continuous.
                    starts_new_arc = any(
                        epoch_index not in valid_epochs
                        for epoch_index in range(
                            previous.EpochIndex + 1,
                            point.EpochIndex,
                        )
                    )

                    # Epoch indices alone cannot reveal a whole-file outage:
                    # if, for example, a 30 s RINEX jumps directly from
                    # 02:14:00 to 02:15:30, those two records still receive
                    # consecutive indices.  Compare elapsed time with the
                    # amount expected from the recorded epoch-index advance.
                    # This also avoids splitting merely because intermediate
                    # recorded epochs were removed by the elevation cut-off.
                    if (
                        not starts_new_arc
                        and nominal_interval_seconds > 0.0
                    ):
                        epoch_steps = (
                            point.EpochIndex - previous.EpochIndex
                        )
                        if epoch_steps > 0:
                            expected_seconds = (
                                nominal_interval_seconds * epoch_steps
                            )
                            actual_seconds = (
                                point.Epoch - previous.Epoch
                            ).total_seconds()
                            tolerance_seconds = max(
                                1.0e-3,
                                nominal_interval_seconds * 1.0e-3,
                            )
                            if (
                                actual_seconds
                                > expected_seconds + tolerance_seconds
                            ):
                                starts_new_arc = True

                if starts_new_arc and current:
                    segments.append(current)
                    current = []

                current.append(point)
                previous = point

            if current:
                segments.append(current)

            arc_index = next_arc_index.get(sat_key, 0)
            for segment in segments:
                refined[(constellation, sat_id, arc_index)] = segment
                arc_index += 1
            next_arc_index[sat_key] = arc_index

        return refined

    @staticmethod
    def _frequency_pair(
        constellation: str,
        sat_id: str,
        config: TurboEditConfig,
        glonass_ephemerides_by_prn: dict[str, list],
        glonass_cache: dict[tuple[str, str, str], tuple[float, float] | None],
    ) -> tuple[float, float] | None:
        if constellation != "R":
            frequency_1 = TurboEditFrequency.frequency_hz(
                constellation,
                config.Phase1,
            )
            frequency_2 = TurboEditFrequency.frequency_hz(
                constellation,
                config.Phase2,
            )
        else:
            cache_key = (sat_id, config.Phase1, config.Phase2)
            if cache_key in glonass_cache:
                return glonass_cache[cache_key]

            requires_fdma = (
                TurboEditFrequency.requires_glonass_fdma_channel(config.Phase1)
                or TurboEditFrequency.requires_glonass_fdma_channel(config.Phase2)
            )
            channel = None
            if requires_fdma:
                channel = CycleSlips._glonass_channel(
                    sat_id,
                    glonass_ephemerides_by_prn,
                )
                if channel is None:
                    glonass_cache[cache_key] = None
                    return None

            frequency_1 = TurboEditFrequency.frequency_hz(
                constellation,
                config.Phase1,
                channel,
            )
            frequency_2 = TurboEditFrequency.frequency_hz(
                constellation,
                config.Phase2,
                channel,
            )

        if (
            frequency_1 is None
            or frequency_2 is None
            or frequency_1 <= 0.0
            or frequency_2 <= 0.0
            or frequency_1 == frequency_2
        ):
            pair = None
        else:
            pair = (frequency_1, frequency_2)

        if constellation == "R":
            glonass_cache[(sat_id, config.Phase1, config.Phase2)] = pair

        return pair

    @staticmethod
    def _observations_within_gross_error_bounds(
        constellation: str,
        code_1_m: float,
        code_2_m: float,
        phase_1_cycles: float,
        phase_2_cycles: float,
    ) -> bool:
        bounds = Multipath._GROSS_ERROR_BOUNDS.get(constellation)
        if bounds is None:
            return True

        code_bounds, phase_bounds = bounds
        code_min, code_max = code_bounds
        phase_min, phase_max = phase_bounds
        return (
            math.isfinite(code_1_m)
            and math.isfinite(code_2_m)
            and math.isfinite(phase_1_cycles)
            and math.isfinite(phase_2_cycles)
            and code_min <= code_1_m <= code_max
            and code_min <= code_2_m <= code_max
            and (phase_1_cycles < 0 or phase_min <= phase_1_cycles <= phase_max)
            and (phase_2_cycles < 0 or phase_min <= phase_2_cycles <= phase_max)
        )

    @staticmethod
    def _raw_multipath(
        code_1_m: float,
        code_2_m: float,
        phase_1_cycles: float,
        phase_2_cycles: float,
        frequency_1_hz: float,
        frequency_2_hz: float,
    ) -> tuple[float, float] | None:
        alpha = (frequency_1_hz / frequency_2_hz) ** 2
        denominator = alpha - 1.0
        if abs(denominator) < 1.0e-15:
            return None

        lambda_1 = SPEED_OF_LIGHT / frequency_1_hz
        lambda_2 = SPEED_OF_LIGHT / frequency_2_hz
        phase_1_m = phase_1_cycles * lambda_1
        phase_2_m = phase_2_cycles * lambda_2

        mp_1 = (
            code_1_m
            - ((alpha + 1.0) / denominator) * phase_1_m
            + (2.0 / denominator) * phase_2_m
        )
        mp_2 = (
            code_2_m
            + ((alpha + 1.0) / denominator) * phase_2_m
            - ((2.0 * alpha) / denominator) * phase_1_m
        )

        if not math.isfinite(mp_1) or not math.isfinite(mp_2):
            return None
        return mp_1, mp_2

    @staticmethod
    def _remove_arc_bias(
        raw_by_arc: dict[tuple[str, str, int], list[_RawMultipathPoint]],
    ) -> tuple[MultipathEpochValue, ...]:
        unbiased: list[MultipathEpochValue] = []

        for (constellation, sat_id, arc_index), points in raw_by_arc.items():
            if not points:
                continue

            mean_mp_1 = sum(point.MP1M for point in points) / len(points)
            mean_mp_2 = sum(point.MP2M for point in points) / len(points)

            for point in points:
                unbiased.append(
                    MultipathEpochValue(
                        Constellation=constellation,
                        SatId=sat_id,
                        Epoch=point.Epoch,
                        EpochIndex=point.EpochIndex,
                        ArcIndex=arc_index,
                        MP1Cm=(point.MP1M - mean_mp_1) * 100.0,
                        MP2Cm=(point.MP2M - mean_mp_2) * 100.0,
                        Elevation=point.Elevation,
                    )
                )

        return tuple(
            sorted(
                unbiased,
                key=lambda value: (
                    value.Epoch,
                    value.Constellation,
                    value.SatId,
                    value.ArcIndex,
                ),
            )
        )

    @staticmethod
    def _series_by_satellite(
        values: tuple[MultipathEpochValue, ...],
    ) -> dict[tuple[str, str], _MultipathSeries]:
        """Compute one RMS per satellite/frequency from all unbiased clean arcs.

        The individual arcs have already been independently de-biased. Merge
        their retained samples without MAD rejection or per-arc RMS averaging.
        """
        by_satellite: dict[
            tuple[str, str], list[MultipathEpochValue]
        ] = {}
        for value in values:
            by_satellite.setdefault(
                (value.Constellation, value.SatId), []
            ).append(value)

        series_by_satellite: dict[tuple[str, str], _MultipathSeries] = {}
        for key, satellite_values in by_satellite.items():
            ordered_values = tuple(
                sorted(
                    satellite_values,
                    key=lambda value: (
                        value.Epoch,
                        value.EpochIndex,
                        value.ArcIndex,
                    ),
                )
            )
            merged_rms_mp1 = math.sqrt(
                sum(value.MP1Cm * value.MP1Cm for value in ordered_values)
                / len(ordered_values)
            )
            merged_rms_mp2 = math.sqrt(
                sum(value.MP2Cm * value.MP2Cm for value in ordered_values)
                / len(ordered_values)
            )

            series_by_satellite[key] = _MultipathSeries(
                MP1Values=ordered_values,
                MP2Values=ordered_values,
                MP1MergedRms=merged_rms_mp1,
                MP2MergedRms=merged_rms_mp2,
            )

        return series_by_satellite

    @staticmethod
    def _build_report(
        file_path: str,
        receiver: str,
        antenna: str,
        cutoff_input: int | None,
        selected_systems: list[str],
        series_by_satellite: dict[
            tuple[str, str], _MultipathSeries
        ],
        rinex_span: tuple[datetime, datetime] | None = None,
    ) -> str:
        lines = [
            "File Name: " + Path(file_path).name,
            "REC: " + receiver,
            "ANT: " + antenna,
            "Unit: cm",
            "_AV : indicates average value",
            "The elevation angle is given in degrees, using parentheses",
            (
                "Cut-off: Not applied"
                if cutoff_input is None
                else f"Cut-off: {cutoff_input} degree"
            ),
        ]
        if rinex_span is not None:
            # First and last observation epochs of the RINEX; the plots use
            # them as the X-axis limits.
            lines.append("RINEX start: " + rinex_span[0].isoformat(sep=" "))
            lines.append("RINEX end: " + rinex_span[1].isoformat(sep=" "))

        selected_set = set(selected_systems)
        for constellation in Multipath._REPORT_ORDER:
            if constellation not in selected_set:
                continue

            report_code = Multipath._REPORT_CODES[constellation]
            lines.append(f"+++{report_code}+++")

            satellite_keys = sorted(
                key
                for key in series_by_satellite
                if key[0] == constellation
            )

            mp1_values = sorted(
                (
                    value
                    for key in satellite_keys
                    for value in series_by_satellite[key].MP1Values
                ),
                key=lambda value: (value.Epoch, value.SatId),
            )
            mp2_values = sorted(
                (
                    value
                    for key in satellite_keys
                    for value in series_by_satellite[key].MP2Values
                ),
                key=lambda value: (value.Epoch, value.SatId),
            )

            for value in mp1_values:
                sat_id = Multipath._report_satellite_id(
                    constellation,
                    value.SatId,
                )
                elevation_text = (
                    "(N/A)"
                    if value.Elevation is None
                    else f"({value.Elevation:.1f})"
                )
                lines.append(
                    f"MP1_{sat_id} {Multipath._format_epoch(value.Epoch)} "
                    f"{value.MP1Cm:.1f} {elevation_text}"
                )

            for value in mp2_values:
                sat_id = Multipath._report_satellite_id(
                    constellation,
                    value.SatId,
                )
                elevation_text = (
                    "(N/A)"
                    if value.Elevation is None
                    else f"({value.Elevation:.1f})"
                )
                lines.append(
                    f"MP2_{sat_id} {Multipath._format_epoch(value.Epoch)} "
                    f"{value.MP2Cm:.1f} {elevation_text}"
                )

            # Whole-RINEX per-satellite averages of all unbiased MP values.
            for key in satellite_keys:
                _, sat_id = key
                series = series_by_satellite[key]
                report_sat_id = Multipath._report_satellite_id(
                    constellation,
                    sat_id,
                )
                if series.MP1Values:
                    average_mp_1 = (
                        sum(value.MP1Cm for value in series.MP1Values)
                        / len(series.MP1Values)
                    )
                    lines.append(
                        f"MP1_{report_sat_id}_AV {average_mp_1:.1f}"
                    )
                if series.MP2Values:
                    average_mp_2 = (
                        sum(value.MP2Cm for value in series.MP2Values)
                        / len(series.MP2Values)
                    )
                    lines.append(
                        f"MP2_{report_sat_id}_AV {average_mp_2:.1f}"
                    )

            lines.append(f"---{report_code}---")

        return "\n".join(lines) + "\n"

    @staticmethod
    def _build_summary_report(
        file_path: str,
        receiver: str,
        antenna: str,
        cutoff_input: int | None,
        selected_systems: list[str],
        series_by_satellite: dict[
            tuple[str, str], _MultipathSeries
        ],
    ) -> str:
        """Build per-satellite summaries from cycle-slip-free arcs.

        All independently de-biased cycle-slip-free arcs are merged per
        satellite. The reported MP1/MP2 RMSE is calculated once over all
        merged unbiased samples, without MAD outlier rejection.
        """
        lines = [
            "File Name: " + Path(file_path).name,
            "REC: " + receiver,
            "ANT: " + antenna,
            "Unit: cm",
            "_RMSE : indicates the root-mean-square error",
            (
                "Cut-off: Not applied"
                if cutoff_input is None
                else f"Cut-off: {cutoff_input} degree"
            ),
        ]

        selected_set = set(selected_systems)
        for constellation in Multipath._REPORT_ORDER:
            if constellation not in selected_set:
                continue

            report_code = Multipath._REPORT_CODES[constellation]
            lines.append(f"+++{report_code}+++")

            satellite_keys = sorted(
                key
                for key in series_by_satellite
                if key[0] == constellation
            )

            for key in satellite_keys:
                _, sat_id = key
                series = series_by_satellite[key]
                report_sat_id = Multipath._report_satellite_id(
                    constellation,
                    sat_id,
                )
                if series.MP1MergedRms is not None:
                    lines.append(
                        f"MP1_{report_sat_id}_RMSE {series.MP1MergedRms:.1f}"
                    )
                if series.MP2MergedRms is not None:
                    lines.append(
                        f"MP2_{report_sat_id}_RMSE {series.MP2MergedRms:.1f}"
                    )

            lines.append(f"---{report_code}---")

        return "\n".join(lines) + "\n"

    @staticmethod
    def ProcessFile(
        file_path: str,
        cancel_event,
        configs: dict[str, TurboEditConfig],
        selected_systems: list[str],
        cutoff_input: int | None,
        date_ranges,
        arcs: dict[tuple[str, str], list[CycleSlipFreeArc]],
        antex_prns: frozenset[str] | None = None,
        *,
        progress=None,
        progress_start: int = 0,
    ) -> MultipathFileResult:
        """Compute and write unbiased MP1/MP2 for one RINEX file.

        ``progress`` optionally receives percentages from ``progress_start``
        up to 99: the epoch scan takes three quarters of that band, and the
        arc/bias processing and report writing the rest.
        """
        CycleSlips._throw_if_canceled(cancel_event)

        (
            rinex_lines,
            start_index,
            header_obs_types,
            receiver_position,
        ) = CycleSlips._read_file_and_header(file_path, cancel_event)
        scan_end = progress_start + (98 - progress_start) * 3 // 4
        scan = CycleSlips._percent_reporter(
            progress, len(rinex_lines) - start_index, progress_start, scan_end,
        )

        receiver, antenna = Multipath._header_metadata(rinex_lines)
        prepared = Multipath._prepare_observation_indices(
            configs,
            selected_systems,
            header_obs_types,
        )
        arc_lookup = Multipath._build_arc_lookup(arcs)

        active_date_ranges = CycleSlips._active_date_ranges(date_ranges)
        date_range_index = (
            None
            if active_date_ranges is None
            else atxProcessor.BuildRangeIndex(active_date_ranges)
        )

        (
            ephemerides_by_prn,
            glonass_ephemerides_by_prn,
        ) = CycleSlips._load_navigation_for_cutoff(
            file_path,
            rinex_lines,
            start_index,
            cancel_event,
        )
        ephemeris_search_by_prn = CycleSlips._build_ephemeris_search_indices(
            ephemerides_by_prn
        )
        glonass_search_by_prn = CycleSlips._build_ephemeris_search_indices(
            glonass_ephemerides_by_prn
        )

        glonass_frequency_cache: dict[
            tuple[str, str, str], tuple[float, float] | None
        ] = {}
        raw_by_arc: dict[
            tuple[str, str, int], list[_RawMultipathPoint]
        ] = {}
        required_obs_valid_epochs: dict[
            tuple[str, str], set[int]
        ] = {}

        epoch_index = -1
        normal_epochs: list[datetime] = []
        index = start_index
        while index < len(rinex_lines):
            CycleSlips._throw_if_canceled(cancel_event)
            line = rinex_lines[index]

            if not line.startswith(">"):
                index += 1
                continue

            special_record_count = get_special_event_record_count(line)
            if special_record_count is not None:
                index += special_record_count + 1
                continue

            epoch_info = RinexUtils.ParseVisibilityEpoch(line)
            if epoch_info is None:
                index += 1
                continue

            if scan is not None:
                scan(index - start_index)
            epoch_index += 1
            epoch = epoch_info.EpochDate
            normal_epochs.append(epoch)
            first_satellite_index = index + 1
            after_epoch_index = first_satellite_index + epoch_info.SatelliteCount

            for satellite_index in range(
                first_satellite_index,
                min(after_epoch_index, len(rinex_lines)),
            ):
                CycleSlips._throw_if_canceled(cancel_event)
                data_line = rinex_lines[satellite_index]
                if not CycleSlips._valid_satellite_line(data_line):
                    continue

                sat_id = CycleSlips._normalize_satellite_id(data_line[0:3])
                if sat_id is None:
                    continue
                if antex_prns is not None and sat_id not in antex_prns:
                    continue

                (
                    constellation,
                    beidou_block,
                ) = CycleSlips._resolve_constellation_group_and_block(
                    sat_id,
                    epoch,
                    date_range_index,
                )
                key = (constellation, sat_id)

                prepared_config = prepared.get(constellation)
                if prepared_config is None:
                    continue
                config, required_indices = prepared_config

                values = CycleSlips._extract_turboedit_observations(
                    data_line,
                    required_indices,
                )
                if values is None:
                    # Do not mark this epoch as continuity-valid.  If this
                    # satellite later reacquires all four configured
                    # observations, the Multipath-only refinement below will
                    # begin a new ambiguity arc.
                    continue

                code_1 = values[config.Code1]
                code_2 = values[config.Code2]
                phase_1 = values[config.Phase1]
                phase_2 = values[config.Phase2]

                # These four observations are present, so preserve ambiguity
                # continuity even when this epoch is discarded below only
                # because one value fails the gross-error range check.
                required_obs_valid_epochs.setdefault(key, set()).add(
                    epoch_index
                )

                if not Multipath._observations_within_gross_error_bounds(
                    constellation,
                    code_1,
                    code_2,
                    phase_1,
                    phase_2,
                ):
                    continue

                frequency_pair = Multipath._frequency_pair(
                    constellation,
                    sat_id,
                    config,
                    glonass_ephemerides_by_prn,
                    glonass_frequency_cache,
                )
                if frequency_pair is None:
                    continue

                frequency_1, frequency_2 = frequency_pair
                raw_mp = Multipath._raw_multipath(
                    code_1,
                    code_2,
                    phase_1,
                    phase_2,
                    frequency_1,
                    frequency_2,
                )
                if raw_mp is None:
                    continue

                epoch_to_arc = arc_lookup.get(key)
                if epoch_to_arc is None:
                    continue

                arc_index = epoch_to_arc.get(epoch_index)
                if arc_index is None:
                    continue

                mp_1, mp_2 = raw_mp
                elevation = CycleSlips._satellite_elevation(
                    sat_id,
                    epoch,
                    receiver_position,
                    ephemerides_by_prn,
                    glonass_ephemerides_by_prn,
                    beidou_block,
                    ephemeris_search_by_prn,
                    glonass_search_by_prn,
                )
                raw_by_arc.setdefault(
                    (constellation, sat_id, arc_index),
                    [],
                ).append(
                    _RawMultipathPoint(
                        Epoch=epoch,
                        EpochIndex=epoch_index,
                        MP1M=mp_1,
                        MP2M=mp_2,
                        Elevation=elevation,
                    )
                )

            index = after_epoch_index

        if scan is not None:
            scan(len(rinex_lines) - start_index)

        # Refine the detector-provided arcs only for Multipath.  A loss of any
        # configured code/phase observation, or a missing whole nominal RINEX
        # epoch, closes the current ambiguity arc.  Reacquisition therefore
        # begins a new arc even when the interruption is shorter than
        # TurboEdit's 600 s long-gap criterion.
        nominal_interval_seconds = CycleSlips._median_epoch_interval(
            normal_epochs
        )
        raw_by_arc = Multipath._split_raw_arcs_on_observation_interruptions(
            raw_by_arc,
            required_obs_valid_epochs,
            nominal_interval_seconds,
        )

        unbiased_values = Multipath._remove_arc_bias(raw_by_arc)
        CycleSlips._throw_if_canceled(cancel_event)
        if progress is not None:
            # Building the epoch-wise report takes most of the remaining time.
            progress(scan_end + (98 - scan_end) // 4)

        series_by_satellite = Multipath._series_by_satellite(
            unbiased_values
        )

        epoch_wise_report = Multipath._build_report(
            file_path,
            receiver,
            antenna,
            cutoff_input,
            selected_systems,
            series_by_satellite,
            (
                (min(normal_epochs), max(normal_epochs))
                if normal_epochs
                else None
            ),
        )
        summary_report = Multipath._build_summary_report(
            file_path,
            receiver,
            antenna,
            cutoff_input,
            selected_systems,
            series_by_satellite,
        )
        if progress is not None:
            progress(98)

        input_path = Path(file_path)
        output_dir = input_path.parent / "Multipath_Output"
        output_dir.mkdir(parents=True, exist_ok=True)

        epoch_wise_output_path = output_dir / input_path.with_suffix(
            ".epoch_wise_multipath.txt"
        ).name
        summary_output_path = output_dir / input_path.with_suffix(
            ".summary_multipath.txt"
        ).name

        epoch_wise_output_path.write_text(
            epoch_wise_report,
            encoding="utf-8-sig",
        )
        summary_output_path.write_text(
            summary_report,
            encoding="utf-8-sig",
        )
        if progress is not None:
            progress(99)

        return MultipathFileResult(
            FilePath=file_path,
            OutputPath=str(epoch_wise_output_path),
            Values=unbiased_values,
            SummaryOutputPath=str(summary_output_path),
            RawOutputPath="",
        )
