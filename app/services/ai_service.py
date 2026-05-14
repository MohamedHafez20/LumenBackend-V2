"""
Lumen AI Service — Pipeline v6
- All brief content comes exclusively from client input — no hardcoded strings.
- Groq 429 rate-limit: exponential back-off retry (up to 3 attempts).
- Synthesis fallback: if Groq strong model fails, fall back to Gemini.
- Empty extraction → brief marked partial, not filled with boilerplate.
"""

import re
import json
import asyncio
import textwrap
import time
from typing import Optional
from groq import AsyncGroq
import google.generativeai as genai

from app.core.config import get_settings
from app.core.db import get_setting

settings = get_settings()

CONFIDENCE_THRESHOLD = 0.45


# ── Key / model helpers ───────────────────────────────────────────────────────

async def _groq_key() -> str:
    return await get_setting("groq", settings.groq_api_key)

async def _gemini_key() -> str:
    return await get_setting("gemini", settings.gemini_api_key)

async def _fast_model() -> str:
    return await get_setting("groq_fast_model", settings.groq_fast_model)

async def _strong_model() -> str:
    return await get_setting("groq_strong_model", settings.groq_strong_model)

async def _gemini_model() -> str:
    return await get_setting("gemini_model_override", settings.gemini_model)


# ── Utilities ─────────────────────────────────────────────────────────────────

def _clean_json(raw: str) -> str:
    return re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", raw.strip()
        .removeprefix("```json").removeprefix("```").removesuffix("```").strip())


def _safe_parse(raw: str) -> Optional[dict]:
    try:
        return json.loads(_clean_json(raw))
    except Exception as e:
        print(f"[AI] JSON parse error: {e} | raw[:300]: {raw[:300]}")
        return None


def _clean_text(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text.replace("\r\n", "\n"))).strip()


def _compact_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\u0600-\u06FF]+", " ", _clean_text(text).lower()).strip()


def _unique_strings(items: list) -> list[str]:
    seen, out = set(), []
    for item in filter(None, items):
        text = _clean_text(
            item.get("text") or item.get("name") or item.get("description") or
            item.get("value") or "" if isinstance(item, dict) else str(item)
        )
        key = _compact_key(text)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _unique_by_topic(items: list) -> list[str]:
    seen, out = set(), []
    for item in filter(None, items):
        text = _clean_text(str(item))
        # Use first 8 words as dedup key (topic-level)
        key = " ".join(_compact_key(text).split()[:8])
        if not text or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _item_label(item) -> str:
    if isinstance(item, str):
        return item
    return item.get("name") or item.get("label") or item.get("description") or str(item)


def _value_of(field) -> Optional[str]:
    if not field:
        return None
    if isinstance(field, str):
        return field
    if isinstance(field, dict):
        if field.get("type") == "assumed":
            return None
        return field.get("value") or field.get("text") or None
    return None


BAD_METRICS = re.compile(
    r"(\d+%|increase.*by|reduce.*by|improve.*by|grow.*by|top \d|rank.*#?\d|conversion rate|bounce rate|loading speed)",
    re.I
)


def _sanitize_goals(goals: list) -> list[str]:
    return _unique_strings([g for g in goals if not BAD_METRICS.search(str(g))])


def _chunk_text(text: str, max_chars: int = 12000) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    chunks, buf = [], ""
    for para in text.split("\n\n"):
        if len(buf) + len(para) > max_chars:
            if buf:
                chunks.append(buf.strip())
            buf = para
        else:
            buf = (buf + "\n\n" + para).strip()
    if buf:
        chunks.append(buf.strip())
    return chunks


def _filter_confidence(items: list) -> list:
    return [i for i in items if
            (float(i.get("confidence", 1)) if isinstance(i, dict) else 1) >= CONFIDENCE_THRESHOLD]


# ── Groq call with rate-limit retry ──────────────────────────────────────────

