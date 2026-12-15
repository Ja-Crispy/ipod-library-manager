"""Keep all collection data separate from the installed software."""
import os
from pathlib import Path


def data_root(value=None):
    path=Path(value or os.environ.get('IPOD_LIBRARY_DATA') or Path.cwd()/'ipod-data').expanduser().resolve()
    if path==Path('/Volumes') or Path('/Volumes') in path.parents:
        raise ValueError('Use a local data directory, not a mounted device volume')
    return path
