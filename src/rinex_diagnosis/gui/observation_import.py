"""Shared compressed-observation import and temporary-file lifecycle for tabs."""

import itertools
import threading
import warnings

from PySide6.QtWidgets import QMessageBox

from rinex_diagnosis.observation_import import (
    ensure_observation_paths,
    prepare_observation_path,
    release_observation_paths,
)

OBSERVATION_FILE_FILTER = (
    "RINEX observation files (*.rnx *.RNX *.o *.O *.*o *.*O "
    "*.rnx.gz *.RNX.GZ *.rnx.GZ *.RNX.gz "
    "*.crx *.CRX *.crx.gz *.CRX.GZ *.crx.GZ *.CRX.gz *.*d *.*D);;All files (*)"
)

_owners = itertools.count(1)


def _owner(tab):
    owner = getattr(tab, "_observation_import_owner", None)
    if owner is None:
        owner = ("observation-import", next(_owners))
        tab._observation_import_owner = owner
    return owner


def prepare_imported_observations(tab, files):
    """Convert before existing header readers run; report individual failures."""
    prepared = []
    errors = []
    for path in files:
        try:
            converted = prepare_observation_path(path, _owner(tab))
            if converted not in prepared:
                prepared.append(converted)
        except (OSError, RuntimeError, ValueError) as error:
            errors.append(f"{path}\n{error}")
    if errors:
        QMessageBox.warning(
            tab, "Observation Import", "Unable to import:\n\n" + "\n\n".join(errors)
        )
    return prepared


def ensure_imported_observations(tab, paths):
    """Recreate cleaned conversion files for another processing/plot request."""
    try:
        ensure_observation_paths(paths, _owner(tab))
    except (OSError, RuntimeError, ValueError) as error:
        release_imported_observations(tab)
        QMessageBox.warning(tab, "Observation Import", str(error))
        return False
    return True


def release_imported_observations(tab, *, pending=()):
    """Clean only owned inputs, and only after all readers have stopped.

    Detach this lease before deferring cleanup so a new request on the same
    tab gets a different owner and cannot lose its input to an old job.
    """
    owner = getattr(tab, "_observation_import_owner", None)
    tab._observation_import_owner = None
    if owner is None:
        return
    pending = tuple(future for future in pending if future is not None and not future.done())
    if pending:
        def after_readers():
            for future in pending:
                try:
                    future.result()
                except BaseException:
                    pass
            try:
                release_observation_paths(owner)
            except OSError as error:
                warnings.warn(f"Temporary observation cleanup failed: {error}", stacklevel=1)

        threading.Thread(target=after_readers, daemon=True).start()
        return
    try:
        release_observation_paths(owner)
    except OSError as error:
        QMessageBox.warning(tab, "Temporary Observation Cleanup", str(error))
