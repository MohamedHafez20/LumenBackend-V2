import uuid
import json
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from fastapi.responses import Response
from pydantic import BaseModel
from typing import Optional, List
from app.core.auth import get_current_user
from app.core.db import db_insert, db_select_one, db_select_many, db_update, db_delete, db_search_briefs
from app.services.ai_service import generate_brief, regenerate_brief
from app.services.file_service import process_attachments
from app.services.notify_service import notify_brief_confirmed, notify_brief_rejected, notify_brief_resent
from app.services.pdf_service import build_brief_pdf

router = APIRouter(prefix="/briefs", tags=["briefs"])


def _share_url(token: str) -> str:
    from app.core.config import get_settings
    return f"{get_settings().frontend_url}/p/{token}"


VERSION_SECTIONS = [
    "project_title", "summary", "goals", "explicit_facts", "inferred_needs",
    "mvp_scope", "future_scope", "optional_ideas", "ambiguities",
    "follow_up_questions", "design_content_notes", "risks", "recommendations",
    "technical_details", "business_details", "estimated_complexity", "suggested_timeline",
]

# FIX #4: Fields the client is NEVER allowed to see on the public share link
_PUBLIC_INTERNAL_FIELDS = {
    "technical_details", "business_details", "risks", "recommendations",
    "inferred_needs", "future_scope", "design_content_notes", "optional_ideas",
    "raw_text_input", "user_id", "dept_id", "client_feedback",
}

# FIX #2: Editable fields (subset of brief fields the studio user can patch)
_EDITABLE_FIELDS = {
    "summary", "goals", "follow_up_questions", "explicit_facts", "inferred_needs",
    "mvp_scope", "future_scope", "ambiguities", "design_content_notes",
    "risks", "recommendations",
}


def _build_version_data(brief: dict) -> dict:
    return {s: brief.get(s) for s in VERSION_SECTIONS}


def _compute_diff(old: dict, new: dict) -> list[dict]:
    all_keys = set(list(old.keys()) + list(new.keys()))
    diffs = []
    for key in sorted(all_keys):
        old_val = old.get(key)
        new_val = new.get(key)
        if old_val is None and new_val is not None:
            status = "ADDED"
        elif old_val is not None and new_val is None:
            status = "REMOVED"
        elif old_val != new_val:
            status = "CHANGED"
        else:
            status = "UNCHANGED"
        if status != "UNCHANGED":
            diffs.append({"section": key, "status": status, "old_value": old_val, "new_value": new_val})
    return diffs


async def _store_version(brief_id: str, version_number: int, version_data: dict,
                         client_feedback: str = None, per_section_feedback: dict = None):
    row = {"brief_id": brief_id, "version_number": version_number, "version_data": version_data, "client_feedback": client_feedback}
    if per_section_feedback:
        row["per_section_feedback"] = per_section_feedback
    await db_insert("brief_version", row)


async def _get_user_brief(brief_id: str, user: dict) -> dict:
    b = await db_select_one("brief", {"id": brief_id, "user_id": user["sub"]})
    if not b:
        raise HTTPException(404, "Brief not found")
    return b


# ── Studio routes ─────────────────────────────────────────────────────────────

