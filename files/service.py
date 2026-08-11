"""File library + Part business logic. Framework-agnostic."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import uuid
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from core.config import settings
from files.models import Part, PartFolder, PrintFile
from files.schemas import FileUpdate, FolderCreate, FolderUpdate, PartCreate, PartUpdate
from files.threemf import parse_3mf

logger = logging.getLogger(__name__)


# --- Folders ---
class FolderError(Exception):
    """Raised for a folder move/rename the tree can't accept."""


class PartError(Exception):
    """Raised for a part name the library can't accept (blank, or taken)."""


def list_folders(db: Session) -> list[PartFolder]:
    return list(db.scalars(select(PartFolder).order_by(PartFolder.name)))


def get_folder(db: Session, folder_id: int) -> PartFolder | None:
    return db.get(PartFolder, folder_id)


def _sibling_name_taken(db: Session, name: str, parent_id: int | None,
                        exclude_id: int | None = None) -> bool:
    """Two folders with the same name in the same parent are indistinguishable in
    the tree. Checked here rather than by a DB constraint — see the migration."""
    q = select(PartFolder.id).where(
        func.lower(PartFolder.name) == name.strip().lower(),
        PartFolder.parent_id.is_(None) if parent_id is None
        else PartFolder.parent_id == parent_id,
    )
    if exclude_id is not None:
        q = q.where(PartFolder.id != exclude_id)
    return db.scalar(q) is not None


def _free_sibling_name(db: Session, name: str, parent_id: int | None,
                       exclude_id: int | None = None) -> str:
    """`name`, or the first "name (2)", "name (3)"... free in that parent.

    Only used where a collision must not stop the operation — promoting the
    children of a folder being deleted. Everywhere a user picks a name we refuse
    instead, so they get to choose.
    """
    if not _sibling_name_taken(db, name, parent_id, exclude_id):
        return name
    for n in range(2, 1000):
        candidate = f"{name} ({n})"
        if not _sibling_name_taken(db, candidate, parent_id, exclude_id):
            return candidate
    return f"{name} ({uuid.uuid4().hex[:8]})"


def create_folder(db: Session, data: FolderCreate) -> PartFolder:
    name = data.name.strip()
    if not name:
        raise FolderError("Folder name can't be empty")
    if data.parent_id is not None and not get_folder(db, data.parent_id):
        raise FolderError("Parent folder not found")
    if _sibling_name_taken(db, name, data.parent_id):
        raise FolderError(f'A folder named "{name}" already exists here')
    folder = PartFolder(name=name, parent_id=data.parent_id)
    db.add(folder)
    db.commit()
    db.refresh(folder)
    return folder


def descendant_ids(db: Session, folder_id: int) -> set[int]:
    """Every folder at or below `folder_id`. Iterative, and guarded against a
    cycle already in the data so a corrupt row can't hang a request."""
    children: dict[int | None, list[int]] = {}
    for fid, parent in db.execute(select(PartFolder.id, PartFolder.parent_id)):
        children.setdefault(parent, []).append(fid)
    out: set[int] = set()
    stack = [folder_id]
    while stack:
        current = stack.pop()
        if current in out:
            continue
        out.add(current)
        stack.extend(children.get(current, []))
    return out


def update_folder(db: Session, folder: PartFolder, data: FolderUpdate) -> PartFolder:
    payload = data.model_dump(exclude_unset=True)
    parent_id = payload.get("parent_id", folder.parent_id)
    name = (payload.get("name") or folder.name).strip()
    if not name:
        raise FolderError("Folder name can't be empty")
    if parent_id is not None:
        if not get_folder(db, parent_id):
            raise FolderError("Parent folder not found")
        # A folder can't live inside itself or one of its own descendants — that
        # detaches the whole subtree from the root and it disappears from the UI.
        if parent_id in descendant_ids(db, folder.id):
            raise FolderError("A folder can't be moved inside itself")
    if _sibling_name_taken(db, name, parent_id, exclude_id=folder.id):
        raise FolderError(f'A folder named "{name}" already exists there')
    folder.name = name
    folder.parent_id = parent_id
    db.commit()
    db.refresh(folder)
    return folder


