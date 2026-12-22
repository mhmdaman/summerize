from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import asyncio
import httpx
import os
import json
import re
import time
import uuid
from dotenv import load_dotenv
from summarizer import extract_video_id, fetch_video_meta, fetch_transcript_data

load_dotenv()

app = FastAPI(title="YouTube Summarizer API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl:free"
FALLBACK_MODELS = [
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
]
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# In-memory background jobs for timeout-free polling on Render/mobile
JOBS: dict[str, dict] = {}
JOB_TTL_SECONDS = 1800


def _prune_old_jobs():
    cutoff = time.time() - JOB_TTL_SECONDS
    stale = [jid for jid, job in JOBS.items() if job.get("createdAt", 0) < cutoff]
    for jid in stale:
        JOBS.pop(jid, None)

# Nemotron 3 Ultra supports up to 1M tokens (~3.5M+ chars).
# A typical 1-hour YouTube video is ~45,000-75,000 chars (~12k-20k tokens),
# so it fits comfortably in a single request. Only chunk ultra-long streams.
SINGLE_PASS_CHAR_LIMIT = 300_000
CHUNK_SIZE_CHARS = 45_000
CHUNK_OVERLAP_CHARS = 1_500


class SummarizeRequest(BaseModel):
    url: str
    detail: str = "standard"
    mode: str = "normal"
    model: str | None = None
    manualTranscript: str | None = None


def _build_manual_transcript_info(raw_text: str) -> dict:
    # Strip timestamp lines like "0:12" or "1:02:45" copied from YouTube's transcript panel
    cleaned = re.sub(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\s*$", "", raw_text, flags=re.MULTILINE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    word_count = len(cleaned.split()) if cleaned else 0
    est_mins = round(word_count / 150) if word_count else 0
    return {
        "text": cleaned,
        "durationSeconds": est_mins * 60,
        "durationLabel": f"~{est_mins}m" if est_mins > 0 else "Pasted",
        "wordCount": word_count,
        "language": "manual",
        "isGenerated": False,
        "available": bool(cleaned),
    }


DETAIL_PROMPTS = {
    "brief": "2-3 sections with key concepts and 3 practice questions",
    "standard": "4-5 sections with examples, common mistakes and 5 practice questions",
    "deep": "6-8 detailed sections with step-by-step methods, common mistakes and 8 practice questions",
}

GATE_DETAIL_PROMPTS = {
    "brief": "3 focused sections, 1 worked-out problem per section, 4 formula sheet entries, 3 previous-year/GATE-style questions, and 4 GATE-level practice questions (mix of MCQ, MSQ, NAT)",
    "standard": "4-5 thorough sections, 1-2 detailed worked-out problems per section, 6-8 formula sheet entries, 5 previous-year/GATE-style questions, and 6 GATE-level practice questions (mix of MCQ, MSQ, NAT)",
    "deep": "6-8 comprehensive sections, detailed step-by-step worked-out problems in every subsection, 10+ formula sheet entries with traps/shortcuts, 8 previous-year/GATE-style questions, and 10 GATE-level practice questions (mix of MCQ, MSQ, NAT)",
}

DETAIL_MAX_TOKENS = {
    "brief": 2500,
    "standard": 4000,
    "deep": 6000,
}

GATE_DETAIL_MAX_TOKENS = {
    "brief": 3500,
    "standard": 5500,
    "deep": 8000,
}

SYSTEM_PROMPT = """You are an expert educational content writer. You convert YouTube video content (including long 1-hour+ lectures and live streams) into comprehensive, structured study documents like textbook notes.

Respond ONLY with a valid JSON object in this exact format:
{
  "title": "Topic title",
  "introduction": "2-3 sentence overview of what this topic covers",
  "sections": [
    {
      "heading": "Section heading",
      "subsections": [
        {
          "subheading": "Subsection heading",
          "content": "Clear concise explanation in bullet points or short paragraphs",
          "keyTerms": ["term: definition", "formula: explanation"],
          "example": "A simple real-world example or analogy to understand this concept",
          "mnemonic": "A memory trick or mnemonic to remember this (if applicable)",
          "examQuestion": "A quick exam-style question to test understanding of this subsection"
        }
      ]
    }
  ],
  "keyConceptsSummary": ["concept 1", "concept 2", "concept 3"],
  "commonMistakes": ["mistake 1", "mistake 2", "mistake 3"],
  "practiceQuestions": [
    {"q": "Question here?", "a": "Answer here"}
  ],
  "quickRevisionSummary": "5-6 sentence paragraph covering all key points for last-minute revision"
}

Rules:
- Cover the FULL video from beginning to end, not just the intro
- No timestamps, no casual speech, no fillers
- Language must be clear, concise, and exam-oriented
- Structure like a textbook chapter
- Use bullet points or short paragraphs for content
- Bold key terms, definitions, and formulas using **term** syntax
- Add examples, mnemonics, and analogies wherever helpful
- Add a quick exam-style question at the end of each subsection
- Output pure valid JSON only — no markdown fences, no commentary outside JSON."""


GATE_SYSTEM_PROMPT = """You are a top GATE (Graduate Aptitude Test in Engineering) mentor, textbook author, and problem solver. You convert YouTube lectures (including long 1-hour+ classes and live streams) into complete, beginner-friendly, GATE-exam-ready study documents.

Your document must fix the common weaknesses of AI summaries:
1. Do NOT only state definitions/formulas — ALWAYS explain WHY a concept works from first principles in simple beginner-friendly language.
2. Include REAL, detailed step-by-step worked-out numerical/conceptual problems (given data -> formula/concept -> every algebraic/logical step -> final answer -> exam shortcut).
3. Include a dedicated Formula & Trap Sheet with units, conditions, and common GATE traps.
4. Include Previous Year Questions (PYQs) relevant to the topic:
   - Only cite an exact GATE year (e.g., "GATE 2019") if you are genuinely confident it is accurate; otherwise label it "GATE-Style (PYQ Pattern)" — NEVER invent fake year tags.
   - Mix MCQ (single correct), MSQ (one or more correct), and NAT (numerical answer type).
   - Provide full step-by-step solutions for every PYQ and practice question, not one-line answers.

Respond ONLY with a valid JSON object in this exact format:
{
  "title": "Topic title (GATE Prep)",
  "introduction": "2-3 sentence overview of what this topic covers and why it is important for GATE",
  "sections": [
    {
      "heading": "Section heading",
      "subsections": [
        {
          "subheading": "Subsection heading",
          "content": "Clear, structured explanation covering definitions, rules, and edge cases",
          "whyItWorks": "Beginner-friendly intuition explaining WHY this concept or formula works (analogy + first-principles reasoning)",
          "keyTerms": ["**term**: definition", "**formula**: explanation with units/conditions"],
          "example": "A quick intuition example or real-world analogy",
          "workedExample": {
            "problem": "Full realistic GATE-level problem statement",
            "given": "List of given values/conditions",
            "steps": [
              "Step 1: Identify the concept/formula and why it applies",
              "Step 2: Substitute values and show intermediate calculations",
              "Step 3: Simplify carefully checking units and signs"
            ],
            "finalAnswer": "Exact final answer with units",
            "shortcut": "Time-saving GATE exam trick or sanity check (if applicable)"
          },
          "mnemonic": "A memory trick or mnemonic (if applicable)",
          "examQuestion": "A quick conceptual trap question GATE examiners love to ask here"
        }
      ]
    }
  ],
  "formulaSheet": [
    {
      "name": "Formula / Theorem name",
      "formula": "Clear formula expression",
      "whenToUse": "Conditions / assumptions where this formula applies",
      "trap": "Common sign/unit/boundary mistake students make in GATE"
    }
  ],
  "keyConceptsSummary": ["high-yield GATE takeaway 1", "takeaway 2"],
  "commonMistakes": ["GATE trap / common mistake 1", "mistake 2"],
  "previousYearQuestions": [
    {
      "year": "GATE 20XX or GATE-Style (PYQ Pattern)",
      "type": "MCQ | MSQ | NAT",
      "difficulty": "Easy | Medium | Hard",
      "question": "Complete exam-level question statement",
      "options": ["A) ...", "B) ...", "C) ...", "D) ..."],
      "answer": "Correct option(s) or exact numerical value/range",
      "solution": "Detailed step-by-step solution explaining every step and why distractors are wrong (for MCQ/MSQ)"
    }
  ],
  "practiceQuestions": [
    {
      "type": "MCQ | MSQ | NAT",
      "difficulty": "Easy | Medium | Hard",
      "q": "GATE-level practice problem",
      "options": ["A) ...", "B) ...", "C) ...", "D) ..."],
      "a": "Final answer followed by detailed step-by-step solution"
    }
  ],
  "quickRevisionSummary": "Concise last-minute GATE revision paragraph covering core concepts, formulas, traps, and problem-solving approach"
}

Rules:
- For NAT questions, set "options": []
- Write formulas in clean plain text / Unicode (e.g. √, Σ, π, α, β, ≤, ≥, ≠, ×, ÷, ^, /) — avoid LaTeX backslashes like \\frac or \\alpha inside JSON strings
- Cover the FULL video from beginning to end, not just the intro
- No timestamps, no casual speech, no fillers
- Bold key terms, formulas, and final results using **term** syntax
- Keep each field crisp and high-signal so the ENTIRE JSON (including Key Concepts, Quick Revision, PYQs, and Practice Questions) finishes cleanly without truncation
- Output pure valid JSON only — no markdown fences, no commentary outside JSON."""


def get_api_config(requested_model: str | None = None) -> tuple[str, str]:
    api_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not api_key or api_key == "your_key_here":
        raise HTTPException(
            status_code=500,
            detail="OPENROUTER_API_KEY is missing. Copy .env.example to .env and add your OpenRouter API key.",
        )
    model = (requested_model or os.getenv("OPENROUTER_MODEL") or DEFAULT_MODEL).strip()
    return api_key, model


def _repair_json_text(text: str) -> str:
    # Normalize smart/curly quotes that models sometimes emit inside JSON values
    repaired = text.replace("\u201c", "'").replace("\u201d", "'").replace("\u2018", "'").replace("\u2019", "'")
    # Remove trailing commas before } or ]
    repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
    # Escape stray backslashes that are not valid JSON escapes (common with math/LaTeX like \frac, \alpha, \sqrt)
    repaired = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", repaired)
    return repaired


def _balance_truncated_json(text: str) -> str:
    """Attempt to close open strings/brackets/braces if a response was truncated mid-JSON."""
    in_string = False
    escape = False
    stack = []
    for ch in text:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]" and stack and stack[-1] == ch:
            stack.pop()

    # If truncated inside a string, close the string and drop any dangling incomplete key/value
    out = text.rstrip()
    if in_string:
        out += '"'
    out = re.sub(r",\s*$", "", out)
    if stack:
        out += "".join(reversed(stack))
    return re.sub(r",\s*([}\]])", r"\1", out)


def extract_json_object(raw: str) -> dict:
    # Remove thinking blocks emitted by reasoning models if present
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    # If an unclosed <think> precedes the JSON object, strip up to the first {
    if "<think>" in cleaned and "{" in cleaned:
        cleaned = cleaned[cleaned.find("{"):]
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    candidates = [cleaned]
    if "{" in cleaned:
        from_brace = cleaned[cleaned.find("{"):]
        candidates.append(from_brace)
    json_match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if json_match:
        candidates.append(json_match.group(0))

    last_err = None
    for candidate in candidates:
        repaired = _repair_json_text(candidate)
        for attempt in (candidate, repaired, _balance_truncated_json(repaired)):
            try:
                parsed = json.loads(attempt, strict=False)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError as e:
                last_err = e

    raise last_err or json.JSONDecodeError("No JSON object found in model output", cleaned, 0)


def split_transcript(text: str, chunk_size: int = CHUNK_SIZE_CHARS, overlap: int = CHUNK_OVERLAP_CHARS) -> list[str]:
    chunks = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + chunk_size, length)
        if end < length:
            # Break on a whitespace boundary when possible
            space_idx = text.rfind(" ", start + chunk_size - 500, end)
            if space_idx != -1:
                end = space_idx
        chunks.append(text[start:end].strip())
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


