class FrequencyData:
    frequencies: dict[str, list[str]] = {}

    @classmethod
    def Frequencies(cls) -> dict[str, list[str]]:
        return cls.frequencies

    @classmethod
    def SetFrequencies(
        cls,
        newFrequencies: dict[str, list[str]],
    ) -> None:
        cls.frequencies = dict(newFrequencies)

    @classmethod
    def Clear(cls) -> None:
        cls.frequencies.clear()

    @classmethod
    def Get(
        cls,
        constellation: str,
    ) -> list[str]:
        freqs = cls.frequencies.get(constellation)

        if freqs is not None:
            return list(freqs)

        return []

    @classmethod
    def GetAllFrequencies(
        cls,
    ) -> dict[str, list[str]]:
        return {
            entry: list(values)
            for entry, values in cls.frequencies.items()
        }
