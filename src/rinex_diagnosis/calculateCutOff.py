import math
from datetime import datetime
from functools import lru_cache


def _csharp_div(
    numerator: float,
    denominator: float,
) -> float:
    if denominator != 0.0:
        return numerator / denominator

    if numerator == 0.0:
        return math.nan

    numerator_negative = (
        math.copysign(
            1.0,
            numerator,
        )
        < 0.0
    )

    denominator_negative = (
        math.copysign(
            1.0,
            denominator,
        )
        < 0.0
    )

    if numerator_negative != denominator_negative:
        return -math.inf

    return math.inf


def _csharp_acos(
    value: float,
) -> float:
    if math.isnan(value):
        return math.nan

    if value < -1.0 or value > 1.0:
        return math.nan

    return math.acos(value)


@lru_cache(maxsize=32)
def _receiver_transformation_matrix(
    receiverX: float,
    receiverY: float,
    receiverZ: float,
) -> tuple[
    tuple[float, float, float],
    tuple[float, float, float],
    tuple[float, float, float],
]:
    # Python performance adaptation only. These are exactly
    # the receiver-dependent calculations from the original
    # calculateCutOff.calculate() method. The receiver XYZ is
    # constant for a RINEX file, so the same matrix can be
    # reused for every satellite without changing the formula.
    a = 6378137.00
    b = 6356752.31414

    ecc1 = (
        math.pow(a, 2)
        - math.pow(b, 2)
    ) / math.pow(a, 2)

    ecc2 = (
        math.pow(a, 2)
        - math.pow(b, 2)
    ) / math.pow(b, 2)

    dy = receiverZ * a

    dx = math.sqrt(
        math.pow(receiverX, 2)
        + math.pow(receiverY, 2)
    )

    dz = b

    theta = math.atan(
        _csharp_div(
            dy,
            dx * dz,
        )
    ) * (
        180 / math.pi
    )

    sinTheta3 = math.pow(
        math.sin(
            theta
            * math.pi
            / 180
        ),
        3,
    )

    cosTheta3 = math.pow(
        math.cos(
            theta
            * math.pi
            / 180
        ),
        3,
    )

    receiver_lat = math.atan(
        _csharp_div(
            (
                receiverZ
                + ecc2
                * b
                * sinTheta3
            ),
            (
                dx
                - ecc1
                * a
                * cosTheta3
            ),
        )
    ) * (
        180 / math.pi
    )

    receiver_lon = math.atan2(
        receiverY,
        receiverX,
    ) * (
        180 / math.pi
    )

    latr = (
        receiver_lat
        * math.pi
        / 180
    )

    lonr = (
        receiver_lon
        * math.pi
        / 180
    )

    return (
        (
            -math.sin(latr)
            * math.cos(lonr),
            -math.sin(latr)
            * math.sin(lonr),
            math.cos(latr),
        ),
        (
            -math.sin(lonr),
            math.cos(lonr),
            0.0,
        ),
        (
            math.cos(latr)
            * math.cos(lonr),
            math.cos(latr)
            * math.sin(lonr),
            math.sin(latr),
        ),
    )


class calculateCutOff:
    @staticmethod
    def calculate(
        sat_X: float,
        sat_Y: float,
        sat_Z: float,
        receiverX: float,
        receiverY: float,
        receiverZ: float,
        epochDate: datetime,
        pnr: str,
    ) -> float:
        cutoff = 0.0

        matrixT = (
            _receiver_transformation_matrix(
                receiverX,
                receiverY,
                receiverZ,
            )
        )

        # This is the same 3x3-by-3x1 multiplication as MultiplyMatrices,
        # written directly to avoid allocating nested lists for every
        # satellite/epoch elevation calculation.  The multiplication/addition
        # order is kept the same as the generic routine.
        deltaX = sat_X / 1000 - receiverX / 1000
        deltaY = sat_Y / 1000 - receiverY / 1000
        deltaZ = sat_Z / 1000 - receiverZ / 1000

        north = 0.0
        north += matrixT[0][0] * deltaX
        north += matrixT[0][1] * deltaY
        north += matrixT[0][2] * deltaZ

        east = 0.0
        east += matrixT[1][0] * deltaX
        east += matrixT[1][1] * deltaY
        east += matrixT[1][2] * deltaZ

        up = 0.0
        up += matrixT[2][0] * deltaX
        up += matrixT[2][1] * deltaY
        up += matrixT[2][2] * deltaZ

        denominator = math.sqrt(
            math.pow(north, 2)
            + math.pow(east, 2)
            + math.pow(up, 2)
        )

        elevation = _csharp_acos(
            _csharp_div(
                up,
                denominator,
            )
        )

        elevation = (
            elevation
            * 180
            / math.pi
        )

        cutoff = 90 - elevation

        return round(
            cutoff,
            1,
        )

    @staticmethod
    def MultiplyMatrices(
        matrixA,
        matrixB,
    ) -> list[list[float]]:
        rowsA = len(matrixA)

        colsA = (
            len(matrixA[0])
            if rowsA > 0
            else 0
        )

        rowsB = len(matrixB)

        colsB = (
            len(matrixB[0])
            if rowsB > 0
            else 0
        )

        if colsA != rowsB:
            raise RuntimeError(
                "Number of columns in Matrix A "
                "must be equal to number of rows "
                "in Matrix B."
            )

        result = [
            [
                0.0
                for _ in range(colsB)
            ]
            for _ in range(rowsA)
        ]

        for i in range(rowsA):
            for j in range(colsB):
                for k in range(colsA):
                    result[i][j] += (
                        matrixA[i][k]
                        * matrixB[k][j]
                    )

        return result

    @staticmethod
    def GetPositionAtEpoch(
        satellitePositions: dict[
            str,
            dict[
                datetime,
                list[float],
            ],
        ],
        prn: str,
        targetEpoch: datetime,
    ) -> list[float] | None:
        if (
            prn in satellitePositions
            and targetEpoch
            in satellitePositions[prn]
        ):
            return satellitePositions[
                prn
            ][targetEpoch]

        return None