async def _groq_call(model: str, system: str, user: str, max_tokens: int = 5000) -> str:
    """
    Call Groq with exponential back-off on 429 rate-limit errors.
    Retries up to 3 times with 10s / 30s / 60s waits.
    Raises on persistent failure so callers can fall back to Gemini.
    """
    key = await _groq_key()
    client = AsyncGroq(api_key=key)
    delays = [10, 30, 60]
    last_err = None
    for attempt, delay in enumerate([0] + delays):
        if delay:
            print(f"[AI] Groq rate-limit, waiting {delay}s before retry {attempt}...")
            await asyncio.sleep(delay)
        try:
            res = await client.chat.completions.create(
                model=model,
                temperature=0,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            return res.choices[0].message.content
        except Exception as e:
            err_str = str(e)
            last_err = e
            if "rate_limit_exceeded" in err_str or "429" in err_str:
                if attempt < len(delays):
                    continue  # retry
            raise  # non-rate-limit error → propagate immediately
    raise last_err


# ── Gemini text call (used as synthesis fallback) ─────────────────────────────

async def _gemini_text_call(prompt: str) -> str:
    key = await _gemini_key()
    model_name = await _gemini_model()
    genai.configure(api_key=key)
    fallback_models = [model_name, "gemini-2.0-flash", "gemini-1.5-flash"]
    last_err = None
    for m in dict.fromkeys(fallback_models):  # deduplicate while preserving order
        try:
            model = genai.GenerativeModel(m)
            response = await asyncio.to_thread(model.generate_content, prompt)
            return response.text
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"All Gemini models failed. Last: {last_err}")


# ── Audio transcription (Groq Whisper) ────────────────────────────────────────

async def transcribe_audio(data: bytes, filename: str, mime_type: str) -> str:
    key = await _groq_key()
    client = AsyncGroq(api_key=key)
    result = await client.audio.transcriptions.create(
        file=(filename, data, mime_type),
        model="whisper-large-v3",
        response_format="verbose_json",
        prompt=(
            "This may contain Arabic, English, or mixed Arabic-English project requirements. "
            "Preserve names, numbers, prices, dates, platforms, and feature wording exactly."
        ),
    )
    text = result.text.strip() if hasattr(result, "text") else ""
    if not text:
        raise ValueError("Groq transcription returned empty text")
    return text


# ── Image analysis (Gemini 6-stage pipeline) ──────────────────────────────────

IMAGE_ANALYSIS_PROMPT = textwrap.dedent("""
You are a visual analysis expert for software project requirement gathering.
Analyse this image through 6 stages:

STAGE 1 — Text Extraction:
Extract all visible text verbatim: labels, buttons, headings, placeholder text, error messages, menu items.

STAGE 2 — Marking Interpretation:
Identify annotations, arrows, circles, highlights, hand-drawn marks, sticky notes.

STAGE 3 — Reference Classification:
Classify the image: competitor product / existing system / mockup / whiteboard / screenshot / diagram / document.

STAGE 4 — UI/UX Intent:
Describe functional intent of any visible UI: forms, navigation, dashboards, states, workflows.

STAGE 5 — Confidence Tagging:
Tag each key observation as:
- [HIGH] = directly visible, no inference
- [MEDIUM] = reasonable inference from visible evidence
- [LOW] = speculative, limited evidence

STAGE 6 — Uncertainty Flagging:
List anything unclear, ambiguous, or requiring client confirmation.

CRITICAL RULES:
- NEVER confuse inference with fact
- NEVER invent requirements not visible in the image
- Preserve exact numbers, prices, names, and dates as seen
- Output structured text, not JSON
""")

IMAGE_FALLBACK_MODELS = ["gemini-2.0-flash", "gemini-1.5-flash"]


