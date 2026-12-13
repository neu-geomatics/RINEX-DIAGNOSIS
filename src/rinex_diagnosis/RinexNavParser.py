import math
from datetime import datetime
from enum import Enum


class Constellation(Enum):
    Gps = 1
    Galileo = 2
    Bds = 3
    Qzss = 4
    Irnss = 5


class RinexNavParser:
    class Ephemeris:
        def __init__(self) -> None:
            self.PRN = ""
            self.Epoch = datetime.min
            self.ClockBias = 0.0
            self.ClockDrift = 0.0
            self.ClockDriftRate = 0.0
            self.IODE = 0.0
            self.Crs = 0.0
            self.DeltaN = 0.0
            self.M0 = 0.0
            self.Cuc = 0.0
            self.Eccentricity = 0.0
            self.Cus = 0.0
            self.SqrtA = 0.0
            self.Toe = 0.0
            self.Cic = 0.0
            self.Omega0 = 0.0
            self.Cis = 0.0
            self.I0 = 0.0
            self.Crc = 0.0
            self.Omega = 0.0
            self.OmegaDot = 0.0
            self.IDot = 0.0
            self.L2Codes = 0.0
            self.GPSWeek = 0.0
            self.L2PFlag = 0.0
            self.SVAccuracy = 0.0
            self.SVHealth = 0.0
            self.TGD = 0.0
            self.IODC = 0.0
            self.TransmissionTime = 0.0
            self.FitInterval = 0.0

    class GlonassEphemeris:
        def __init__(self) -> None:
            self.PRN = ""
            self.Epoch = datetime.min
            self.X = 0.0
            self.Vx = 0.0
            self.Ax = 0.0
            self.Y = 0.0
            self.Vy = 0.0
            self.Ay = 0.0
            self.Z = 0.0
            self.Vz = 0.0
            self.Az = 0.0
            self.TauN = 0.0
            self.GammaN = 0.0
            self.FrequencyNumber: int | None = None
            self.AgeOfOperation = 0
            self.Health = 0

    @staticmethod
    def GetBeiDouOrbitTypeFromBlock(
        beidouBlock: str | None,
    ) -> str | None:
        if beidouBlock is None:
            return None

        block = beidouBlock.upper()

        marker = "BEIDOU-2"
        markerIndex = block.find(marker)

        if markerIndex >= 0:
            orbitCode = block[
                markerIndex + len(marker) :
            ]

            if orbitCode.startswith("G"):
                return "GEO"
            if orbitCode.startswith("I"):
                return "IGSO"
            if orbitCode.startswith("M"):
                return "MEO"

            return None

        marker = "BEIDOU-3"
        markerIndex = block.find(marker)

        if markerIndex >= 0:
            orbitCode = block[
                markerIndex + len(marker) :
            ]

            if orbitCode.startswith("G"):
                return "GEO"
            if (
                orbitCode.startswith("I")
                or orbitCode.startswith("SI")
            ):
                return "IGSO"
            if (
                orbitCode.startswith("M")
                or orbitCode.startswith("SM")
            ):
                return "MEO"

        return None

    @staticmethod
    def LoadEphemerides(
        filePath: str,
    ) -> list["RinexNavParser.Ephemeris"]:
        ephList: list[
            RinexNavParser.Ephemeris
        ] = []

        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as reader:
            inHeader = True

            while True:
                rawLine = reader.readline()

                if rawLine == "":
                    break

                line = rawLine.rstrip("\r\n")

                if (
                    inHeader
                    and "END OF HEADER" in line
                ):
                    inHeader = False
                    continue

                if inHeader:
                    continue

                sysChar = line[0]

                if sysChar not in (
                    "G",
                    "E",
                    "C",
                    "J",
                    "I",
                ):
                    continue

                eph = RinexNavParser.Ephemeris()

                eph.PRN = line[0:3]
                y = int(line[4:8])
                m = int(line[9:11])
                d = int(line[12:14])
                h = int(line[15:17])
                minute = int(line[18:20])
                second = int(line[21:23])

                eph.Epoch = datetime(
                    y,
                    m,
                    d,
                    h,
                    minute,
                    second,
                )

                eph.ClockBias = (
                    RinexNavParser.SafeParseOrbitData(
                        line,
                        23,
                        19,
                    )
                )
                eph.ClockDrift = (
                    RinexNavParser.SafeParseOrbitData(
                        line,
                        42,
                        19,
                    )
                )
                eph.ClockDriftRate = (
                    RinexNavParser.SafeParseOrbitData(
                        line,
                        61,
                        19,
                    )
                )

                lines: list[str] = []

                for _ in range(7):
                    continuation = reader.readline()

                    if continuation == "":
                        lines.append("")
                    else:
                        lines.append(
                            continuation.rstrip(
                                "\r\n"
                            )
                        )

                eph.IODE = RinexNavParser.SafeParseOrbitData(lines[0], 4, 19)
                eph.Crs = RinexNavParser.SafeParseOrbitData(lines[0], 23, 19)
                eph.DeltaN = RinexNavParser.SafeParseOrbitData(lines[0], 42, 19)
                eph.M0 = RinexNavParser.SafeParseOrbitData(lines[0], 61, 19)

                eph.Cuc = RinexNavParser.SafeParseOrbitData(lines[1], 4, 19)
                eph.Eccentricity = RinexNavParser.SafeParseOrbitData(lines[1], 23, 19)
                eph.Cus = RinexNavParser.SafeParseOrbitData(lines[1], 42, 19)
                eph.SqrtA = RinexNavParser.SafeParseOrbitData(lines[1], 61, 19)

                eph.Toe = RinexNavParser.SafeParseOrbitData(lines[2], 4, 19)
                eph.Cic = RinexNavParser.SafeParseOrbitData(lines[2], 23, 19)
                eph.Omega0 = RinexNavParser.SafeParseOrbitData(lines[2], 42, 19)
                eph.Cis = RinexNavParser.SafeParseOrbitData(lines[2], 61, 19)

                eph.I0 = RinexNavParser.SafeParseOrbitData(lines[3], 4, 19)
                eph.Crc = RinexNavParser.SafeParseOrbitData(lines[3], 23, 19)
                eph.Omega = RinexNavParser.SafeParseOrbitData(lines[3], 42, 19)
                eph.OmegaDot = RinexNavParser.SafeParseOrbitData(lines[3], 61, 19)

                eph.IDot = RinexNavParser.SafeParseOrbitData(lines[4], 4, 19)
                eph.L2Codes = RinexNavParser.SafeParseOrbitData(lines[4], 23, 19)
                eph.GPSWeek = RinexNavParser.SafeParseOrbitData(lines[4], 42, 19)
                eph.L2PFlag = RinexNavParser.SafeParseOrbitData(lines[4], 61, 19)

                eph.SVAccuracy = RinexNavParser.SafeParseOrbitData(lines[5], 4, 19)
                eph.SVHealth = RinexNavParser.SafeParseOrbitData(lines[5], 23, 19)
                eph.TGD = RinexNavParser.SafeParseOrbitData(lines[5], 42, 19)
                eph.IODC = RinexNavParser.SafeParseOrbitData(lines[5], 61, 19)

                eph.TransmissionTime = RinexNavParser.SafeParseOrbitData(
                    lines[6],
                    4,
                    19,
                )
                eph.FitInterval = RinexNavParser.SafeParseOrbitData(
                    lines[6],
                    23,
                    19,
                )

                ephList.append(eph)

        return ephList

    @staticmethod
    def LoadGlonassEphemerides(
        filePath: str,
    ) -> list["RinexNavParser.GlonassEphemeris"]:
        glonassList: list[
            RinexNavParser.GlonassEphemeris
        ] = []

        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as reader:
            inHeader = True

            while True:
                rawLine = reader.readline()

                if rawLine == "":
                    break

                line = rawLine.rstrip("\r\n")

                if (
                    inHeader
                    and "END OF HEADER" in line
                ):
                    inHeader = False
                    continue

                if inHeader:
                    continue

                if len(line) < 3 or line[0] != "R":
                    continue

                eph = RinexNavParser.GlonassEphemeris()
                eph.PRN = line[0:3]

                y = int(line[4:8])
                m = int(line[9:11])
                d = int(line[12:14])
                h = int(line[15:17])
                minute = int(line[18:20])
                second = int(line[21:23])

                eph.Epoch = datetime(
                    y,
                    m,
                    d,
                    h,
                    minute,
                    second,
                )

                eph.TauN = RinexNavParser.SafeParseOrbitData(line, 23, 19)
                eph.GammaN = RinexNavParser.SafeParseOrbitData(line, 42, 19)

                lines: list[str] = []

                for _ in range(3):
                    continuation = reader.readline()

                    if continuation == "":
                        lines.append("")
                    else:
                        lines.append(
                            continuation.rstrip(
                                "\r\n"
                            )
                        )

                eph.X = RinexNavParser.SafeParseOrbitData(lines[0], 4, 19)
                eph.Vx = RinexNavParser.SafeParseOrbitData(lines[0], 23, 19)
                eph.Ax = RinexNavParser.SafeParseOrbitData(lines[0], 42, 19)
                eph.Health = int(
                    RinexNavParser.SafeParseOrbitData(lines[0], 61, 19)
                )

                eph.Y = RinexNavParser.SafeParseOrbitData(lines[1], 4, 19)
                eph.Vy = RinexNavParser.SafeParseOrbitData(lines[1], 23, 19)
                eph.Ay = RinexNavParser.SafeParseOrbitData(lines[1], 42, 19)

                eph.Z = RinexNavParser.SafeParseOrbitData(lines[2], 4, 19)
                eph.Vz = RinexNavParser.SafeParseOrbitData(lines[2], 23, 19)
                eph.Az = RinexNavParser.SafeParseOrbitData(lines[2], 42, 19)

                # RINEX GLONASS BROADCAST ORBIT - 2 stores the FDMA
                # frequency/channel number in the fourth 19-character field
                # of the Y-coordinate continuation record. Do not read this
                # value from BROADCAST ORBIT - 3, whose fourth field is the
                # age of operation. Channel 0 is valid, so a dedicated parser
                # is used to distinguish a real zero from an absent/invalid
                # field.
                eph.FrequencyNumber = (
                    RinexNavParser.ParseGlonassFrequencyNumber(lines[1])
                )
                eph.AgeOfOperation = int(
                    RinexNavParser.SafeParseOrbitData(lines[2], 61, 19)
                )

                glonassList.append(eph)

        return glonassList

    @staticmethod
    def ParseGlonassFrequencyNumber(line: str) -> int | None:
        """Read the GLONASS FDMA channel from BROADCAST ORBIT - 2.

        The RINEX field is an integer-valued number. Modern RINEX allows
        channels from -7 through +13, while older interface documents used
        the narrower -7 through +6 range. Returning None is important because
        channel 0 is a real GLONASS channel and must not be confused with a
        parse failure.
        """
        if len(line) <= 61:
            return None

        raw = line[61:80].strip().replace("D", "E").replace("d", "e")
        if raw == "":
            return None

        try:
            value = float(raw)
        except ValueError:
            return None

        if not math.isfinite(value):
            return None

        channel = int(round(value))
        if abs(value - channel) > 1.0e-6:
            return None
        if channel < -7 or channel > 13:
            return None

        return channel

    @staticmethod
    def SafeParseOrbitData(
        line: str,
        startIndex: int,
        length: int,
    ) -> float:
        if len(line) <= startIndex:
            return 0.0

        if len(line) < startIndex + length:
            sub = line[startIndex:].strip()
        else:
            sub = line[
                startIndex : startIndex + length
            ].strip()

        try:
            return float(sub)
        except ValueError:
            return 0.0

    @staticmethod
    def FindClosestEphemeris(
        ephs: list["RinexNavParser.Ephemeris"],
        prn: str,
        dt: datetime,
    ) -> "RinexNavParser.Ephemeris | None":
        candidates = [
            eph
            for eph in ephs
            if eph.PRN == prn
        ]

        if not candidates:
            return None

        candidates.sort(
            key=lambda eph: abs(
                (eph.Epoch - dt).total_seconds()
            )
        )

        return candidates[0]

    @staticmethod
    def ComputeECEF(
        eph: "RinexNavParser.Ephemeris",
        time: datetime,
        beidouBlock: str | None = None,
    ) -> tuple[float, float, float]:
        prefix = eph.PRN[0]

        if prefix == "G":
            sys = Constellation.Gps
        elif prefix == "E":
            sys = Constellation.Galileo
        elif prefix == "C":
            sys = Constellation.Bds
        elif prefix == "J":
            sys = Constellation.Qzss
        elif prefix == "I":
            sys = Constellation.Irnss
        else:
            sys = Constellation.Gps

        isBdsGeo = False

        if sys == Constellation.Bds:
            beidouOrbitType = (
                RinexNavParser
                .GetBeiDouOrbitTypeFromBlock(
                    beidouBlock
                )
            )

            if beidouOrbitType is None:
                raise ValueError(
                    "BeiDou ANTEX block/orbit type "
                    "is unavailable for orbital propagation."
                )

            isBdsGeo = (
                beidouOrbitType == "GEO"
            )

        if sys in (
            Constellation.Galileo,
            Constellation.Bds,
        ):
            GM = 3.986004418e14
        else:
            GM = 3.986005e14

        toe = eph.Toe

        if sys == Constellation.Bds:
            toe += 14.0

        A = eph.SqrtA * eph.SqrtA
        n0 = math.sqrt(GM / (A * A * A))
        n = n0 + eph.DeltaN

        tkold = (time - eph.Epoch).total_seconds()  # noqa: F841

        gpsSeconds = RinexNavParser.GetGpsSecondsOfWeek(time)
        tk = gpsSeconds - toe

        M = eph.M0 + n * tk

        E = M
        delta = 1.0
        iteration = 0

        while abs(delta) > 1e-9:
            iteration += 1

            if iteration > 50:
                raise RuntimeError(
                    "Kepler iteration failed"
                )

            Eold = E
            E = M + eph.Eccentricity * math.sin(Eold)
            delta = E - Eold

        v = math.atan2(
            math.sqrt(
                1
                - eph.Eccentricity
                * eph.Eccentricity
            )
            * math.sin(E),
            math.cos(E)
            - eph.Eccentricity,
        )

        phi = v + eph.Omega

        du = (
            eph.Cus * math.sin(2 * phi)
            + eph.Cuc * math.cos(2 * phi)
        )
        dr = (
            eph.Crs * math.sin(2 * phi)
            + eph.Crc * math.cos(2 * phi)
        )
        di = (
            eph.Cis * math.sin(2 * phi)
            + eph.Cic * math.cos(2 * phi)
        )

        u = phi + du
        r = A * (
            1
            - eph.Eccentricity
            * math.cos(E)
        ) + dr
        i = eph.I0 + di + eph.IDot * tk

        if (
            sys == Constellation.Bds
            and isBdsGeo
        ):
            Omega = (
                eph.Omega0
                + eph.OmegaDot * tk
                - RinexNavParser.OmegaE_dot
                * (toe - 14)
            )

        elif (
            sys == Constellation.Bds
            and not isBdsGeo
        ):
            Omega = (
                eph.Omega0
                + (
                    eph.OmegaDot
                    - RinexNavParser.OmegaE_dot
                )
                * tk
                - RinexNavParser.OmegaE_dot
                * (toe - 14)
            )

        else:
            Omega = (
                eph.Omega0
                + (
                    eph.OmegaDot
                    - RinexNavParser.OmegaE_dot
                )
                * tk
                - RinexNavParser.OmegaE_dot
                * toe
            )

        x1 = r * math.cos(u)
        y1 = r * math.sin(u)

        if (
            sys == Constellation.Bds
            and isBdsGeo
        ):
            x_inertial = (
                x1 * math.cos(Omega)
                - y1
                * math.cos(i)
                * math.sin(Omega)
            )

            y_inertial = (
                x1 * math.sin(Omega)
                + y1
                * math.cos(i)
                * math.cos(Omega)
            )

            z_inertial = y1 * math.sin(i)

            rotation = (
                RinexNavParser.OmegaE_dot
                * tk
            )
            inclination = -5 * math.pi / 180

            sv_x = (
                x_inertial * math.cos(rotation)
                + y_inertial
                * math.sin(rotation)
                * math.cos(inclination)
                + z_inertial
                * math.sin(rotation)
                * math.sin(inclination)
            )

            sv_y = (
                x_inertial
                * -math.sin(rotation)
                + y_inertial
                * math.cos(rotation)
                * math.cos(inclination)
                + z_inertial
                * math.cos(rotation)
                * math.sin(inclination)
            )

            sv_z = (
                y_inertial
                * -math.sin(inclination)
                + z_inertial
                * math.cos(inclination)
            )

        else:
            sv_x = (
                x1 * math.cos(Omega)
                - y1
                * math.cos(i)
                * math.sin(Omega)
            )

            sv_y = (
                x1 * math.sin(Omega)
                + y1
                * math.cos(i)
                * math.cos(Omega)
            )

            sv_z = y1 * math.sin(i)

        return (
            sv_x / 1000,
            sv_y / 1000,
            sv_z / 1000,
        )

    @staticmethod
    def ComputeRECEF(
        eph: "RinexNavParser.GlonassEphemeris",
        targetTime: datetime,
    ) -> tuple[float, float, float]:
        we = 0.7292115e-4
        ae = 6378.136
        J2 = 1.0826257e-3
        mu = 398600.44

        w10 = eph.X
        w20 = eph.Y
        w30 = eph.Z
        w40 = eph.Vx
        w50 = eph.Vy
        w60 = eph.Vz
        ax = eph.Ax
        ay = eph.Ay
        az = eph.Az

        gpsEpoch = datetime(
            1980,
            1,
            6,
            0,
            0,
            0,
        )

        toe = (
            eph.Epoch - gpsEpoch
        ).total_seconds()
        t = (
            targetTime - gpsEpoch
        ).total_seconds()
        h = t - (toe + 18)

        r = math.sqrt(
            w10 * w10
            + w20 * w20
            + w30 * w30
        )

        k11 = h * w40
        k12 = h * w50
        k13 = h * w60

        k14 = h * (
            (-mu / math.pow(r, 3)) * w10
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * w10
                * (
                    1
                    - 5
                    * w30
                    * w30
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * w10
            + 2 * we * w50
            + ax
        )

        k15 = h * (
            (-mu / math.pow(r, 3)) * w20
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * w20
                * (
                    1
                    - 5
                    * w30
                    * w30
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * w20
            - 2 * we * w40
            + ay
        )

        k16 = h * (
            (-mu / math.pow(r, 3)) * w30
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * w30
                * (
                    3
                    - 5
                    * w30
                    * w30
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + az
        )

        k21 = h * (w40 + k14 / 2)
        k22 = h * (w50 + k15 / 2)
        k23 = h * (w60 + k16 / 2)

        k24 = h * (
            (-mu / math.pow(r, 3))
            * (w10 + k11 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w10 + k11 / 2)
                * (
                    1
                    - 5
                    * math.pow(
                        w30 + k13 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * (w10 + k11 / 2)
            + 2 * we * (w50 + k15 / 2)
            + ax
        )

        k25 = h * (
            (-mu / math.pow(r, 3))
            * (w20 + k12 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w20 + k12 / 2)
                * (
                    1
                    - 5
                    * math.pow(
                        w30 + k13 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * (w20 + k12 / 2)
            - 2 * we * (w40 + k14 / 2)
            + ay
        )

        k26 = h * (
            (-mu / math.pow(r, 3))
            * (w30 + k13 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w30 + k13 / 2)
                * (
                    3
                    - 5
                    * math.pow(
                        w30 + k13 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + az
        )

        k31 = h * (w40 + k24 / 2)
        k32 = h * (w50 + k25 / 2)
        k33 = h * (w60 + k26 / 2)

        k34 = h * (
            (-mu / math.pow(r, 3))
            * (w10 + k21 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w10 + k21 / 2)
                * (
                    1
                    - 5
                    * math.pow(
                        w30 + k23 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * (w10 + k21 / 2)
            + 2 * we * (w50 + k25 / 2)
            + ax
        )

        k35 = h * (
            (-mu / math.pow(r, 3))
            * (w20 + k22 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w20 + k22 / 2)
                * (
                    1
                    - 5
                    * math.pow(
                        w30 + k23 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + we * we * (w20 + k22 / 2)
            - 2 * we * (w40 + k24 / 2)
            + ay
        )

        k36 = h * (
            (-mu / math.pow(r, 3))
            * (w30 + k23 / 2)
            - (
                1.5
                * J2
                * mu
                * ae
                * ae
                * (w30 + k23 / 2)
                * (
                    3
                    - 5
                    * math.pow(
                        w30 + k23 / 2,
                        2,
                    )
                    / (r * r)
                )
                / math.pow(r, 5)
            )
            + az
        )

        k41 = h * (w40 + k34)
        k42 = h * (w50 + k35)
        k43 = h * (w60 + k36)

        x = w10 + (1.0 / 6.0) * (
            k11
            + 2 * k21
            + 2 * k31
            + k41
        )

        y = w20 + (1.0 / 6.0) * (
            k12
            + 2 * k22
            + 2 * k32
            + k42
        )

        z = w30 + (1.0 / 6.0) * (
            k13
            + 2 * k23
            + 2 * k33
            + k43
        )

        return x, y, z

    OmegaE_dot = 7.2921151467e-5

    @staticmethod
    def GetGpsSecondsOfWeek(
        dateTime: datetime,
    ) -> float:
        JD_GPS = 2444244.5
        SECONDS_PER_WEEK = 604800.0

        year = dateTime.year
        month = dateTime.month
        day = dateTime.day
        hour = dateTime.hour
        minute = dateTime.minute
        second = (
            dateTime.second
            + dateTime.microsecond
            // 1000
            / 1000.0
        )

        if month <= 2:
            year -= 1
            month += 12

        JD = (
            math.floor(365.25 * year)
            + math.floor(
                30.6001 * (month + 1)
            )
            + day
            + (
                hour
                + minute / 60.0
                + second / 3600.0
            )
            / 24.0
            + 1720981.5
        )

        nDays = JD - JD_GPS
        gpsWeek = math.floor(
            nDays / 7.0
        )

        unrounded = (
            (
                (JD - JD_GPS) / 7.0
                - gpsWeek
            )
            * SECONDS_PER_WEEK
        )

        gpsSeconds = (
            round(unrounded / 0.5)
            * 0.5
        )

        return gpsSeconds
