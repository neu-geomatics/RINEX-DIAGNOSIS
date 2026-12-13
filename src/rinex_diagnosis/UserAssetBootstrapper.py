from pathlib import Path
from shutil import copy2

from rinex_diagnosis.gVar import gVar


class UserAssetBootstrapper:
    # Sub-folders of the project folder (gVar.UserProgramFolder) that are
    # created at startup and filled with any missing default files.
    RequiredUserSubfolders = (
        "atx",
        "config",
    )

    @staticmethod
    def EnsureUserAssets() -> None:
        for name in (
            UserAssetBootstrapper.RequiredUserSubfolders
        ):
            Path(gVar.UserProgramFolder, name).mkdir(
                parents=True,
                exist_ok=True,
            )

            # CRX2RNX is bundled with the package, and the logo, licence
            # and credentials are read where they are; copy only defaults.
            for defaultsFolder in (
                gVar.ProgramDefaultsFolder,
                UserAssetBootstrapper
                .GetDevelopmentInstallerAssetsFolder(),
            ):
                UserAssetBootstrapper.CopyDefaultsWithoutOverwrite(
                    str(Path(defaultsFolder, name)),
                    str(Path(gVar.UserProgramFolder, name)),
                )

    @staticmethod
    def GetDevelopmentInstallerAssetsFolder() -> str:
        programFolder = Path(
            gVar.ProgramFolder
        ).resolve()

        # Python source layout:
        #
        # RINEX_DIAGNOSIS/
        # ├── installer-assets/
        # └── src/
        #     └── rinex_diagnosis/
        #
        # gVar.ProgramFolder points to:
        # src/rinex_diagnosis
        #
        # Therefore two parent levels lead to
        # the repository root.
        return str(
            programFolder.parent.parent
            / "installer-assets"
        )

    @staticmethod
    def CopyDefaultsWithoutOverwrite(
        defaultsFolder: str,
        userFolder: str,
    ) -> None:
        defaultsPath = Path(
            defaultsFolder
        )

        if not defaultsPath.is_dir():
            return

        userPath = Path(
            userFolder
        )

        for sourcePath in (
            defaultsPath.rglob("*")
        ):
            if not sourcePath.is_file():
                continue

            relativePath = (
                sourcePath.relative_to(
                    defaultsPath
                )
            )

            destinationPath = (
                userPath
                / relativePath
            )

            destinationPath.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            if not destinationPath.exists():
                copy2(
                    sourcePath,
                    destinationPath,
                )