async def interpret_image(image_data: bytes, mime_type: str) -> str:
    key = await _gemini_key()
    model_name = await _gemini_model()
    genai.configure(api_key=key)

    models_to_try = list(dict.fromkeys([model_name] + IMAGE_FALLBACK_MODELS))
    last_error = None

    for attempt in models_to_try:
        try:
            model = genai.GenerativeModel(attempt)
            response = await asyncio.to_thread(
                model.generate_content,
                [IMAGE_ANALYSIS_PROMPT, {"mime_type": mime_type, "data": image_data}]
            )
            return response.text
        except Exception as e:
            err_str = str(e).lower()
            last_error = e
            if "does not support image" in err_str or "not supported" in err_str or "unsupported" in err_str:
                print(f"[AI] Model '{attempt}' does not support images, trying next...")
                continue
            raise

    raise RuntimeError(f"All Gemini models failed for image input. Last error: {last_error}")


# ── Voice cleanup ──────────────────────────────────────────────────────────────

VOICE_CLEANUP_SYSTEM = """You clean voice transcripts for project intake.
Return only cleaned transcript text.
Rules:
- Preserve Arabic, English, and mixed wording. Do not translate.
- Preserve every number, date, branch count, price, platform, feature, and proper noun.
- Remove only filler words and repeated stutters.
- Do not summarize, infer, reorder, or add information."""


async def _clean_voice_transcript(text: str) -> str:
    t = _clean_text(text)
    if not t or len(t) < 40:
        return t
    try:
        model = await _fast_model()
        return await _groq_call(model, VOICE_CLEANUP_SYSTEM, t, 1600)
    except Exception:
        return t  # if cleanup fails, use raw transcript


# ── Fact extraction ───────────────────────────────────────────────────────────

EXTRACT_SYSTEM = """You extract structured project facts from raw client input.
Return ONLY valid JSON, no preamble.

Rules:
- Only include things explicitly stated or strongly implied.
- Never invent budgets, timelines, or technical choices.
- Use type: "stated" or type: "assumed" for budget/deadline.
- "Maybe", "optional", "later" -> phase: "future" or "optional", not MVP.
- If the input is too short or unclear, return empty arrays — do NOT fabricate.

Return:
{
  "project_name": null,
  "core_problem": {"value": null, "type": "stated"},
  "budget": {"value": null, "type": "stated"},
  "deadline": {"value": null, "type": "stated"},
  "branches_count": {"value": null, "type": "stated"},
  "target_users": null,
  "features": [{"name": "", "description": "", "phase": "mvp|future|optional", "priority": "must|should|could", "confidence": 0.9}],
  "integrations": [{"name": "", "confidence": 0.9}],
  "payment_methods": [{"name": "", "confidence": 0.9}],
  "platforms": [{"name": "", "confidence": 0.9}],
  "user_roles": [{"name": "", "confidence": 0.9}],
  "admin_requirements": [{"description": "", "confidence": 0.9}],
  "technical_constraints": [{"description": "", "confidence": 0.9}],
  "languages_required": [{"name": "", "confidence": 0.9}],
  "design_preferences": [{"description": "", "confidence": 0.9}],
  "content_requirements": [{"description": "", "confidence": 0.9}],
  "open_questions": [],
  "risks": [],
  "verbatim_numbers": [],
  "verbatim_dates": [],
  "language": "Arabic|English|Mixed",
  "input_quality": "clear|messy|very_short"
}"""


async def _extract_facts(input_text: str) -> Optional[dict]:
    """Try Groq strong model first; fall back to Gemini on rate-limit."""
    prompt = f"Extract all facts from this client input:\n\n{input_text}"
    # Try Groq
    try:
        model = await _strong_model()
        raw = await _groq_call(model, EXTRACT_SYSTEM, prompt, 6000)
        return _safe_parse(raw)
    except Exception as e:
        if "rate_limit_exceeded" in str(e) or "429" in str(e):
            print(f"[AI] Groq rate-limited for extraction, falling back to Gemini...")
        else:
            print(f"[AI] Groq extraction error: {e}")

    # Gemini fallback
    try:
        full_prompt = f"{EXTRACT_SYSTEM}\n\nUser input:\n{prompt}"
        raw = await _gemini_text_call(full_prompt)
        return _safe_parse(raw)
    except Exception as e2:
        print(f"[AI] Gemini extraction fallback also failed: {e2}")
        return None