@router.post("")
async def create_brief(
    client_name: str = Form(...),
    text_input: Optional[str] = Form(None),
    audio_files: List[UploadFile] = File(default=[]),
    image_files: List[UploadFile] = File(default=[]),
    document_files: List[UploadFile] = File(default=[]),
    user: dict = Depends(get_current_user),
):
    if user.get("role") not in ("user", "admin", "super_admin"):
        raise HTTPException(403, "Only studio users can create briefs")

    if len(audio_files) > 5:
        raise HTTPException(400, "Maximum 5 audio files allowed")
    if len(image_files) > 5:
        raise HTTPException(400, "Maximum 5 image files allowed")
    if len(document_files) > 5:
        raise HTTPException(400, "Maximum 5 document files allowed")

    files = []
    for uf in audio_files + image_files + document_files:
        if uf and uf.filename:
            data = await uf.read()
            files.append({"data": data, "filename": uf.filename, "content_type": uf.content_type})

    attachments = await process_attachments(files)

    for att in attachments:
        if att.get("processing_error"):
            err = att["processing_error"]
            fname = att.get("original_filename", "")
            raise HTTPException(422, f"{fname}: {err}")

    transcriptions  = [a["transcription"]     for a in attachments if a["type"] == "AUDIO"    and a["transcription"]]
    interpretations = [a["ai_interpretation"] for a in attachments if a["type"] == "IMAGE"    and a["ai_interpretation"]]
    document_texts  = [a["ai_interpretation"] for a in attachments if a["type"] == "DOCUMENT" and a["ai_interpretation"]]

    if not (text_input or "").strip() and any(a["type"] == "AUDIO" for a in attachments) and not transcriptions:
        raise HTTPException(422, "Audio transcription failed — please paste the text manually.")

    generated = await generate_brief(
        raw_text=text_input or "",
        transcriptions=transcriptions,
        interpretations=interpretations,
        document_texts=document_texts,
    )

    if generated.get("input_failed"):
        raise HTTPException(422, generated.get("summary", "Input could not be processed"))

    share_token = str(uuid.uuid4())
    dept_id = user.get("dept_id")

    brief_data = {
        "user_id":        user["sub"],
        "user_role":      user.get("role", "user"),
        "dept_id":        dept_id,
        "client_name":    client_name,
        "raw_text_input": text_input,
        "share_token":    share_token,
        "status":         "DRAFT",
        "current_version": 1,
        **_version_fields(generated, 1),
    }
    brief = await db_insert("brief", brief_data)

    version_data = _build_version_data(brief)
    await _store_version(brief["id"], 1, version_data)

    for att in attachments:
        att["brief_id"] = brief["id"]
        await db_insert("input_attachment", att)

    return {**brief, "share_url": _share_url(share_token)}


@router.get("")
async def list_briefs(q: Optional[str] = None, user: dict = Depends(get_current_user)):
    if q and q.strip():
        briefs = await db_search_briefs({"user_id": user["sub"]}, q.strip())
    else:
        briefs = await db_select_many("brief", {"user_id": user["sub"]})
    return [{**b, "share_url": _share_url(b["share_token"])} for b in briefs]


@router.get("/{brief_id}")
async def get_brief(brief_id: str, user: dict = Depends(get_current_user)):
    b = await _get_user_brief(brief_id, user)
    return {**b, "share_url": _share_url(b["share_token"])}


# FIX #2: PATCH endpoint — allows studio users to edit brief fields before sending
@router.patch("/{brief_id}")
async def edit_brief(brief_id: str, body: dict, user: dict = Depends(get_current_user)):
    """
    Partial update of editable brief fields.
    Only fields in _EDITABLE_FIELDS are accepted; others are silently ignored.
    """
    b = await _get_user_brief(brief_id, user)
    if b["status"] == "CONFIRMED":
        raise HTTPException(400, "Cannot edit a confirmed brief")

    # Only accept whitelisted editable fields
    allowed = {k: v for k, v in body.items() if k in _EDITABLE_FIELDS}
    if not allowed:
        raise HTTPException(400, "No editable fields provided")

    updated = await db_update("brief", {"id": brief_id}, allowed)
    return {**updated, "share_url": _share_url(updated["share_token"])}


@router.delete("/{brief_id}")
async def delete_brief(brief_id: str, user: dict = Depends(get_current_user)):
    await _get_user_brief(brief_id, user)
    await db_delete("brief", {"id": brief_id})
    return {"message": "Deleted"}


