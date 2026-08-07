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
from files import service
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
    return service.update_file(db, pf, data)


@router.delete("/api/files/{file_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete_file(file_id: int, db: Session = Depends(get_db)):
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    try:
        service.delete_file(db, pf)
    except service.FileInUseError as exc:
        raise HTTPException(409, str(exc))


@router.get("/api/files/{file_id}/thumbnail",
            dependencies=[Depends(require_operator)])
def api_thumbnail(file_id: int, db: Session = Depends(get_db)):
    pf = service.get_file(db, file_id)
    if not pf:
        raise HTTPException(404, "File not found")
    plates = service.plates_detail(pf)
    thumb = plates[0].get("thumbnail") if plates else None
    if not thumb:
        raise HTTPException(404, "No thumbnail")
    try:
        with zipfile.ZipFile(service.stored_path(pf)) as zf:
            png = zf.read(thumb)
    except (KeyError, OSError, zipfile.BadZipFile):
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
    if service.get_part_by_name(db, data.name):
        raise HTTPException(409, "A part with that name already exists")
    if data.folder_id is not None and not service.get_folder(db, data.folder_id):
        raise HTTPException(400, "Folder not found")
    return service.create_part(db, data)


@router.put("/api/parts/{part_id}", response_model=PartRead,
            dependencies=[Depends(require_operator)])
def api_update_part(part_id: int, data: PartUpdate, db: Session = Depends(get_db)):
    part = service.get_part(db, part_id)
    if not part:
        raise HTTPException(404, "Part not found")
    # Compare by id, not name: the lookup is case-insensitive, so a pure
    # re-capitalisation ("bracket" -> "Bracket") finds this same part.
    if data.name:
        clash = service.get_part_by_name(db, data.name)
        if clash and clash.id != part.id:
            raise HTTPException(409, "A part with that name already exists")
    if data.folder_id is not None and not service.get_folder(db, data.folder_id):
        raise HTTPException(400, "Folder not found")
    return service.update_part(db, part, data)


@router.delete("/api/parts/{part_id}", status_code=204,
               dependencies=[Depends(require_operator)])
def api_delete_part(part_id: int, db: Session = Depends(get_db)):
    part = service.get_part(db, part_id)
    if not part:
        raise HTTPException(404, "Part not found")
    service.delete_part(db, part)