def _merge_facts(fact_sets: list) -> dict:
    merged = {}
    for facts in filter(None, fact_sets):
        for key in ["project_name", "core_problem", "budget", "deadline", "branches_count", "target_users"]:
            if not _value_of(merged.get(key)) and _value_of(facts.get(key)):
                merged[key] = facts[key]
        for key in ["features", "integrations", "payment_methods", "platforms", "user_roles",
                    "admin_requirements", "technical_constraints", "languages_required",
                    "design_preferences", "content_requirements", "open_questions", "risks",
                    "verbatim_numbers", "verbatim_dates"]:
            merged[key] = [*(merged.get(key) or []), *(facts.get(key) or [])]
        if not merged.get("language") or facts.get("language") == "Mixed":
            merged["language"] = facts.get("language", "English")
    return merged


def _build_deterministic(facts: dict) -> dict:
    """
    Build a brief purely from extracted facts.
    NOTHING is hardcoded — if a field has no extracted data it stays empty.
    """
    features = facts.get("features") or []
    # Filter by confidence
    confident_features = _filter_confidence(features)
    mvp = _unique_strings([_item_label(f) for f in confident_features if f.get("phase") == "mvp" or f.get("priority") == "must"])
    future = _unique_strings([_item_label(f) for f in confident_features if f.get("phase") == "future"])
    optional = _unique_strings([_item_label(f) for f in confident_features if f.get("phase") in ("optional", "unclear")])

    budget = _value_of(facts.get("budget"))
    deadline = _value_of(facts.get("deadline"))
    branches = _value_of(facts.get("branches_count"))
    core = _value_of(facts.get("core_problem"))
    target = facts.get("target_users")

    integrations = _unique_strings([_item_label(i) for i in (facts.get("integrations") or []) if _filter_confidence([i])])
    payments = _unique_strings([_item_label(i) for i in (facts.get("payment_methods") or []) if _filter_confidence([i])])
    platforms = _unique_strings([_item_label(i) for i in (facts.get("platforms") or []) if _filter_confidence([i])])
    constraints = _unique_strings([_item_label(i) for i in (facts.get("technical_constraints") or []) if _filter_confidence([i])])
    admin = _unique_strings([_item_label(i) for i in (facts.get("admin_requirements") or []) if _filter_confidence([i])])
    roles = _unique_strings([_item_label(i) for i in (facts.get("user_roles") or []) if _filter_confidence([i])])
    design = _unique_strings([_item_label(i) for i in (facts.get("design_preferences") or []) if _filter_confidence([i])])
    content = _unique_strings([_item_label(i) for i in (facts.get("content_requirements") or []) if _filter_confidence([i])])
    langs = _unique_strings([_item_label(i) for i in (facts.get("languages_required") or []) if _filter_confidence([i])])
    if langs:
        constraints.append(f"{', '.join(langs)} language support required")

    # Explicit facts: only real extracted values — never hardcoded placeholders
    explicit_facts = _unique_strings(list(filter(None, [
        f"Core need: {core}" if core else None,
        f"Target users: {target}" if target else None,
        f"Budget: {budget}" if budget else None,
        f"Deadline: {deadline}" if deadline else None,
        f"Branches/locations: {branches}" if branches else None,
        *[f"Number mentioned: {n}" for n in (facts.get("verbatim_numbers") or [])],
        *[f"Date mentioned: {d}" for d in (facts.get("verbatim_dates") or [])],
    ])))

    # Open questions come only from extraction — no hardcoded list
    open_q = _unique_strings(facts.get("open_questions") or [])

    # Ambiguities: extracted open questions first, then only specific gap-flags
    # that are actually relevant (checked against what we know)
    gap_ambiguities = []
    if not budget:
        gap_ambiguities.append("Budget range is not specified — needed for planning")
    if not deadline:
        gap_ambiguities.append("Target launch date not confirmed")
    if not payments and any(kw in (core or "").lower() for kw in ["shop", "store", "ecommerce", "payment", "sell", "order", "booking"]):
        gap_ambiguities.append("Payment gateway and accepted payment methods not confirmed")
    if not platforms:
        gap_ambiguities.append("Target platform (web, iOS, Android, or all) not specified")

    ambiguities = _unique_by_topic([*open_q, *gap_ambiguities])[:10]

    # Follow-up questions derived only from actual ambiguities
    questions = []
    for a in ambiguities:
        s = a.rstrip("?")
        # Generate a specific question from the ambiguity text
        questions.append(f"{s}?" if not s.endswith("?") else s)

    # Summary: built from real extracted content only
    summary_parts = list(filter(None, [
        core,
        f"Targeting: {target}." if target else None,
        f"Deadline: {deadline}." if deadline else None,
        f"Budget: {budget}." if budget else None,
        f"Across {branches} branches/locations." if branches else None,
    ]))
    summary = " ".join(summary_parts) if summary_parts else ""

    # Goals: derived from real data, no hardcoded filler
    goals = _sanitize_goals(list(filter(None, [
        f"Support {', '.join(roles)} user flows effectively" if roles else None,
        f"Integrate required services: {', '.join(integrations)}" if integrations else None,
        f"Available on {', '.join(platforms)}" if platforms else None,
        f"Accept payments via {', '.join(payments)}" if payments else None,
    ])))

    complexity = "high" if (len(mvp) >= 9 or len(admin) > 0 or len(integrations) >= 2) else (
        "medium" if (len(mvp) >= 4 or len(integrations) >= 1) else "low"
    )

    return {
        "project_title": _value_of(facts.get("project_name")) or "Project Brief",
        "summary": summary,
        "goals": goals,
        "explicit_facts": explicit_facts,
        "inferred_needs": [],
        "mvp_scope": mvp,
        "future_scope": future,
        "optional_ideas": optional,
        "technical_details": {
            "integrations": integrations,
            "payment_methods": payments,
            "platforms": platforms,
            "constraints": constraints,
            "admin_requirements": admin,
        },
        "business_details": {
            "budget": budget,
            "deadline": deadline,
            "branches": branches,
            "user_roles": roles,
        },
        "design_content_notes": _unique_strings([*design, *content]),
        "ambiguities": ambiguities,
        "follow_up_questions": _unique_by_topic(questions)[:10],
        "estimated_complexity": complexity,
        "suggested_timeline": None,
        "risks": _unique_strings(facts.get("risks") or [])[:8],
        "recommendations": [],
    }


