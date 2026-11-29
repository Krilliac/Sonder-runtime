"""Link detection that does not depend on ``Path.is_junction``.

``Path.is_junction`` and ``os.path.isjunction`` exist only on Python 3.12+,
and ``Path.is_symlink`` / ``os.path.islink`` are False for an NTFS junction,
so a 3.11 check built on them treats every junction as a plain directory and
lets ``os.walk`` (or any copy/verify pass) follow it out of the tree.  This
module reads the reparse attributes from ``lstat`` instead, which every
supported Python exposes on Windows.
"""
from __future__ import annotations

import os
import stat

# Windows reparse tags with this bit set are name surrogates: the entry stands
# for another name (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK and
# similar).  IsReparseTagNameSurrogate in the Windows SDK tests it; the stdlib
# ``stat`` module exposes no constant for it.
REPARSE_TAG_NAME_SURROGATE = 0x20000000

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def is_link_or_junction(path: str | os.PathLike[str]) -> bool:
    """Whether ``path`` itself is a symlink, a junction or another name surrogate.

    The entry is ``lstat``-ed, never followed.  A symlink (``S_ISLNK``) is a
    link on every platform.  On Windows a reparse point whose tag has the
    name-surrogate bit (junctions, mount points, symlinks) is a link, and so
    is a reparse point whose tag cannot be read.  Non-surrogate reparse points
    (cloud-files placeholders, dedup files) are ordinary local content.  An
    entry that cannot be ``lstat``-ed is reported as a link (fail closed): a
    caller that pruned on False would otherwise walk or trust something it
    never inspected.
    """
    try:
        metadata = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(metadata.st_mode):
        return True
    if os.name != "nt":
        return False
    attributes = getattr(metadata, "st_file_attributes", 0)
    if not attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    tag = getattr(metadata, "st_reparse_tag", 0)
    return not tag or bool(tag & REPARSE_TAG_NAME_SURROGATE)
