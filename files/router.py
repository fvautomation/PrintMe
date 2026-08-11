from __future__ import annotations

import io
import zipfile

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from auth.permissions import require_operator, require_requester
from core.config import settings
from core.database import get_db
from core.templates import templates
from files import service, threemf
from files.zipsafe import MAX_THUMBNAIL_BYTES, MemberTooLarge, read_member
from files.schemas import (
    FileRead,
    FileUpdate,
    FolderCreate,
    FolderRead,
    FolderUpdate,
    PartCreate,
    PartRead,
    PartUpdate,
    TransferRequest,
)
from printers import hardware
from printers import service as printer_service
from printers.ftp_client import upload as ftp_upload

router = APIRouter()

# Read uploads in fixed-size chunks so an oversized file is rejected without
# ever holding the whole thing in memory (see api_upload below).
_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


# --- HTML page ---
@router.get("/files", response_class=HTMLResponse, include_in_schema=False,
            dependencies=[Depends(require_operator)])
def files_page(request: Request):
    return templates.TemplateResponse(request, "files.html", {})


# --- Files API ---
@router.get("/api/files", response_model=list[FileRead],
            dependencies=[Depends(require_operator)])
def api_list_files(db: Session = Depends(get_db)):
    return service.list_files(db)


def _form_int(value: str | None, label: str) -> int | None:
    """A form field left blank arrives as "" in multipart data, which an
    `int | None` parameter rejects with a 422 that explains nothing. Empty means
    "not given" — that's the default for every optional field on the upload
    dialog (#36)."""
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        raise HTTPException(400, f"{label} must be a number")


@router.post("/api/files/upload", response_model=FileRead, status_code=201,
             dependencies=[Depends(require_operator)])
async def api_upload(file: UploadFile = File(...),
                     # Optional: where this upload should land (#36). All three
                     # omitted = the historical behaviour, a part derived from
                     # the file name and left unfiled.
                     part_id: str | None = Form(None),
                     part_name: str | None = Form(None),
                     folder_id: str | None = Form(None),
                     db: Session = Depends(get_db)):
    name = file.filename or "upload.gcode.3mf"
    if not name.lower().endswith(".3mf"):
        raise HTTPException(400, "Only .gcode.3mf files are accepted")
    part_ref = _form_int(part_id, "part_id")
    folder_ref = _form_int(folder_id, "folder_id")

    max_bytes = settings.max_upload_mb * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                413, f"File exceeds the {settings.max_upload_mb} MB upload limit")
        chunks.append(chunk)
    data = b"".join(chunks)

    try:
        return service.save_upload(db, name, data, part_id=part_ref,
                                   part_name=part_name, folder_id=folder_ref)
    except service.UploadTargetError as exc:
        raise HTTPException(400, str(exc))


@router.get("/api/files/{file_id}", dependencies=[Depends(require_operator)])
def api_get_file(file_id: int, db: Session = Depends(get_db)):
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    out = FileRead.model_validate(pf).model_dump()
    out["plates"] = service.plates_detail(pf)
    return out


@router.patch("/api/files/{file_id}", response_model=FileRead,
              dependencies=[Depends(require_operator)])
def api_update_file(file_id: int, data: FileUpdate, db: Session = Depends(get_db)):
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    if data.part_id is not None and not service.get_part(db, data.part_id):
        raise HTTPException(400, "Part not found")
    # A plate this file doesn't export becomes the default for every future
    # queue action on it, so it has to be refused here too, not just at the
    # point a job is created (#F16).
    if data.selected_plate is not None:
        problem = service.plate_error(pf, data.selected_plate)
        if problem:
            raise HTTPException(400, problem)
    return service.update_file(db, pf, data)


@router.delete("/api/files/{file_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete_file(file_id: int, confirm: bool = False,
                    db: Session = Depends(get_db)):
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    # Deleting the file deletes the prints queued from it. That is the right
    # outcome — the file they would print is going — but it used to happen in
    # silence behind a bare "Delete this file?", so a queue could lose ten runs
    # with nothing said and an approved request still claiming they were on it
    # (#F07). Name the number and get it agreed to.
    queued = service.queued_jobs_for_file(db, pf)
    if queued and not confirm:
        raise HTTPException(409, {
            "message": f"{queued} queued print{'s' if queued != 1 else ''} "
                       f"use{'' if queued != 1 else 's'} this file. Deleting it "
                       f"removes {'them' if queued != 1 else 'it'} from the queue.",
            "code": "file_has_queued_jobs",
            "queued": queued,
            "confirmable": True,
        })
    try:
        service.delete_file(db, pf)
    except service.FileInUseError as exc:
        raise HTTPException(409, str(exc))