def delete_folder(db: Session, folder: PartFolder) -> None:
    """Delete a folder, keeping everything that was inside it.

    Parts in it become unfiled; sub-folders move up to the deleted folder's own
    parent rather than to the root, so deleting one level of a deep tree doesn't
    flatten the rest of it.

    A child promoted this way can collide with a name already in use up there —
    delete "A" while both "/Jigs" and "/A/Jigs" exist and the tree ends up with
    two indistinguishable "Jigs" rows (#F14), which is the exact state
    `_sibling_name_taken` refuses on every rename and move. Dragging a part into
    one then becomes a coin flip, and neither can be renamed to any name the
    other holds. So the promoted child is renamed to a free name instead: the
    delete still succeeds, and the result is a tree someone can navigate.
    """
    parent_id = folder.parent_id
    for child in list(db.scalars(
            select(PartFolder).where(PartFolder.parent_id == folder.id))):
        child.name = _free_sibling_name(db, child.name, parent_id, child.id)
        child.parent_id = parent_id
    for part in list(db.scalars(select(Part).where(Part.folder_id == folder.id))):
        part.folder_id = None
    db.delete(folder)
    db.commit()


# --- Parts ---
def list_parts(db: Session) -> list[Part]:
    # Files come along because Part.materials reads them; one extra query beats
    # one per part.
    return list(db.scalars(
        select(Part).options(selectinload(Part.files)).order_by(Part.name)))


def get_part(db: Session, part_id: int) -> Part | None:
    return db.get(Part, part_id)


def get_part_by_name(db: Session, name: str) -> Part | None:
    """Case-insensitive lookup. `Part.name` is UNIQUE, but SQLite compares it
    case-sensitively, so "Tray clip" and "tray clip" would both be insertable —
    two parts for one physical object, with the produced totals split across them.
    Every name lookup goes through here to keep that from happening.

    Normalised through `clean_part_name`, the same function that decides how a
    name is *stored*, so the lookup key and the stored value can't disagree —
    which is what let "Tray clip " through as a second part (#F13)."""
    return db.scalar(
        select(Part).where(func.lower(Part.name) == clean_part_name(name).lower()))


def clean_part_name(name: str | None) -> str:
    """The stored form of a part name (#F13).

    `get_part_by_name` strips before comparing, but the name was stored raw — so
    "Tray clip " (a paste from a spreadsheet) never matched "Tray clip", and the
    next upload created a second part for the same physical object with the
    produced totals split across the two. Whitespace is normalised on the way in
    so the stored value and the lookup key are the same string.
    """
    return " ".join((name or "").split())


def create_part(db: Session, data: PartCreate) -> Part:
    name = clean_part_name(data.name)
    if not name:
        raise PartError("Give the part a name")
    existing = get_part_by_name(db, name)
    if existing:
        raise PartError(f'A part named "{existing.name}" already exists')
    part = Part(name=name, number=data.number, description=data.description,
                folder_id=data.folder_id)
    db.add(part)
    db.commit()
    db.refresh(part)
    return part


def update_part(db: Session, part: Part, data: PartUpdate) -> Part:
    payload = data.model_dump(exclude_unset=True)
    if "name" in payload:
        name = clean_part_name(payload["name"])
        if not name:
            raise PartError("Give the part a name")
        clash = get_part_by_name(db, name)
        if clash and clash.id != part.id:
            raise PartError(f'A part named "{clash.name}" already exists')
        payload["name"] = name
    for field, value in payload.items():
        setattr(part, field, value)
    db.commit()
    db.refresh(part)
    return part


