import math


class readHeader:
    @staticmethod
    def getObservationTypes(
        dataLines: list[str],
    ) -> dict[str, list[str]]:
        constellationFrequencies: dict[str, list[str]] = {}

        i = 0

        while i < len(dataLines):
            constellationId = dataLines[i][0:1]
            frequencyCount = int(dataLines[i][1:6])
            linesToProcess = math.ceil(frequencyCount / 13)

            if constellationId == "C":
                beidouObsTypes: list[str] = []
                startOffset = 6

                for line in range(linesToProcess):
                    remaining = frequencyCount - line * 13
                    numberToRead = min(13, remaining)

                    for offset in range(
                        startOffset,
                        startOffset + 4 * numberToRead,
                        4,
                    ):
                        obsType = (
                            dataLines[i + line][offset : offset + 4]
                            .strip()
                        )

                        if (
                            obsType
                            and obsType not in beidouObsTypes
                        ):
                            beidouObsTypes.append(obsType)

                c2List: list[str] = []
                c3List: list[str] = []

                for obs in beidouObsTypes:
                    c2List.append("C2_" + obs)
                    c3List.append("C3_" + obs)

                constellationFrequencies["C2"] = c2List
                constellationFrequencies["C3"] = c3List

            else:
                constellationFrequencies[
                    constellationId
                ] = []

                startOffset = 6

                for line in range(linesToProcess):
                    remaining = frequencyCount - line * 13
                    numberToRead = min(13, remaining)

                    for offset in range(
                        startOffset,
                        startOffset + 4 * numberToRead,
                        4,
                    ):
                        obsType = (
                            dataLines[i + line][offset : offset + 4]
                            .strip()
                        )

                        if obsType:
                            frequency = (
                                constellationId + "_" + obsType
                            )

                            if (
                                frequency
                                not in constellationFrequencies[
                                    constellationId
                                ]
                            ):
                                constellationFrequencies[
                                    constellationId
                                ].append(frequency)

            i += linesToProcess

        return constellationFrequencies