@router.get("/api/files/{file_id}/analysis",
            dependencies=[Depends(require_operator)])
def api_analysis(file_id: int, plate: int | None = None,
                 db: Session = Depends(get_db)):
    """Everything readable out of the stored 3mf, for one plate (#47).

    The answer to "can I see what's in this file before I print it?": the plate's
    preview (see the thumbnail route), what's on it and how big, and the slicer
    settings it was exported with. Read from disk on demand — none of it is
    stored, because none of it is queried.
    """
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    if not pf.verified:
        # Nothing was parsed out of it, so there is nothing to show. The verify
        # error is the useful answer here, and the row already carries it.
        return {"ok": False, "error": pf.verify_error or "file failed verification",
                "file": _file_facts(pf), "plate": None, "plate_indexes": []}
    report = threemf.analyze(service.stored_path(pf), plate)
    return {
        "ok": report.ok,
        "error": report.error,
        "file": _file_facts(pf),
        "sliced_with": report.client_version,
        "printer_model_id": report.printer_model_id,
        "plate_indexes": report.plate_indexes,
        "plate": _plate_facts(report.plate),
    }


def _file_facts(pf) -> dict:
    return {"id": pf.id, "name": pf.original_filename, "verified": pf.verified,
            "size_bytes": pf.size_bytes, "plate_count": pf.plate_count,
            "selected_plate": pf.selected_plate,
            "quantity_per_print": pf.quantity_per_print,
            "uploaded_at": pf.uploaded_at, "sha256": pf.sha256}


def _plate_facts(plate) -> dict | None:
    """Serialize a PlateReport. Tuples become lists on the way to JSON anyway;
    they're spelled out here so the field names travel with them."""
    if plate is None:
        return None
    return {
        "index": plate.index,
        "prediction_s": plate.prediction_s,
        "weight_g": plate.weight_g,
        "object_count": plate.object_count,
        "objects": [{"name": o.name, "size_mm": o.size_mm,
                     "layer_height": o.layer_height} for o in plate.objects],
        "filaments": plate.filaments,
        "footprint_mm": plate.footprint_mm,
        "bed_footprint_mm": plate.bed_footprint_mm,
        "size_mm": plate.size_mm,
        "height_mm": plate.height_mm,
        "layers": plate.layers,
        "bed_type": plate.bed_type,
        "nozzle_mm": plate.nozzle_mm,
        "supports": plate.supports,
        # Presentation-ready pairs; the labels are the API's, not the page's, so
        # the settings sheet stays one list to add to.
        "settings": [{"label": label, "value": value}
                     for label, value in plate.settings],
        # The support profile, same shape, its own section (#51). Empty for a
        # plate with no supports — see threemf.support_settings.
        "support_settings": [{"label": label, "value": value}
                             for label, value in plate.support_settings],
        "fits": _fit_verdicts(plate.size_mm),
    }


def _fit_verdicts(size_mm) -> list[dict]:
    """Which printer models a part this size fits (#48).

    By model, not by printer: the answer is a property of the machine type, and
    listing it per model keeps it short when there are six of one kind.
    """
    if not size_mm:
        return []
    return [{"model": model, "volume_mm": volume,
             "fits": hardware.fits(model, size_mm)}
            for model, volume in sorted(hardware.BUILD_VOLUMES.items())]


@router.get("/api/files/{file_id}/thumbnail",
            dependencies=[Depends(require_operator)])
def api_thumbnail(file_id: int, plate: int | None = None,
                  db: Session = Depends(get_db)):
    """The plate's rendered preview. `plate` picks which one (#47) — a
    multi-plate export has a picture per plate and they are different prints."""
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    plates = service.plates_detail(pf)
    chosen = threemf.plate_of(plates, plate) or (plates[0] if plates else None)
    thumb = chosen.get("thumbnail") if chosen else None
    if not thumb:
        raise HTTPException(404, "No thumbnail")
    try:
        with zipfile.ZipFile(service.stored_path(pf)) as zf:
            # Capped like every other member read out of an uploaded zip (#58):
            # the name comes from inside the file too, so "it's only a preview"
            # is not a reason to read whatever it points at.
            png = read_member(zf, thumb, MAX_THUMBNAIL_BYTES)
    except (KeyError, OSError, zipfile.BadZipFile, MemberTooLarge):
        raise HTTPException(404, "Thumbnail not available")
    # no-cache: force revalidation so a re-uploaded/replaced file's preview never
    # shows a stale cached image. The frontend also appends a ?v=<sha> buster.
    return Response(png, media_type="image/png",
                    headers={"Cache-Control": "no-cache"})