@router.post("/{brief_id}/regenerate")
async def regenerate(brief_id: str, user: dict = Depends(get_current_user)):
    b = await _get_user_brief(brief_id, user)
    if b["status"] != "NEEDS_REVISION":
        raise HTTPException(400, "Brief is not in NEEDS_REVISION state")

    versions = await db_select_many("brief_version", {"brief_id": brief_id}, order="version_number", desc=True)
    latest_version = versions[0] if versions else None

    # Collect per-section feedback (structured) from the latest version record
    per_section_feedback = {}
    if latest_version and latest_version.get("per_section_feedback"):
        pf = latest_version["per_section_feedback"]
        if isinstance(pf, str):
            try:
                pf = json.loads(pf)
            except Exception:
                pf = {}
        if isinstance(pf, dict):
            per_section_feedback = {k: v for k, v in pf.items() if v and str(v).strip()}

    # Build a clearly labelled feedback string so the AI knows what each part means
    FEEDBACK_LABELS = {
        "summary": "SUMMARY CORRECTION",
        "goals":   "GOALS CORRECTION",
        "missing": "CLIENT ANSWERS TO OPEN QUESTIONS",
        "extra":   "ADDITIONAL CONTEXT / CHANGES",
    }
    feedback_parts = []
    for key, text in per_section_feedback.items():
        if text and str(text).strip():
            label = FEEDBACK_LABELS.get(key, key.upper().replace("_", " "))
            feedback_parts.append("[" + label + "]\n" + str(text).strip())

    # Fall back to raw combined text if no structured feedback exists
    raw_feedback = (
        (latest_version.get("client_feedback") if latest_version else None)
        or b.get("client_feedback")
        or ""
    )
    if raw_feedback and raw_feedback.strip() and not feedback_parts:
        feedback_parts.append(raw_feedback.strip())

    combined_feedback = "\n\n".join(feedback_parts).strip()

    if not combined_feedback:
        raise HTTPException(400, "No client feedback found — brief cannot be regenerated without feedback")

    # Pass only content fields to AI — not raw DB metadata (id, user_id, share_token etc.)
    previous_brief = _build_version_data(b)

    generated = await regenerate_brief(previous_brief, combined_feedback)
    new_v = (b.get("current_version") or 1) + 1

    updated = await db_update("brief", {"id": brief_id}, {
        **_version_fields(generated, new_v),
        "client_feedback": None,
        "status": "DRAFT",
        "current_version": new_v,
    })

    version_data = _build_version_data(updated)
    await _store_version(brief_id, new_v, version_data)

    return updated

@router.post("/{brief_id}/resend")
async def resend(brief_id: str, user: dict = Depends(get_current_user)):
    b = await _get_user_brief(brief_id, user)
    await db_update("brief", {"id": brief_id}, {"status": "SENT"})
    # FIX #6: Only send ONE notification per resend action
    await notify_brief_resent(user["sub"], brief_id, b["client_name"])
    return {"message": "Brief resent", "share_url": _share_url(b["share_token"])}


@router.get("/{brief_id}/versions")
async def list_versions(brief_id: str, user: dict = Depends(get_current_user)):
    await _get_user_brief(brief_id, user)
    versions = await db_select_many("brief_version", {"brief_id": brief_id}, order="version_number", desc=True)
    result = []
    for v in versions:
        entry = {
            "id": v["id"],
            "version_number": v["version_number"],
            "client_feedback": v.get("client_feedback"),
            "per_section_feedback": v.get("per_section_feedback"),
            "created_at": v.get("created_at"),
        }
        vd = v.get("version_data")
        if vd:
            entry["version_data"] = json.loads(vd) if isinstance(vd, str) else vd
        result.append(entry)
    return result


@router.get("/{brief_id}/diff")
async def get_diff(brief_id: str, v1: int, v2: int, user: dict = Depends(get_current_user)):
    await _get_user_brief(brief_id, user)

    v1_record = await db_select_one("brief_version", {"brief_id": brief_id, "version_number": v1})
    v2_record = await db_select_one("brief_version", {"brief_id": brief_id, "version_number": v2})

    if not v1_record or not v2_record:
        raise HTTPException(404, "One or both versions not found")

    def _load_data(record):
        vd = record.get("version_data")
        return json.loads(vd) if isinstance(vd, str) else (vd or {})

    diffs = _compute_diff(_load_data(v1_record), _load_data(v2_record))
    return {"brief_id": brief_id, "from_version": v1, "to_version": v2, "changes": diffs, "change_count": len(diffs)}


