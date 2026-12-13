import re


class FrequencyUtils:
    @staticmethod
    def ObservationGroups(values):
        """Split ordered alternatives once; keep empty alternatives for validation."""
        text = " ".join(values).strip()
        if not text:
            return []
        return [part.split() for part in re.split(r";|\bor\b", text, flags=re.IGNORECASE)]

    @staticmethod
    def ResolveForHeader(frequencies, header, systems=None, *, require_available=False):
        """Resolve whole groups per file without changing the stored configuration."""
        resolved = {}
        for system in (frequencies if systems is None else systems):
            if system not in frequencies:
                continue
            groups = FrequencyUtils.ObservationGroups(frequencies[system])
            if not groups:
                resolved[system] = []
                continue
            if any(not group or any(not re.fullmatch(r"[CLDS]\d[A-Z]", obs)
                                    for obs in group) for group in groups):
                raise ValueError(f"{system}: each alternative must contain three-character "
                                 "observation codes; empty alternatives are not allowed.")
            available = set(header.get(system, ()))
            selected = next((group for group in groups
                             if all(system + "_" + obs in available for obs in group)), None)
            if selected is None:
                if require_available or len(groups) > 1:
                    missing = [", ".join(obs for obs in group
                                         if system + "_" + obs not in available)
                               for group in groups]
                    raise ValueError(system + ": " + " or ".join(missing))
                selected = groups[0]
            resolved[system] = list(selected)
        return resolved

    SYSTEM_ALIASES = {"GPS": "G", "GLONASS": "R", "GALILEO": "E", "BDS-2": "C2",
                      "BDS-3": "C3", "QZSS": "J", "IRNSS": "I", "NAVIC": "I"}
    KNOWN_SYSTEMS = frozenset({"G", "R", "E", "C", "C2", "C3", "J", "I"})

    @staticmethod
    def ConfigEntry(line):
        """Accept the existing system IDs and their GUI constellation names.

        ``SYS:codes`` lines are read as written. The colon-free form
        ``SYS codes`` is accepted only when ``SYS`` is a known system ID or
        constellation name, so stray text such as ``INVALID LINE`` is ignored.
        """
        text = line.strip()
        parts = re.split(r"\s*:\s*|\s+", text, maxsplit=1)
        if len(parts) != 2:
            return None
        name = parts[0].upper()
        system = FrequencyUtils.SYSTEM_ALIASES.get(name, name)
        has_colon = re.match(r"[^\s:]+\s*:", text) is not None
        if not has_colon and system not in FrequencyUtils.KNOWN_SYSTEMS:
            return None
        return system, parts[1].split()

    @staticmethod
    def LoadFrequenciesFromFile(filePath: str) -> dict[str, list[str]]:
        with open(filePath, "r", encoding="utf-8-sig") as file:
            lines = file.read().splitlines()
        freqMap = {}
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            entry = FrequencyUtils.ConfigEntry(line)
            if entry is not None:
                system, values = entry
                if values:
                    freqMap[system] = values
        return freqMap
