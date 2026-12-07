"""Attachments: the shared upload helper used by the invoice, receipt and payout screens, and the download route."""

import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from cbs_portal.models.identity import User
from cbs_portal.security.rbac import current_user
from cbs_portal.services import attachments
from cbs_portal.web.deps import get_db

router = APIRouter()


async def handle_upload(request: Request, db: Session, user: User, entity_type: str,
                        entity_id: uuid.UUID, back: str) -> RedirectResponse:
    """Store the file sent in form field `file`, then return to the record's page."""
    max_bytes = request.app.state.attachment_max_bytes
    form = await request.form()
    upload = form.get("file")
    error = None
    if not isinstance(upload, UploadFile) or not upload.filename:
        error = "Choose a file to attach."
    else:
        try:
            attachments.check_upload(db, user, entity_type, entity_id)
            data = await upload.read(max_bytes + 1)
            attachments.upload(db, actor=user, entity_type=entity_type, entity_id=entity_id,
                               filename=upload.filename, data=data, max_bytes=max_bytes,
                               storage=request.app.state.storage)
        except ValueError as exc:
            db.rollback()
            error = str(exc)
    if error:
        return RedirectResponse(f"{back}?attach_error={quote(error)}#attachments", status_code=303)
    return RedirectResponse(f"{back}?saved=1#attachments", status_code=303)


@router.get("/attachments/{attachment_id}")
def download(request: Request, attachment_id: uuid.UUID, user: User = Depends(current_user),
             db: Session = Depends(get_db)) -> Response:
    attachment, data = attachments.download(db, actor=user, attachment_id=attachment_id,
                                            storage=request.app.state.storage)
    disposition = f"attachment; filename*=UTF-8''{quote(attachment.original_filename)}"
    return Response(
        content=data,
        media_type=attachment.content_type,
        headers={"Content-Disposition": disposition, "X-Content-Type-Options": "nosniff",
                 "Cache-Control": "private, no-store"},
    )