def plate_error(pf: PrintFile, plate: int) -> str | None:
    """Why `plate` can't be printed from `pf`, or None if it can (#F16).

    Only refuses when the file's plate list is actually known: an empty list
    means nothing was parsed, not that the file has no plates, and refusing
    there would make an older or unparsed file unqueueable.

    A plate that isn't there used to fail nowhere until the printer refused it —
    the estimate quietly fell back to the file totals, AMS preflight found no
    filaments to map, and the queue row read as an ordinary job right up until
    someone was standing at the machine.
    """
    known = pf.plate_indexes
    if not known or plate in known:
        return None
    names = [str(i) for i in known]
    which = (f"plate {names[0]}" if len(names) == 1
             else f"plates {', '.join(names[:-1])} and {names[-1]}")
    return f"That file has no plate {plate} — it exports {which}"


def part_delete_impact(db: Session, part: Part) -> dict:
    """What deleting `part` would change elsewhere (#F05/#F06).

    Both foreign keys pointing at a part are ON DELETE SET NULL, so the delete
    always succeeds and quietly reaches into two places the confirmation never
    mentioned: pending requests that named this part, and prints still queued
    for it, which then run and credit nothing.
    """
    from jobs.models import QUEUED, Job
    from queue_requests.models import PENDING, PartRequest

    return {
        "pending_requests": db.scalar(
            select(func.count()).select_from(PartRequest)
            .where(PartRequest.part_id == part.id,
                   PartRequest.status == PENDING)) or 0,
        "queued_jobs": db.scalar(
            select(func.count()).select_from(Job)
            .where(Job.part_id == part.id, Job.status == QUEUED)) or 0,
        "files": len(part.files),
    }


def delete_part(db: Session, part: Part) -> None:
    """Delete a part, keeping what named it readable.

    A request that picked this part from the dropdown carries no free text — the
    form sends none when a part is chosen — so the FK nulling `part_id` left the
    staff inbox showing "part ×40", a pending request naming nothing, and the
    approve dialog with no part to group its file list by (#F05). The name is
    copied onto the request first, so the row still says what was asked for.
    """
    from queue_requests.models import PartRequest

    for req in db.scalars(
            select(PartRequest).where(PartRequest.part_id == part.id)):
        if not (req.part_text or "").strip():
            req.part_text = part.name
    db.flush()
    db.delete(part)
    db.commit()


# --- Files ---
def list_files(db: Session) -> list[PrintFile]:
    return list(db.scalars(select(PrintFile).order_by(PrintFile.uploaded_at.desc())))


def get_file(db: Session, file_id: int) -> PrintFile | None:
    return db.get(PrintFile, file_id)


def stored_path(pf: PrintFile) -> Path:
    return settings.uploads_dir / pf.stored_name


# --- Filename -> Part grouping ---
# A *revision* marker: same part, different slice, so "tray-clip", "tray-clip_v2"
# and "tray-clip rev3" all group onto one part. Removed wherever it appears, not
# just at the end — Bambu Studio names come out as "hinge_v2_PETG" as often as
# "hinge_PETG_v2", and both are the same object. Matched against the whole name
# rather than per token so a dotted version ("v1.2") survives tokenisation.
_REVISION = re.compile(
    r"(?<![A-Za-z0-9])(?:v|ver|rev|revision)[._-]?\d+(?:\.\d+)*(?![A-Za-z0-9])", re.I)
# Bare words that mark a revision only in last position. "bracket final" is a
# revision of "bracket", but "final assembly" is a part in its own right — a rule
# that dropped these anywhere would rename it to "assembly".
_TRAILING_REVISION_WORD = re.compile(r"^(?:copy|final|rev|new|old)$", re.I)
# Trailing slicer artefacts. `plate N` is Bambu Studio's export suffix, not part
# identity — without this every project becomes "<name> plate 1". A multi-plate
# project whose plates really are different parts needs them reassigned by hand.
_TRAILING_NOISE = re.compile(
    r"(?:[\s._-]*\((?:copy\s*)?\d+\)|[\s._-]*(?:plate|plates)[\s._-]*\d+)+\s*$", re.I)