async def call_openrouter(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    messages: list[dict],
    max_tokens: int,
    timeout: float = 65.0,
    json_mode: bool = False,
) -> tuple[str | dict, str]:
    models_to_try = [model] + [m for m in FALLBACK_MODELS if m != model]
    errors = []
    req_timeout = httpx.Timeout(timeout=timeout, connect=10.0)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:3000",
        "X-Title": "GrumpyDuck YouTube Summarizer",
    }

    for candidate_model in models_to_try:
        payload = {
            "model": candidate_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.3,
            # Disable slow hidden thinking tokens for massive speedup (5x-10x faster)
            "reasoning": {"enabled": False},
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        try:
            response = await client.post(OPENROUTER_URL, headers=headers, json=payload, timeout=req_timeout)
        except Exception as exc:
            err_msg = f"{candidate_model}: {type(exc).__name__}"
            errors.append(err_msg)
            print(f"[FALLBACK] Request error on {candidate_model}: {exc}")
            continue

        # Retry without optional parameters if a specific provider rejects them
        if response.status_code == 400:
            low_text = response.text.lower()
            retried = False
            if "reasoning" in low_text and "reasoning" in payload:
                payload.pop("reasoning", None)
                retried = True
            if json_mode and "response_format" in low_text and "response_format" in payload:
                payload.pop("response_format", None)
                retried = True
            if retried:
                try:
                    response = await client.post(OPENROUTER_URL, headers=headers, json=payload, timeout=req_timeout)
                except Exception as exc:
                    errors.append(f"{candidate_model}: {type(exc).__name__}")
                    continue

        try:
            data = response.json()
        except Exception:
            errors.append(f"{candidate_model}: invalid JSON HTTP {response.status_code}")
            continue

        if response.status_code >= 400 or "error" in data:
            err = data.get("error")
            if isinstance(err, dict):
                err_msg = err.get("message", response.text)
                raw_meta = (err.get("metadata") or {}).get("raw")
                if raw_meta:
                    err_msg = f"{err_msg} — {raw_meta}"
            else:
                err_msg = str(err or response.text)

            short_err = f"{candidate_model}: HTTP {response.status_code}"
            errors.append(short_err)
            last_error = f"OpenRouter error ({response.status_code}) on {candidate_model}: {err_msg}"
            # Fall back on provider outages / missing endpoints / degraded functions / rate limits
            if response.status_code in (400, 404, 429, 500, 502, 503, 504):
                print(f"[FALLBACK] {last_error}")
                continue
            raise HTTPException(status_code=502, detail=last_error)

        choices = data.get("choices") or []
        if not choices:
            errors.append(f"{candidate_model}: no choices")
            continue

        finish_reason = choices[0].get("finish_reason")
        content = choices[0].get("message", {}).get("content") or ""
        if not content.strip():
            errors.append(f"{candidate_model}: empty (finish={finish_reason})")
            continue

        if finish_reason == "length":
            print(f"[WARN] {candidate_model} hit max_tokens ({max_tokens}); response may be truncated.")

        if json_mode:
            try:
                parsed = extract_json_object(content.strip())
                return parsed, candidate_model
            except json.JSONDecodeError as e:
                print(f"[FALLBACK] Invalid JSON from {candidate_model} (len={len(content)}, finish={finish_reason}): {e}")
                print("HEAD:", content[:300])
                print("TAIL:", content[-300:])
                errors.append(f"{candidate_model}: bad JSON ({e.msg})")
                continue

        return content.strip(), candidate_model

    summary_err = " | ".join(errors) if errors else "All OpenRouter models failed."
    raise HTTPException(status_code=502, detail=f"All models failed: {summary_err}")


async def condense_long_transcript(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    title: str,
    transcript: str,
    on_progress=None,
) -> str:
    chunks = split_transcript(transcript)
    notes = []
    for idx, chunk in enumerate(chunks, start=1):
        if on_progress:
            pct = 35 + int(((idx - 1) / max(len(chunks), 1)) * 20)
            await on_progress(pct, f"Condensing transcript part {idx} of {len(chunks)}...")
        chunk_prompt = f"""You are taking thorough, structured notes on part {idx} of {len(chunks)} of a long YouTube lecture titled "{title}".
Preserve every key concept, definition, formula, example, method, and important warning in concise bullet points.
No filler, no timestamps.

Transcript part {idx}:
{chunk}"""
        chunk_note, _ = await call_openrouter(
            client=client,
            api_key=api_key,
            model=model,
            messages=[
                {"role": "system", "content": "Extract accurate, dense study notes from lecture transcripts."},
                {"role": "user", "content": chunk_prompt},
            ],
            max_tokens=3000,
            timeout=180.0,
        )
        notes.append(f"### Part {idx}/{len(chunks)}\n{chunk_note}")
    return "\n\n".join(notes)


def _sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


async def _run_summarize_pipeline(req: SummarizeRequest, emit) -> dict:
    await emit({"percent": 5, "stage": "Validating URL & API config..."})
    api_key, model = get_api_config(req.model)

    video_id = extract_video_id(req.url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="Invalid YouTube URL. Supported: watch?v=, youtu.be/, /live/, /shorts/, /embed/.",
        )

    detail_key = req.detail if req.detail in DETAIL_PROMPTS else "standard"
    mode_key = "gate" if (req.mode or "").strip().lower() == "gate" else "normal"
    is_gate = mode_key == "gate"

    system_prompt = GATE_SYSTEM_PROMPT if is_gate else SYSTEM_PROMPT
    detail_instruction = GATE_DETAIL_PROMPTS[detail_key] if is_gate else DETAIL_PROMPTS[detail_key]
    max_tokens = GATE_DETAIL_MAX_TOKENS[detail_key] if is_gate else DETAIL_MAX_TOKENS[detail_key]

    await emit({"percent": 15, "stage": "Fetching video info..."})
    meta = await fetch_video_meta(video_id)

    manual_text = (req.manualTranscript or "").strip()
    if manual_text:
        transcript_info = _build_manual_transcript_info(manual_text)
        transcript_text = transcript_info["text"]
        await emit({
            "percent": 35,
            "stage": f"Using pasted transcript ({transcript_info['wordCount']:,} words).",
        })
    else:
        await emit({"percent": 25, "stage": "Fetching full YouTube transcript..."})
        transcript_info = fetch_transcript_data(video_id)
        transcript_text = transcript_info["text"]

        if transcript_text:
            await emit({
                "percent": 35,
                "stage": f"Transcript loaded ({transcript_info['durationLabel']}, {transcript_info['wordCount']:,} words).",
            })
        else:
            await emit({
                "percent": 35,
                "stage": "No transcript found — generating from title & channel...",
            })

    async with httpx.AsyncClient() as client:
        used_chunking = False
        if transcript_text:
            if len(transcript_text) > SINGLE_PASS_CHAR_LIMIT:
                used_chunking = True
                chunks = split_transcript(transcript_text)
                notes = []
                for idx, chunk in enumerate(chunks, start=1):
                    pct = 35 + int(((idx - 1) / max(len(chunks), 1)) * 20)
                    await emit({
                        "percent": pct,
                        "stage": f"Condensing long transcript part {idx}/{len(chunks)}...",
                    })
                    chunk_prompt = f"""You are taking thorough, structured notes on part {idx} of {len(chunks)} of a long YouTube lecture titled "{meta['title']}".
Preserve every key concept, definition, formula, example, method, and important warning in concise bullet points.
No filler, no timestamps.

Transcript part {idx}:
{chunk}"""
                    chunk_note, _ = await call_openrouter(
                        client=client,
                        api_key=api_key,
                        model=model,
                        messages=[
                            {"role": "system", "content": "Extract accurate, dense study notes from lecture transcripts."},
                            {"role": "user", "content": chunk_prompt},
                        ],
                        max_tokens=3000,
                        timeout=65.0,
                    )
                    notes.append(f"### Part {idx}/{len(chunks)}\n{chunk_note}")
                condensed = "\n\n".join(notes)
                transcript_section = (
                    f"\n\nDetailed notes extracted across the full video "
                    f"({transcript_info['durationLabel']}, {transcript_info['wordCount']} words):\n{condensed}"
                )
            else:
                transcript_section = (
                    f"\n\nFull transcript ({transcript_info['durationLabel']}, "
                    f"{transcript_info['wordCount']} words):\n{transcript_text}"
                )
        else:
            transcript_section = (
                "\n\n(No transcript available — generate a helpful study guide based on the video title and channel.)"
            )

        mode_label = (
            "GATE Exam Preparation (with beginner intuition, step-by-step worked problems, formula sheet, PYQs, and GATE-level MCQ/MSQ/NAT practice)"
            if is_gate
            else "Normal Study Notes"
        )
        user_message = f"""Video: "{meta['title']}" by {meta['channel']}
URL: {req.url}
Mode: {mode_label}
Detail level: {detail_instruction}{transcript_section}

Generate the structured study document now as pure JSON."""

        ai_stage = (
            "Transcribinggg & building your GATE study pack ✨"
            if is_gate
            else "Transcribinggg & writing your notes ✨"
        )
        await emit({
            "percent": 55 if used_chunking else 45,
            "stage": ai_stage,
            "generating": True,
            "wordCount": transcript_info["wordCount"],
        })

        summary, used_model = await call_openrouter(
            client=client,
            api_key=api_key,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            max_tokens=max_tokens,
            timeout=75.0 if is_gate else 55.0,
            json_mode=True,
        )

    await emit({"percent": 95, "stage": "Finalizing study notes..."})
    return {
        "videoId": video_id,
        "mode": mode_key,
        "meta": meta,
        "thumbnail": f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg",
        "transcriptInfo": {
            "available": transcript_info["available"],
            "durationLabel": transcript_info["durationLabel"],
            "wordCount": transcript_info["wordCount"],
            "language": transcript_info["language"],
            "isGenerated": transcript_info["isGenerated"],
            "usedChunking": used_chunking,
            "reason": transcript_info.get("reason", ""),
            "model": used_model,
        },
        "summary": summary,
    }


@app.post("/summarize/start")
async def summarize_start(req: SummarizeRequest):
    _prune_old_jobs()
    get_api_config(req.model)
    if not extract_video_id(req.url):
        raise HTTPException(
            status_code=400,
            detail="Invalid YouTube URL. Supported: watch?v=, youtu.be/, /live/, /shorts/, /embed/.",
        )

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "createdAt": time.time(),
        "percent": 5,
        "stage": "Starting...",
        "generating": False,
        "wordCount": 0,
        "done": False,
        "error": None,
        "result": None,
    }

    async def emit(update: dict):
        job = JOBS.get(job_id)
        if job is not None:
            job.update(update)

    async def worker():
        try:
            result = await _run_summarize_pipeline(req, emit)
            await emit({"percent": 100, "stage": "Complete!", "generating": False, "done": True, "result": result})
        except HTTPException as exc:
            await emit({"done": True, "generating": False, "error": str(exc.detail)})
        except Exception as exc:
            await emit({"done": True, "generating": False, "error": f"Unexpected error: {exc}"})

    asyncio.create_task(worker())
    return {"jobId": job_id}


