from pathlib import Path

from rinex_diagnosis.gVar import gVar


class CddisCredentialManager:
    @classmethod
    def PreferredNetrcPath(cls) -> str:
        return str(
            Path(gVar.UserProgramFolder)
            / "_netrc"
        )

    @classmethod
    def PreferredCddisUserPath(cls) -> str:
        return str(
            Path(gVar.UserProgramFolder)
            / "cddis_user.txt"
        )

    @classmethod
    def TryEnsureNetrc(
        cls,
    ) -> tuple[bool, str | None]:
        preferredNetrcPath = Path(
            cls.PreferredNetrcPath()
        )

        if preferredNetrcPath.is_file():
            return True, None

        cddisUserPath: Path | None = None

        for candidate in (
            cls.GetCddisUserCandidatePaths()
        ):
            path = Path(candidate)

            if path.is_file():
                cddisUserPath = path
                break

        if cddisUserPath is None:
            return (
                False,
                "CDDIS user file was not found.",
            )

        (
            success,
            username,
            password,
            message,
        ) = cls.TryReadCredentials(
            str(cddisUserPath)
        )

        if not success:
            return False, message

        try:
            Path(
                gVar.UserProgramFolder
            ).mkdir(
                parents=True,
                exist_ok=True,
            )

            preferredNetrcPath.write_text(
                "machine urs.earthdata.nasa.gov\n"
                + "login "
                + str(username)
                + "\n"
                + "password "
                + str(password)
                + "\n",
                encoding="utf-8",
            )

            return True, None

        except Exception as ex:
            return (
                False,
                "Error creating _netrc file: "
                + str(ex),
            )

    @classmethod
    def GetCddisUserCandidatePaths(
        cls,
    ) -> list[str]:
        return [
            cls.PreferredCddisUserPath(),
            str(
                Path(
                    gVar.ProgramDefaultsFolder
                )
                / "cddis_user.txt"
            ),
            str(
                Path(
                    gVar.ProgramFolder
                )
                / "cddis_user.txt"
            ),
        ]

    @staticmethod
    def TryReadCredentials(
        filePath: str,
    ) -> tuple[
        bool,
        str | None,
        str | None,
        str | None,
    ]:
        username: str | None = None
        password: str | None = None

        for rawLine in Path(
            filePath
        ).read_text(
            encoding="utf-8-sig"
        ).splitlines():
            line = rawLine.strip()

            if (
                not line
                or line.startswith("#")
                or line.startswith(";")
            ):
                continue

            separatorIndex = line.find(":")

            if separatorIndex < 0:
                separatorIndex = line.find("=")

            if separatorIndex <= 0:
                continue

            key = line[
                :separatorIndex
            ].strip()

            value = line[
                separatorIndex + 1 :
            ].strip()

            if key.casefold() in (
                "username",
                "user",
                "login",
            ):
                username = value

            elif key.casefold() in (
                "password",
                "pass",
            ):
                password = value

        if (
            CddisCredentialManager
            .IsMissingOrPlaceholder(
                username
            )
            or CddisCredentialManager
            .IsMissingOrPlaceholder(
                password
            )
        ):
            return (
                False,
                username,
                password,
                (
                    "CDDIS credentials are missing or still "
                    "contain placeholder values in "
                    + filePath
                    + "."
                ),
            )

        return (
            True,
            username,
            password,
            None,
        )

    @staticmethod
    def IsMissingOrPlaceholder(
        value: str | None,
    ) -> bool:
        if value is None or not value.strip():
            return True

        normalized = (
            value.strip().casefold()
        )

        return (
            "<" in normalized
            or ">" in normalized
            or "{" in normalized
            or "}" in normalized
            or "your-" in normalized
            or "your_" in normalized
            or normalized == "username"
            or normalized == "password"
        )