def part_name_from_filename(name: str) -> str:
    """Derive the Part name an upload should group under.

    Extension off, trailing `(2)` / `plate 1` noise off, revision tokens dropped,
    separators normalised to spaces:

        tray-clip.gcode.3mf        -> "tray clip"
        tray-clip_v2.gcode.3mf     -> "tray clip"
        tray-clip-rev3.gcode.3mf   -> "tray clip"
        tray clip (1).gcode.3mf    -> "tray clip"
        hinge_v2_PETG.gcode.3mf    -> "hinge PETG"
        clip_plate_1.gcode.3mf     -> "clip"
        bracket-final.gcode.3mf    -> "bracket"
        final assembly.gcode.3mf   -> "final assembly"   (word, not last)

    Case is preserved for display; matching against existing parts is
    case-insensitive (`get_part_by_name`). Stripping never returns empty — a file
    called "v2.3mf" keeps "v2", because a part named "" helps nobody.
    """
    stem = name.strip()
    lower = stem.lower()
    for suffix in (".gcode.3mf", ".3mf", ".gcode"):
        if lower.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    # Each strip is skipped when it would consume the whole name: a file actually
    # called "plate_1.gcode.3mf" is better filed as "plate 1" than as "untitled".
    trimmed = _TRAILING_NOISE.sub("", stem).strip()
    stem = trimmed or stem
    trimmed = _REVISION.sub(" ", stem).strip()
    stem = trimmed or stem
    tokens = [t for t in re.split(r"[\s._-]+", stem) if t]
    # Peel trailing revision words, re-checking as it goes ("clip_v2_copy").
    while len(tokens) > 1 and _TRAILING_REVISION_WORD.match(tokens[-1]):
        tokens.pop()
    return " ".join(tokens) or "untitled"


class UploadTargetError(Exception):
    """Raised when an upload names a part or folder that doesn't exist (#36)."""


def part_for_upload(db: Session, original_filename: str,
                    folder_id: int | None = None) -> Part:
    """The Part an upload belongs to, created on first sight of that name.

    Uploads are the only way files enter the library, so deriving the part here
    means the produced-totals wiring is correct by default instead of depending on
    someone remembering to set the Part column. A wrong guess costs one dropdown
    change; a forgotten assignment silently loses the part from every report.

    `folder_id` files a part this call *creates*; a part that already exists keeps
    the folder it is already in (#36).
    """
    name = part_name_from_filename(original_filename)
    part = get_part_by_name(db, name)
    if part:
        return part
    part = Part(name=name, folder_id=folder_id)
    db.add(part)
    db.flush()          # committed with the PrintFile by the caller
    logger.info("auto-created part %r from upload %r (folder %s)",
                name, original_filename, folder_id)
    return part


def resolve_upload_part(db: Session, original_filename: str,
                        part_id: int | None = None,
                        part_name: str | None = None,
                        folder_id: int | None = None) -> Part:
    """The Part an upload lands on, honouring what the uploader asked for (#36).

    Three ways in, most explicit first:

      * `part_id` — an existing part picked from the list. Its folder is left
        alone: it is filed already, and moving it because someone uploaded a
        revision while browsing a different folder would quietly reorganize the
        library. Dragging it in the tree is how a part gets moved.
      * `part_name` — name the part at upload time, which is the whole point of
        this: a freshly sliced object had to be uploaded first and filed
        afterwards. Matched case-insensitively before creating anything, so
        naming one that already exists picks it up rather than splitting its
        produced total across two spellings.
      * neither — derive it from the file name, the behaviour every upload had
        before the dialog existed.

    `folder_id` applies to a part this call creates, and only then.
    """
    if folder_id is not None and not get_folder(db, folder_id):
        raise UploadTargetError("Folder not found")
    if part_id is not None:
        part = get_part(db, part_id)
        if not part:
            raise UploadTargetError("Part not found")
        return part
    name = (part_name or "").strip()
    if not name:
        return part_for_upload(db, original_filename, folder_id)
    if len(name) > 120:
        raise UploadTargetError("Part name is too long (120 characters max)")
    existing = get_part_by_name(db, name)
    if existing:
        return existing
    part = Part(name=name, folder_id=folder_id)
    db.add(part)
    db.flush()          # committed with the PrintFile by the caller
    logger.info("created part %r from upload %r (folder %s)",
                name, original_filename, folder_id)
    return part


