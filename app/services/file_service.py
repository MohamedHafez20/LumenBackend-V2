import io
import uuid
import httpx
from app.core.config import get_settings
from app.services.ai_service import transcribe_audio, interpret_image

settings = get_settings()

AUDIO_TYPES    = {"audio/mpeg", "audio/mp3", "audio/mp4", "audio/x-m4a", "audio/m4a",
                  "audio/wav", "audio/x-wav", "audio/wave", "audio/webm", "audio/ogg"}
IMAGE_TYPES    = {"image/jpeg", "image/png", "image/webp"}
DOCUMENT_TYPES = {"application/pdf",
                  "application/msword",
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def detect_file_type(mime: str) -> str:
    if mime in AUDIO_TYPES:    return "AUDIO"
    if mime in IMAGE_TYPES:    return "IMAGE"
    if mime in DOCUMENT_TYPES: return "DOCUMENT"
    return "DOCUMENT"


async def upload_to_storage(data: bytes, name: str, mime: str, folder: str = "uploads") -> str | None:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in name)
    key = f"{folder}/{uuid.uuid4()}-{safe}"
    bucket = "lumen-attachments"
    url = f"{settings.supabase_url}/storage/v1/object/{bucket}/{key}"
    headers = {
        "apikey":        settings.supabase_service_key,
        "Authorization": f"Bearer {settings.supabase_service_key}",
        "Content-Type":  mime,
    }
    try:
        async with httpx.AsyncClient() as client:
            r = await client.post(url, content=data, headers=headers, timeout=30)
            r.raise_for_status()
        return f"{settings.supabase_url}/storage/v1/object/public/{bucket}/{key}"
    except Exception as e:
        print(f"[FileService] Storage upload failed: {e}")
        return None


async def extract_document_text(data: bytes, mime: str) -> str:
    if mime == "application/pdf":
        try:
            import PyPDF2
            reader = PyPDF2.PdfReader(io.BytesIO(data))
            text = "\n".join(p.extract_text() or "" for p in reader.pages).strip()
            if not text:
                return "[PDF contained no extractable text]"
            return text[:16000] + "\n...[truncated]" if len(text) > 16000 else text
        except Exception as e:
            print(f"[FileService] PDF error: {e}")
            return "[PDF could not be parsed]"
    try:
        from docx import Document
        doc = Document(io.BytesIO(data))
        text = "\n".join(p.text for p in doc.paragraphs if p.text.strip()).strip()
        return text[:16000] + "\n...[truncated]" if len(text) > 16000 else text
    except Exception as e:
        print(f"[FileService] DOCX error: {e}")
        return "[Word document could not be parsed]"


async def process_attachments(files: list[dict]) -> list[dict]:
    results = []
    for file in files:
        data       = file["data"]
        filename   = file["filename"]
        mime       = file["content_type"]
        ftype      = detect_file_type(mime)
        folder     = {"AUDIO": "audio", "IMAGE": "images", "DOCUMENT": "documents"}.get(ftype, "uploads")

        file_url = await upload_to_storage(data, filename, mime, folder)
        transcription = ai_interpretation = processing_error = None

        if ftype == "AUDIO":
            try:
                transcription = await transcribe_audio(data, filename, mime)
            except Exception as e:
                processing_error = f"Transcription failed: {e}"
                print(f"[FileService] {processing_error}")

        elif ftype == "IMAGE":
            try:
                ai_interpretation = await interpret_image(data, mime)
            except Exception as e:
                processing_error = f"Image analysis failed: {e}"
                print(f"[FileService] {processing_error}")

        elif ftype == "DOCUMENT":
            try:
                ai_interpretation = await extract_document_text(data, mime)
            except Exception as e:
                processing_error = f"Document extraction failed: {e}"
                print(f"[FileService] {processing_error}")

        results.append({
            "type":              ftype,
            "original_filename": filename,
            "file_url":          file_url,
            "transcription":     transcription,
            "ai_interpretation": ai_interpretation,
            "processing_error":  processing_error,
        })
    return results