@router.get("/{brief_id}/pdf")
async def export_pdf(brief_id: str, user: dict = Depends(get_current_user)):
    b = await _get_user_brief(brief_id, user)
    if b["status"] != "CONFIRMED":
        raise HTTPException(400, "Brief must be confirmed before PDF export")
    pdf_bytes = build_brief_pdf(b)
    safe = "".join(c if c.isalnum() else "_" for c in (b.get("client_name") or "brief"))[:40]
    return Response(pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="lumen-{safe}.pdf"'})


# ── Public client routes ───────────────────────────────────────────────────────

@router.get("/p/{token}")
async def public_view(token: str):
    """
    FIX #4: Strip ALL internal fields before returning to client.
    Only public-safe fields are exposed.
    """
    b = await db_select_one("brief", {"share_token": token})
    if not b:
        raise HTTPException(404, "Brief not found")
    # Remove every internal field — client must never see these
    return {k: v for k, v in b.items() if k not in _PUBLIC_INTERNAL_FIELDS}


@router.post("/p/{token}/confirm")
async def public_confirm(token: str):
    b = await db_select_one("brief", {"share_token": token})
    if not b:
        raise HTTPException(404, "Brief not found")
    if b["status"] == "CONFIRMED":
        raise HTTPException(400, "Already confirmed")
    from datetime import datetime, timezone
    await db_update("brief", {"id": b["id"]}, {
        "status": "CONFIRMED",
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
    })
    # FIX #6: Single notification call only
    await notify_brief_confirmed(b["user_id"], b["id"], b["client_name"])
    return {"message": "Brief confirmed. The studio has been notified."}


@router.post("/p/{token}/reject")
async def public_reject(token: str, body: dict = None):
    b = await db_select_one("brief", {"share_token": token})
    if not b:
        raise HTTPException(404, "Brief not found")
    if b["status"] == "CONFIRMED":
        raise HTTPException(400, "Brief already confirmed")

    summary = goals_feedback = missing = extra = legacy_feedback = None

    if body:
        summary = body.get("summary")
        goals_feedback = body.get("goals")
        missing = body.get("missing")
        extra = body.get("extra")
        legacy_feedback = body.get("feedback")

    structured = {k: v for k, v in {"summary": summary, "goals": goals_feedback, "missing": missing, "extra": extra}.items() if v}

    if not structured and not legacy_feedback:
        raise HTTPException(400, "Feedback is required (provide summary, goals, missing, and/or extra)")

    combined_text = legacy_feedback or ""
    if structured:
        parts = [f"[{k}]\n{v}" for k, v in structured.items()]
        combined_text = (combined_text + "\n\n" + "\n\n".join(parts)).strip()

    await db_update("brief", {"id": b["id"]}, {"status": "NEEDS_REVISION", "client_feedback": combined_text})

    versions = await db_select_many("brief_version", {"brief_id": b["id"]}, order="version_number", desc=True)
    if versions:
        latest = versions[0]
        await db_update("brief_version", {"id": latest["id"]}, {
            "per_section_feedback": structured or None,
            "client_feedback": combined_text,
        })

    # FIX #6: Single notification call only
    await notify_brief_rejected(b["user_id"], b["id"], b["client_name"])
    return {"message": "Feedback submitted. The studio will review and update the brief."}


# ── Notifications ──────────────────────────────────────────────────────────────

@router.get("/notifications/all")
async def get_notifications(user: dict = Depends(get_current_user)):
    all_notifs = await db_select_many("notifications", {"user_id": user["sub"]}, order="created_at", desc=True)
    return all_notifs[:50]


@router.get("/notifications/unread-count")
async def get_unread_count(user: dict = Depends(get_current_user)):
    all_notifs = await db_select_many("notifications", {"user_id": user["sub"]})
    unread = sum(1 for n in all_notifs if not n.get("is_read"))
    return {"unread_count": unread}


@router.post("/notifications/{notif_id}/read")
async def mark_read(notif_id: str, user: dict = Depends(get_current_user)):
    await db_update("notifications", {"id": notif_id, "user_id": user["sub"]}, {"is_read": True})
    return {"ok": True}


@router.post("/notifications/read-all")
async def mark_all_read(user: dict = Depends(get_current_user)):
    notifs = await db_select_many("notifications", {"user_id": user["sub"]})
    for n in notifs:
        if not n.get("is_read"):
            await db_update("notifications", {"id": n["id"]}, {"is_read": True})
    return {"ok": True, "marked": sum(1 for n in notifs if not n.get("is_read"))}


# ── Helper ────────────────────────────────────────────────────────────────────

def _version_fields(g: dict, v: int) -> dict:
    return {
        "current_version":     v,
        "project_title":       g.get("project_title", ""),
        "summary":             g.get("summary", ""),
        "goals":               g.get("goals", []),
        "ambiguities":         g.get("ambiguities", []),
        "follow_up_questions": g.get("follow_up_questions", []),
        "explicit_facts":      g.get("explicit_facts", []),
        "inferred_needs":      g.get("inferred_needs", []),
        "mvp_scope":           g.get("mvp_scope", []),
        "future_scope":        g.get("future_scope", []),
        "optional_ideas":      g.get("optional_ideas", []),
        "technical_details":   g.get("technical_details", {}),
        "business_details":    g.get("business_details", {}),
        "design_content_notes":g.get("design_content_notes", []),
        "risks":               g.get("risks", []),
        "recommendations":     g.get("recommendations", []),
        "estimated_complexity":g.get("estimated_complexity", "medium"),
        "suggested_timeline":  g.get("suggested_timeline"),
        "input_type":          "text+audio+image",
    }