def _plate_object_count(plates: list[dict], plate_index: int) -> int:
    for p in plates:
        if p.get("index") == plate_index:
            return int(p.get("object_count") or 1)
    return int(plates[0].get("object_count") or 1) if plates else 1


def save_upload(db: Session, original_filename: str, data: bytes,
                auto_part: bool = True, part_id: int | None = None,
                part_name: str | None = None,
                folder_id: int | None = None) -> PrintFile:
    """Persist an uploaded .gcode.3mf, parse + verify it, store metadata.

    The file is grouped onto a Part derived from its name (see `part_for_upload`)
    unless `auto_part` is off. That happens even for a file that fails
    verification: a bad slice is normally re-exported under the same name, so it
    lands on the same part instead of leaving a stray one behind.

    `part_id` / `part_name` / `folder_id` are what the upload dialog sends (#36)
    — see `resolve_upload_part` for how they combine. Anything the upload creates
    is committed together with the PrintFile, so a rejected upload never leaves a
    stray part behind.
    """
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    # The client-supplied filename becomes the printer's remote name, so it goes
    # through the same sanitizer as a rename rather than being trusted as-is.
    original_filename = normalize_filename(original_filename)
    sha = hashlib.sha256(data).hexdigest()
    named = part_id is not None or bool((part_name or "").strip())

    # Dedupe: identical bytes already uploaded -> return the existing record.
    existing = db.scalar(select(PrintFile).where(PrintFile.sha256 == sha))
    if existing:
        # …but an explicitly named part still applies. Re-uploading the same
        # bytes *and* naming a part is how someone corrects where a file is
        # filed, and silently keeping the old one would look like the dialog
        # did nothing. A derived name never overrides — that's just the default.
        if named:
            existing.part = resolve_upload_part(db, original_filename, part_id,
                                                part_name, folder_id)
            db.commit()
            db.refresh(existing)
        logger.info("upload dedupe: %s matches file %s%s", original_filename,
                    existing.id, " (re-filed)" if named else "")
        return existing

    # Resolved before anything is written, so a bad part/folder is a 400 rather
    # than an orphaned file on disk.
    part = (resolve_upload_part(db, original_filename, part_id, part_name, folder_id)
            if (auto_part or named) else None)

    stored_name = f"{uuid.uuid4().hex}.gcode.3mf"
    dest = settings.uploads_dir / stored_name
    dest.write_bytes(data)

    pf = PrintFile(
        original_filename=original_filename,
        stored_name=stored_name,
        sha256=sha,
        size_bytes=len(data),
    )
    if part is not None:
        pf.part = part

    info = parse_3mf(data)
    if not info.ok:
        pf.verified = False
        pf.verify_error = info.error
    else:
        plates = [dataclasses.asdict(p) for p in info.plates]
        pf.verified = True
        pf.verify_error = None
        pf.plate_count = len(info.plates)
        pf.total_objects = info.total_objects
        pf.total_weight_g = round(info.total_weight_g, 2)
        pf.total_time_s = info.total_time_s
        pf.printer_model_id = info.printer_model_id
        pf.plates_json = json.dumps(plates)
        pf.selected_plate = info.plates[0].index
        pf.quantity_per_print = _plate_object_count(plates, pf.selected_plate)

    db.add(pf)
    db.commit()
    db.refresh(pf)
    return pf