SYNTHESIS_SYSTEM = """You write an agency-grade project brief from verified extraction JSON.
Return ONLY valid JSON — no preamble, no markdown fences.

CRITICAL RULES:
- Use ONLY facts present in the extraction JSON.
- NEVER invent KPIs, percentages, rankings, timelines, budgets, or technical choices.
- NEVER output placeholder arrays like ["platforms", "constraints", "integrations"] as literal strings.
- If a field has no extracted data, return an empty array [] or null — not example text.
- All strings in arrays must be actual project requirements, not field-name placeholders.
- Produce 4-8 ambiguities only for genuine scope gaps visible in the input.
- Separate MVP, future scope, and optional ideas based on evidence.

Return this exact shape:
{
  "project_title": "",
  "summary": "",
  "goals": [],
  "explicit_facts": [],
  "inferred_needs": [],
  "mvp_scope": [],
  "future_scope": [],
  "optional_ideas": [],
  "technical_details": {"integrations": [], "payment_methods": [], "platforms": [], "constraints": [], "admin_requirements": []},
  "business_details": {"budget": null, "deadline": null, "branches": null, "user_roles": []},
  "design_content_notes": [],
  "ambiguities": [],
  "follow_up_questions": [],
  "estimated_complexity": "low|medium|high",
  "suggested_timeline": null,
  "risks": [],
  "recommendations": []
}"""


