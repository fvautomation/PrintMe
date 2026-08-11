"""Read a member out of a zip without trusting how big it says it is (#58).

A `.3mf` is a zip, and every part of the app that looks inside one used to call
`zf.read(name)` — which decompresses the whole member into memory with no
ceiling. The only size limit anywhere is `max_upload_mb` (200 MB by default),
and that bounds the **compressed** upload; the compression ratio does the rest.
A few hundred KB of zeros declared as one member expands to gigabytes.

Two things make that worse than a 500 for whoever uploaded it:

  * upload is open to `requester`, the lowest-privileged role there is, and
  * a request attachment is parsed server-side when an **approver** opens the
    inspect dialog — so the person who pays for it isn't the person who sent it.

PrintMe is a single process. An OOM is not one slow request; it is the app
going away for everyone, mid-print, including the JobMonitor that closes jobs
out.

The fix is to look at `ZipInfo.file_size` — the declared uncompressed size, in
the central directory, which costs nothing to read — and refuse before
decompressing anything. A member over its cap is a verification failure with a
reason, not a parse error and not a crash.

**Why there is no compression-ratio check.** It was considered. Python's
`ZipExtFile` already stops decompressing at the declared `file_size`, so a
header that lies low cannot overrun the cap checked here; the ratio would only
catch members that are *within* their cap anyway. Meanwhile legitimate 3mf
metadata is highly repetitive XML that compresses 50:1 or better, so a ratio
rule would start refusing real exports. The absolute cap is the check that
actually holds.
"""
from __future__ import annotations

import logging
import zipfile

logger = logging.getLogger(__name__)

# --- caps, per kind of member ---------------------------------------------- #
# Sized as "orders of magnitude above anything real", not as "as small as we can
# get away with": the point is to bound the blast radius, and a cap that rejects
# a genuine export is its own outage.

# `slice_info.config`, `model_settings.config`, `plate_N.json`. Text, and small:
# a real H2S export's slice_info is a few KB and its model_settings under 100 KB
# even with a crowded plate. 4 MB is a few hundred times that, and it matters
# that this one stays modest — every one of these is handed to ElementTree or
# json, which build a parsed structure several times the size of their input.
MAX_CONFIG_BYTES = 4 * 1024 * 1024

# The plate preview Bambu Studio bakes into the export, served to the browser.
# A real one is 100–300 KB.
MAX_THUMBNAIL_BYTES = 4 * 1024 * 1024

# `3D/3dmodel.model` — the actual mesh of an *un-sliced* project, which is the
# one member here that is legitimately big: 3MF stores vertices as XML, so a
# detailed part runs to tens of megabytes. This is a real policy limit rather
# than pure headroom, and a file over it is told so plainly. Measuring something
# larger in-process would mean streaming the vertices instead of holding the
# document (ET.iterparse), which is worth doing if anyone ever hits this.
MAX_MODEL_BYTES = 32 * 1024 * 1024


class MemberTooLarge(ValueError):
    """A zip member declares itself bigger than we are willing to read."""

    def __init__(self, name: str, declared: int, limit: int):
        self.name = name
        self.declared = declared
        self.limit = limit
        super().__init__(
            f"{name} is {declared / 1048576:.1f} MB uncompressed, over the "
            f"{limit // 1048576} MB limit for that part of a 3mf")


def read_member(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    """`zf.read(name)`, refused up front if the member declares itself too big.

    Raises `KeyError` for a missing member, exactly as `zf.read` does, so
    callers keep whatever handling they already had for that.
    """
    declared = zf.getinfo(name).file_size
    if declared > limit:
        logger.warning("refusing to read %s: declares %s bytes (limit %s)",
                       name, declared, limit)
        raise MemberTooLarge(name, declared, limit)
    return zf.read(name)