@router.post("/api/files/{file_id}/transfer",
             dependencies=[Depends(require_operator)])
def api_transfer(file_id: int, req: TransferRequest, db: Session = Depends(get_db)):
    """Send the file to a printer's SD card over FTPS (blocking — threadpooled)."""
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    if not pf.verified:
        raise HTTPException(400, "File failed verification; refusing to transfer")
    printer = printer_service.get(db, req.printer_id)
    if not printer:
        raise HTTPException(404, "Printer not found")
    remote_name = pf.original_filename
    try:
        ftp_upload(printer.ip_address, printer.access_code,
                   str(service.stored_path(pf)), remote_name)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Transfer failed: {exc}")
    return {"ok": True, "remote_name": remote_name, "printer_id": printer.id}


# --- Folders API ---
# Operator throughout, including the read: the tree only exists to organize the
# file library, and /files is itself operator-only. A requester picks a part from
# /api/parts and never sees folders.
@router.get("/api/folders", response_model=list[FolderRead],
            dependencies=[Depends(require_operator)])
def api_list_folders(db: Session = Depends(get_db)):
    """Flat list; the client builds the tree from parent_id."""
    return service.list_folders(db)


@router.post("/api/folders", response_model=FolderRead, status_code=201,
             dependencies=[Depends(require_operator)])
def api_create_folder(data: FolderCreate, db: Session = Depends(get_db)):
    try:
        return service.create_folder(db, data)
    except service.FolderError as exc:
        raise HTTPException(400, str(exc))


@router.put("/api/folders/{folder_id}", response_model=FolderRead,
            dependencies=[Depends(require_operator)])
def api_update_folder(folder_id: int, data: FolderUpdate,
                      db: Session = Depends(get_db)):
    folder = service.get_folder(db, folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    try:
        return service.update_folder(db, folder, data)
    except service.FolderError as exc:
        raise HTTPException(400, str(exc))


@router.delete("/api/folders/{folder_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete_folder(folder_id: int, db: Session = Depends(get_db)):
    """Contents survive: parts become unfiled, sub-folders move up one level."""
    folder = service.get_folder(db, folder_id)
    if not folder:
        raise HTTPException(404, "Folder not found")
    service.delete_folder(db, folder)


# --- Parts API ---
# Requester-readable: the part list populates the request-submission form, and
# submitting a request is something every role (down to requester) may do.
@router.get("/api/parts", response_model=list[PartRead],
            dependencies=[Depends(require_requester)])
def api_list_parts(db: Session = Depends(get_db)):
    return service.list_parts(db)


@router.post("/api/parts", response_model=PartRead, status_code=201,
             dependencies=[Depends(require_operator)])
def api_create_part(data: PartCreate, db: Session = Depends(get_db)):
    if data.folder_id is not None and not service.get_folder(db, data.folder_id):
        raise HTTPException(400, "Folder not found")
    try:
        return service.create_part(db, data)
    except service.PartError as exc:
        raise HTTPException(409, str(exc))


@router.put("/api/parts/{part_id}", response_model=PartRead,
            dependencies=[Depends(require_operator)])
def api_update_part(part_id: int, data: PartUpdate, db: Session = Depends(get_db)):
    part = service.get_part(db, part_id)
    if not part:
        raise HTTPException(404, "Part not found")
    if data.folder_id is not None and not service.get_folder(db, data.folder_id):
        raise HTTPException(400, "Folder not found")
    # The name checks (blank, and the case-insensitive clash — compared by id, so
    # a pure re-capitalisation of this same part is allowed) live in the service
    # alongside the normalisation, so every caller gets them.
    try:
        return service.update_part(db, part, data)
    except service.PartError as exc:
        raise HTTPException(409, str(exc))


@router.delete("/api/parts/{part_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete_part(part_id: int, confirm: bool = False,
                    db: Session = Depends(get_db)):
    part = service.get_part(db, part_id)
    if not part:
        raise HTTPException(404, "Part not found")
    # Queued prints for this part would run and credit nothing once it's gone
    # (#F06). That is not something the old "its print history stops counting"
    # confirmation covered, so it is said out loud and agreed to separately.
    impact = service.part_delete_impact(db, part)
    if impact["queued_jobs"] and not confirm:
        n = impact["queued_jobs"]
        raise HTTPException(409, {
            "message": f"{n} print{'s' if n != 1 else ''} for this part "
                       f"{'are' if n != 1 else 'is'} still queued. Deleting it "
                       "now means they run and count towards nothing.",
            "code": "part_has_queued_jobs",
            "queued": n,
            "confirmable": True,
        })
    service.delete_part(db, part)