async def _synthesize(facts: dict) -> Optional[dict]:
    """
    Try Groq strong model for synthesis; fall back to Gemini on rate-limit.
    Also sanitizes the result to remove any placeholder strings the model outputs.
    """
    prompt = json.dumps(facts, ensure_ascii=False)

    raw = None
    # Try Groq
    try:
        model = await _strong_model()
        raw = await _groq_call(model, SYNTHESIS_SYSTEM, prompt, 5000)
    except Exception as e:
        if "rate_limit_exceeded" in str(e) or "429" in str(e):
            print(f"[AI] Groq rate-limited for synthesis, falling back to Gemini...")
        else:
            print(f"[AI] Groq synthesis error: {e}")

    # Gemini fallback
    if raw is None:
        try:
            full_prompt = f"{SYNTHESIS_SYSTEM}\n\nExtraction JSON to synthesise:\n{prompt}"
            raw = await _gemini_text_call(full_prompt)
        except Exception as e2:
            print(f"[AI] Gemini synthesis fallback also failed: {e2}")
            return None

    parsed = _safe_parse(raw)
    if parsed:
        parsed = _sanitize_synthesis(parsed)
    return parsed


# Field names that the model sometimes outputs literally as array items
_PLACEHOLDER_PATTERNS = re.compile(
    r"^(platforms?|constraints?|integrations?|payment.?methods?|admin.?requirements?|"
    r"user.?roles?|features?|goals?|risks?|recommendations?|explicit.?facts?|"
    r"inferred.?needs?|mvp.?scope?|future.?scope?|optional.?ideas?|"
    r"design.?content.?notes?|ambiguities?|follow.?up.?questions?)$",
    re.I,
)


def _is_placeholder(s: str) -> bool:
    """True if the string looks like a field-name placeholder rather than real content."""
    return bool(_PLACEHOLDER_PATTERNS.match(s.strip()))


def _clean_list(lst) -> list:
    if not isinstance(lst, list):
        return []
    return [s for s in lst if isinstance(s, str) and s.strip() and not _is_placeholder(s)]


def _clean_dict_of_lists(d: dict) -> dict:
    if not isinstance(d, dict):
        return {}
    return {k: _clean_list(v) if isinstance(v, list) else v for k, v in d.items()}


def _sanitize_synthesis(b: dict) -> dict:
    """Remove placeholder strings the model sometimes emits as array items."""
    list_fields = [
        "goals", "explicit_facts", "inferred_needs", "mvp_scope", "future_scope",
        "optional_ideas", "design_content_notes", "ambiguities", "follow_up_questions",
        "risks", "recommendations",
    ]
    for f in list_fields:
        if f in b:
            b[f] = _clean_list(b[f])
    if "technical_details" in b:
        b["technical_details"] = _clean_dict_of_lists(b["technical_details"])
    if "business_details" in b and isinstance(b["business_details"], dict):
        bd = b["business_details"]
        if "user_roles" in bd:
            bd["user_roles"] = _clean_list(bd["user_roles"])
    return b