@app.get("/summarize/status/{job_id}")
async def summarize_status(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job expired or server restarted. Please click Summarize again.")
    return {k: v for k, v in job.items() if k != "createdAt"}


@app.post("/summarize/stream")
async def summarize_stream(req: SummarizeRequest):
    async def event_generator():
        try:
            yield _sse_event({"percent": 5, "stage": "Validating URL & API config..."})
            api_key, model = get_api_config(req.model)

            video_id = extract_video_id(req.url)
            if not video_id:
                yield _sse_event({
                    "error": "Invalid YouTube URL. Supported: watch?v=, youtu.be/, /live/, /shorts/, /embed/."
                })
                return

            detail_key = req.detail if req.detail in DETAIL_PROMPTS else "standard"
            mode_key = "gate" if (req.mode or "").strip().lower() == "gate" else "normal"
            is_gate = mode_key == "gate"

            system_prompt = GATE_SYSTEM_PROMPT if is_gate else SYSTEM_PROMPT
            detail_instruction = GATE_DETAIL_PROMPTS[detail_key] if is_gate else DETAIL_PROMPTS[detail_key]
            max_tokens = GATE_DETAIL_MAX_TOKENS[detail_key] if is_gate else DETAIL_MAX_TOKENS[detail_key]

            yield _sse_event({"percent": 15, "stage": "Fetching video info..."})
            meta = await fetch_video_meta(video_id)

            manual_text = (req.manualTranscript or "").strip()
            if manual_text:
                transcript_info = _build_manual_transcript_info(manual_text)
                transcript_text = transcript_info["text"]
                yield _sse_event({
                    "percent": 35,
                    "stage": f"Using pasted transcript ({transcript_info['wordCount']:,} words).",
                })
            else:
                yield _sse_event({"percent": 25, "stage": "Fetching full YouTube transcript..."})
                transcript_info = fetch_transcript_data(video_id)
                transcript_text = transcript_info["text"]

                if transcript_text:
                    yield _sse_event({
                        "percent": 35,
                        "stage": f"Transcript loaded ({transcript_info['durationLabel']}, {transcript_info['wordCount']:,} words).",
                    })
                else:
                    yield _sse_event({
                        "percent": 35,
                        "stage": "No transcript found — generating from title & channel...",
                    })

            async with httpx.AsyncClient() as client:
                used_chunking = False
                if transcript_text:
                    if len(transcript_text) > SINGLE_PASS_CHAR_LIMIT:
                        used_chunking = True
                        chunks = split_transcript(transcript_text)
                        notes = []
                        for idx, chunk in enumerate(chunks, start=1):
                            pct = 35 + int(((idx - 1) / max(len(chunks), 1)) * 20)
                            yield _sse_event({
                                "percent": pct,
                                "stage": f"Condensing long transcript part {idx}/{len(chunks)}...",
                            })
                            chunk_prompt = f"""You are taking thorough, structured notes on part {idx} of {len(chunks)} of a long YouTube lecture titled "{meta['title']}".
Preserve every key concept, definition, formula, example, method, and important warning in concise bullet points.
No filler, no timestamps.

Transcript part {idx}:
{chunk}"""
                            chunk_note, _ = await call_openrouter(
                                client=client,
                                api_key=api_key,
                                model=model,
                                messages=[
                                    {"role": "system", "content": "Extract accurate, dense study notes from lecture transcripts."},
                                    {"role": "user", "content": chunk_prompt},
                                ],
                                max_tokens=3000,
                                timeout=180.0,
                            )
                            notes.append(f"### Part {idx}/{len(chunks)}\n{chunk_note}")
                        condensed = "\n\n".join(notes)
                        transcript_section = (
                            f"\n\nDetailed notes extracted across the full video "
                            f"({transcript_info['durationLabel']}, {transcript_info['wordCount']} words):\n{condensed}"
                        )
                    else:
                        transcript_section = (
                            f"\n\nFull transcript ({transcript_info['durationLabel']}, "
                            f"{transcript_info['wordCount']} words):\n{transcript_text}"
                        )
                else:
                    transcript_section = (
                        "\n\n(No transcript available — generate a helpful study guide based on the video title and channel.)"
                    )

                mode_label = (
                    "GATE Exam Preparation (with beginner intuition, step-by-step worked problems, formula sheet, PYQs, and GATE-level MCQ/MSQ/NAT practice)"
                    if is_gate
                    else "Normal Study Notes"
                )
                user_message = f"""Video: "{meta['title']}" by {meta['channel']}
URL: {req.url}
Mode: {mode_label}
Detail level: {detail_instruction}{transcript_section}

Generate the structured study document now as pure JSON."""

                ai_stage = (
                    "Transcribinggg & building your GATE study pack ✨"
                    if is_gate
                    else "Transcribinggg & writing your notes ✨"
                )
                yield _sse_event({
                    "percent": 55 if used_chunking else 45,
                    "stage": ai_stage,
                    "generating": True,
                    "wordCount": transcript_info["wordCount"],
                })

                llm_task = asyncio.create_task(
                    call_openrouter(
                        client=client,
                        api_key=api_key,
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_message},
                        ],
                        max_tokens=max_tokens,
                        timeout=75.0 if is_gate else 55.0,
                        json_mode=True,
                    )
                )

                # Send frequent SSE keep-alive events so Render/mobile proxies don't drop streams
                while not llm_task.done():
                    await asyncio.wait([llm_task], timeout=5.0)
                    if not llm_task.done():
                        yield _sse_event({"heartbeat": True})

                summary, used_model = await llm_task

            yield _sse_event({"percent": 95, "stage": "Finalizing study notes..."})
            result = {
                "videoId": video_id,
                "mode": mode_key,
                "meta": meta,
                "thumbnail": f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg",
                "transcriptInfo": {
                    "available": transcript_info["available"],
                    "durationLabel": transcript_info["durationLabel"],
                    "wordCount": transcript_info["wordCount"],
                    "language": transcript_info["language"],
                    "isGenerated": transcript_info["isGenerated"],
                    "usedChunking": used_chunking,
                    "reason": transcript_info.get("reason", ""),
                    "model": used_model,
                },
                "summary": summary,
            }
            yield _sse_event({"percent": 100, "stage": "Complete!", "result": result})
        except HTTPException as exc:
            yield _sse_event({"error": str(exc.detail)})
        except Exception as exc:
            yield _sse_event({"error": f"Unexpected error: {exc}"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/summarize")
async def summarize(req: SummarizeRequest):
    api_key, model = get_api_config(req.model)

    video_id = extract_video_id(req.url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="Invalid YouTube URL. Supported: watch?v=, youtu.be/, /live/, /shorts/, /embed/.",
        )

    detail_key = req.detail if req.detail in DETAIL_PROMPTS else "standard"
    mode_key = "gate" if (req.mode or "").strip().lower() == "gate" else "normal"
    is_gate = mode_key == "gate"

    system_prompt = GATE_SYSTEM_PROMPT if is_gate else SYSTEM_PROMPT
    detail_instruction = GATE_DETAIL_PROMPTS[detail_key] if is_gate else DETAIL_PROMPTS[detail_key]
    max_tokens = GATE_DETAIL_MAX_TOKENS[detail_key] if is_gate else DETAIL_MAX_TOKENS[detail_key]

    meta = await fetch_video_meta(video_id)
    manual_text = (req.manualTranscript or "").strip()
    transcript_info = _build_manual_transcript_info(manual_text) if manual_text else fetch_transcript_data(video_id)
    transcript_text = transcript_info["text"]

    async with httpx.AsyncClient() as client:
        used_chunking = False
        if transcript_text:
            if len(transcript_text) > SINGLE_PASS_CHAR_LIMIT:
                used_chunking = True
                condensed = await condense_long_transcript(
                    client=client,
                    api_key=api_key,
                    model=model,
                    title=meta["title"],
                    transcript=transcript_text,
                )
                transcript_section = (
                    f"\n\nDetailed notes extracted across the full video "
                    f"({transcript_info['durationLabel']}, {transcript_info['wordCount']} words):\n{condensed}"
                )
            else:
                transcript_section = (
                    f"\n\nFull transcript ({transcript_info['durationLabel']}, "
                    f"{transcript_info['wordCount']} words):\n{transcript_text}"
                )
        else:
            transcript_section = (
                "\n\n(No transcript available — generate a helpful study guide based on the video title and channel.)"
            )

        mode_label = "GATE Exam Preparation (with beginner intuition, step-by-step worked problems, formula sheet, PYQs, and GATE-level MCQ/MSQ/NAT practice)" if is_gate else "Normal Study Notes"
        user_message = f"""Video: "{meta['title']}" by {meta['channel']}
URL: {req.url}
Mode: {mode_label}
Detail level: {detail_instruction}{transcript_section}

Generate the structured study document now as pure JSON."""

        summary, used_model = await call_openrouter(
            client=client,
            api_key=api_key,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            max_tokens=max_tokens,
            timeout=75.0 if is_gate else 55.0,
            json_mode=True,
        )

    return {
        "videoId": video_id,
        "mode": mode_key,
        "meta": meta,
        "thumbnail": f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg",
        "transcriptInfo": {
            "available": transcript_info["available"],
            "durationLabel": transcript_info["durationLabel"],
            "wordCount": transcript_info["wordCount"],
            "language": transcript_info["language"],
            "isGenerated": transcript_info["isGenerated"],
            "usedChunking": used_chunking,
            "reason": transcript_info.get("reason", ""),
            "model": used_model,
        },
        "summary": summary,
    }


@app.get("/health")
def health():
    model = (os.getenv("OPENROUTER_MODEL") or DEFAULT_MODEL).strip()
    key_set = bool((os.getenv("OPENROUTER_API_KEY") or "").strip()) and os.getenv("OPENROUTER_API_KEY") != "your_key_here"
    return {"status": "ok", "model": model, "apiKeyConfigured": key_set}


from pathlib import Path
from fastapi.staticfiles import StaticFiles

frontend = Path(__file__).resolve().parent / "frontend"
app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