def _sanitize_stem(stem: str) -> str:
    """Strip anything that must never reach the printer's FTP control channel.

    The stored name is reused verbatim as the remote filename in
    `STOR <remote_name>` (printers/ftp_client.upload), so an embedded CR/LF
    would inject a second FTP command and a path separator would escape the SD
    card root. Control characters go too — they have no place in a filename.
    """
    stem = stem.replace("\\", "/").split("/")[-1]
    stem = "".join(ch for ch in stem if ch.isprintable())
    return stem.strip(" .")


def normalize_filename(name: str) -> str:
    """Keep the .gcode.3mf suffix — it's reused verbatim as the printer's remote
    filename, and Bambu firmware needs the extension. Blank falls back to a stem."""
    name = name.strip()
    lower = name.lower()
    if lower.endswith(".gcode.3mf"):
        stem = name[: -len(".gcode.3mf")]
    elif lower.endswith(".3mf"):
        stem = name[: -len(".3mf")]
    else:
        stem = name
    stem = _sanitize_stem(stem) or "untitled"
    return f"{stem}.gcode.3mf"


def update_file(db: Session, pf: PrintFile, data: FileUpdate) -> PrintFile:
    payload = data.model_dump(exclude_unset=True)
    if "original_filename" in payload and payload["original_filename"] is not None:
        payload["original_filename"] = normalize_filename(payload["original_filename"])
    # If the plate changed and quantity wasn't explicitly set, recompute default.
    if "selected_plate" in payload and "quantity_per_print" not in payload and pf.plates_json:
        plates = json.loads(pf.plates_json)
        payload["quantity_per_print"] = _plate_object_count(plates, payload["selected_plate"])
    for field, value in payload.items():
        setattr(pf, field, value)
    db.commit()
    db.refresh(pf)
    return pf


class FileInUseError(Exception):
    """Raised when a file can't be deleted because a print is using it now."""


def queued_jobs_for_file(db: Session, pf: PrintFile) -> int:
    """Prints still queued from `pf`, which deleting it would destroy (#F07).

    The delete removes them as "pending intent", which is right — the file they
    would print is going away — but the queue simply got shorter with nothing
    said, and an approved request's decision note went on claiming the work was
    queued. The count exists so the confirmation can name what it is about to
    throw away.
    """
    from jobs.models import QUEUED, Job

    return db.scalar(select(func.count()).select_from(Job)
                     .where(Job.file_id == pf.id, Job.status == QUEUED)) or 0


def delete_file(db: Session, pf: PrintFile) -> None:
    """Delete a file and its on-disk bytes.

    Jobs are the durable audit log (stats derive from them), so terminal jobs
    (success/failed/cancelled) keep their rows with file_id cleared to NULL —
    part_id + quantity are denormalized, so parts-produced totals survive. Any
    still-QUEUED jobs for this file are just pending intent and are removed. An
    ACTIVE (starting/printing) job blocks deletion (#17).
    """
    # Local import avoids a files<->jobs import cycle.
    from jobs.models import ACTIVE_STATES, QUEUED, Job

    jobs = list(db.scalars(select(Job).where(Job.file_id == pf.id)))
    if any(j.status in ACTIVE_STATES for j in jobs):
        raise FileInUseError(
            "This file is being printed right now — cancel the job first.")
    for job in jobs:
        if job.status == QUEUED:
            db.delete(job)          # pending intent for a now-deleted file
        else:
            job.file_id = None      # keep the history row; clear the reference

    # Flush the reference-clearing before deleting the parent: file_id is
    # ON DELETE RESTRICT and the check is per statement, so the UPDATE/DELETE on
    # jobs must reach SQLite ahead of the DELETE on print_files.
    db.flush()

    try:
        stored_path(pf).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("could not delete file bytes for %s: %r", pf.id, exc)
    db.delete(pf)
    db.commit()


def plates_detail(pf: PrintFile) -> list[dict]:
    return json.loads(pf.plates_json) if pf.plates_json else []