def _merge_briefs(ai: Optional[dict], det: dict) -> dict:
    b = ai or {}

    def merge_list(key, limit=None):
        merged = _unique_strings([*(b.get(key) or []), *(det.get(key) or [])])
        return merged[:limit] if limit else merged

    optional = merge_list("optional_ideas", 12)
    future = merge_list("future_scope", 12)
    goals = _sanitize_goals([*(b.get("goals") or []), *(det.get("goals") or [])])[:8]
    ambiguities = _unique_by_topic([*(b.get("ambiguities") or []), *(det.get("ambiguities") or [])])[:10]
    questions = _unique_by_topic([*(b.get("follow_up_questions") or []), *(det.get("follow_up_questions") or [])])[:10]

    bd_det = det.get("business_details") or {}
    bd_ai = b.get("business_details") or {}
    td_det = det.get("technical_details") or {}
    td_ai = b.get("technical_details") or {}

    # Summary: prefer AI synthesis if non-empty, else use deterministic
    summary = (b.get("summary") or "").strip() or det.get("summary", "")

    return {
        "project_title": b.get("project_title") or det["project_title"],
        "summary": summary,
        "goals": goals,
        "explicit_facts": merge_list("explicit_facts", 14),
        "inferred_needs": merge_list("inferred_needs", 8),
        "mvp_scope": merge_list("mvp_scope", 14),
        "future_scope": future,
        "optional_ideas": optional,
        "technical_details": {
            "integrations":       _unique_strings([*(td_ai.get("integrations") or []),    *(td_det.get("integrations") or [])]),
            "payment_methods":    _unique_strings([*(td_ai.get("payment_methods") or []), *(td_det.get("payment_methods") or [])]),
            "platforms":          _unique_strings([*(td_ai.get("platforms") or []),        *(td_det.get("platforms") or [])]),
            "constraints":        _unique_strings([*(td_ai.get("constraints") or []),      *(td_det.get("constraints") or [])]),
            "admin_requirements": _unique_strings([*(td_ai.get("admin_requirements") or []),*(td_det.get("admin_requirements") or [])]),
        },
        "business_details": {
            "budget":     bd_det.get("budget")   or bd_ai.get("budget"),
            "deadline":   bd_det.get("deadline") or bd_ai.get("deadline"),
            "branches":   bd_det.get("branches") or bd_ai.get("branches"),
            "user_roles": _unique_strings([*(bd_ai.get("user_roles") or []), *(bd_det.get("user_roles") or [])]),
        },
        "design_content_notes": merge_list("design_content_notes", 12),
        "ambiguities": ambiguities,
        "follow_up_questions": questions,
        "estimated_complexity": (
            b.get("estimated_complexity")
            if b.get("estimated_complexity") in ("low", "medium", "high")
            else det["estimated_complexity"]
        ),
        "suggested_timeline": b.get("suggested_timeline"),
        "risks": merge_list("risks", 8),
        "recommendations": _unique_strings(b.get("recommendations") or [])[:6],
    }


def _failed_brief() -> dict:
    return {
        "project_title": "Input could not be processed",
        "summary": "No usable text could be extracted. Please paste text or re-upload a clearer file.",
        "goals": [], "explicit_facts": [], "inferred_needs": [],
        "mvp_scope": [], "future_scope": [], "optional_ideas": [],
        "technical_details": {"integrations": [], "payment_methods": [], "platforms": [], "constraints": [], "admin_requirements": []},
        "business_details": {"budget": None, "deadline": None, "branches": None, "user_roles": []},
        "design_content_notes": [],
        "ambiguities": ["No usable client input was extracted"],
        "follow_up_questions": ["Please re-upload a clearer file or paste the text manually."],
        "estimated_complexity": "medium",
        "suggested_timeline": None,
        "risks": ["Brief cannot be grounded without readable input"],
        "recommendations": [],
        "input_failed": True,
    }


def _is_empty_brief(b: dict) -> bool:
    """True if the brief has no real content — all arrays empty and summary blank."""
    return (
        not b.get("summary") and
        not b.get("mvp_scope") and
        not b.get("goals") and
        not b.get("explicit_facts")
    )


