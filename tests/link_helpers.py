"""Create directory links in tests.

Windows accounts without the symlink privilege can still create a junction.
Python 3.12 and later report a junction separately from a symlink.
"""

import os
from pathlib import Path


def directory_link(link, target):
    """Point ``link`` at directory ``target``, using a junction when a symlink is denied."""
    link = Path(link)
    target = Path(target)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


def is_directory_link(path):
    """True when ``path`` is a symlink or a Windows junction."""
    path = Path(path)
    if path.is_symlink():
        return True
    check = getattr(path, "is_junction", None)
    return bool(check and check())