async def generate_brief(
    raw_text: str = "",
    transcriptions: list = [],
    interpretations: list = [],
    document_texts: list = [],
) -> dict:
    cleaned = await asyncio.gather(*[_clean_voice_transcript(t) for t in transcriptions])

    parts = list(filter(None, [
        f"CLIENT TEXT:\n{raw_text}" if raw_text else None,
        f"VOICE TRANSCRIPTS:\n" + "\n---\n".join(cleaned) if cleaned else None,
        f"DOCUMENT CONTENT:\n" + "\n---\n".join(document_texts) if document_texts else None,
        f"IMAGE DESCRIPTIONS:\n" + "\n---\n".join(interpretations) if interpretations else None,
    ]))

    if not parts:
        return _failed_brief()

    combined = "\n\n===\n\n".join(parts)
    chunks = _chunk_text(combined)

    fact_sets = []
    for i, chunk in enumerate(chunks):
        try:
            facts = await _extract_facts(f"CHUNK {i+1}\n\n{chunk}")
            if facts:
                fact_sets.append(facts)
        except Exception as e:
            print(f"[AI] Extraction error chunk {i}: {e}")

    merged = _merge_facts(fact_sets)
    deterministic = _build_deterministic(merged)

    synthesized = None
    try:
        synthesized = await _synthesize(merged)
    except Exception as e:
        print(f"[AI] Synthesis error: {e}")

    result = _merge_briefs(synthesized, deterministic)

    # If everything is still empty (both Groq and Gemini failed completely),
    # mark as partial so the frontend can show a meaningful message
    if _is_empty_brief(result):
        result["input_failed"] = True
        result["summary"] = (
            "Brief generation was limited due to AI rate limits. "
            "Please try again in a few minutes or add more text input."
        )

    return result


REGEN_SYSTEM = """You are a senior project brief editor. Your job is to produce an improved version of a project brief by applying the client\'s corrections and answers.

INSTRUCTIONS:
1. Start from the PREVIOUS BRIEF provided — it is your base. Keep everything that was not criticised.
2. Apply every correction in the CLIENT FEEDBACK precisely and specifically. Do not ignore any feedback point.
3. Use the client\'s answers to fill in previously unknown information (budget, deadline, platform, payment methods, etc.).
4. If the client corrected the summary, rewrite the summary to reflect their correction.
5. If the client corrected goals, update the goals list accordingly.
6. Remove ambiguities and follow-up questions that the client has now answered.
7. Add any new requirements the client mentioned.
8. Never invent numbers, budgets, timelines, or technical choices not mentioned by the client.
9. Never output field names as values (e.g. do not write "platforms" inside the platforms array).
10. Return ONLY valid JSON — no markdown, no preamble.

Return this exact shape:
{
  "project_title": "",
  "summary": "",
  "goals": [],
  "explicit_facts": [],
  "inferred_needs": [],
  "mvp_scope": [],
  "future_scope": [],
  "optional_ideas": [],
  "technical_details": {"integrations": [], "payment_methods": [], "platforms": [], "constraints": [], "admin_requirements": []},
  "business_details": {"budget": null, "deadline": null, "branches": null, "user_roles": []},
  "design_content_notes": [],
  "ambiguities": [],
  "follow_up_questions": [],
  "estimated_complexity": "low|medium|high",
  "suggested_timeline": null,
  "risks": [],
  "recommendations": []
}"""


async def regenerate_brief(previous_brief: dict, combined_feedback: str) -> dict:
    """
    Regenerate a brief from the previous version content + structured client feedback.
    previous_brief: clean content dict (from _build_version_data)
    combined_feedback: labelled string of what the client said
    """
    user_prompt = (
        "PREVIOUS BRIEF:\n"
        + json.dumps(previous_brief, ensure_ascii=False)
        + "\n\nCLIENT FEEDBACK:\n"
        + combined_feedback
    )

    raw = None
    # Try Groq first
    try:
        model = await _strong_model()
        raw = await _groq_call(model, REGEN_SYSTEM, user_prompt, 6000)
    except Exception as e:
        if "rate_limit_exceeded" in str(e) or "429" in str(e):
            print("[AI] Groq rate-limited for regeneration, falling back to Gemini...")
        else:
            print(f"[AI] Regen Groq error: {e}")

    # Gemini fallback
    if raw is None:
        try:
            full_prompt = REGEN_SYSTEM + "\n\n" + user_prompt
            raw = await _gemini_text_call(full_prompt)
        except Exception as e2:
            print(f"[AI] Gemini regen fallback failed: {e2}")

    parsed = _safe_parse(raw) if raw else None
    if parsed:
        parsed = _sanitize_synthesis(parsed)
    # Merge: AI output wins on changed fields; previous_brief fills any gaps
    return _merge_briefs(parsed, previous_brief)
