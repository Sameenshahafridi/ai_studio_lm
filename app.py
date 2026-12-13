"""
Video Study Studio
------------------
Paste a YouTube / Facebook link (or upload a video) and get:
slides, notes, explanation, quiz and a mind map, generated with Gemini Flash.

Run locally:  streamlit run app.py
"""
from __future__ import annotations

import importlib
import importlib.util
import io
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

import streamlit as st

# --------------------------------------------------------------------------- #
# Self-healing dependency check.
# Normally Streamlit Cloud installs everything from requirements.txt. If that did not
# happen (file missing / misnamed / install failed), this installs the missing packages
# into a WRITABLE temp folder (the main environment is read-only on Streamlit Cloud).
# --------------------------------------------------------------------------- #
_LIBS_DIR = os.path.join(tempfile.gettempdir(), "studio_pylibs")
if os.path.isdir(_LIBS_DIR) and _LIBS_DIR not in sys.path:
    sys.path.append(_LIBS_DIR)  # appended, so already-installed packages keep priority

_CORE = {"pydantic": "pydantic>=2.6", "google.genai": "google-genai>=1.20"}
_OPTIONAL = {  # app still works without these (feature is disabled / has a fallback)
    "pptx": "python-pptx>=1.0",
    "yt_dlp": "yt-dlp",
    "youtube_transcript_api": "youtube-transcript-api>=1.0",
}


def _module_missing(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is None
    except (ImportError, ValueError):  # parent package (e.g. "google") not installed
        return True


def _pip_install(specs: list):
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
         "--no-cache-dir", "--upgrade", "--target", _LIBS_DIR, *specs],
        capture_output=True, text=True,
    )
    if _LIBS_DIR not in sys.path:
        sys.path.append(_LIBS_DIR)
    importlib.invalidate_caches()
    return proc


def _ensure_dependencies() -> None:
    missing = [spec for mod, spec in _CORE.items() if _module_missing(mod)]
    if missing:
        proc = _pip_install(missing)
        still = [spec for mod, spec in _CORE.items() if _module_missing(mod)]
        if still:
            st.set_page_config(page_title="Video Study Studio", page_icon="🎓")
            st.error("Could not install required packages: " + ", ".join(still))
            st.code((proc.stderr or proc.stdout)[-1500:] or "no pip output")
            st.info("Make sure `requirements.txt` (exact name) is in the root of your GitHub repo "
                    "next to app.py, then reboot the app. Python 3.12 is recommended.")
            st.stop()
    missing_opt = [spec for mod, spec in _OPTIONAL.items() if _module_missing(mod)]
    if missing_opt:
        _pip_install(missing_opt)  # best effort; failures just disable that feature


_ensure_dependencies()

from pydantic import BaseModel, Field  # noqa: E402

HAS_PPTX = not _module_missing("pptx")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
DEFAULT_MODEL = "gemini-3.7-flash"
FALLBACK_MODELS = ["gemini-3.6-flash", "gemini-2.5-flash"]
MAX_TRANSCRIPT_CHARS = 400_000  # keeps requests well inside Flash context limits
MAX_UPLOAD_MB = 200

st.set_page_config(page_title="Video Study Studio", page_icon="🎓", layout="wide")


# --------------------------------------------------------------------------- #
# Output schema (what Gemini must return)
# --------------------------------------------------------------------------- #
class Slide(BaseModel):
    title: str
    bullets: List[str] = Field(description="3-5 short bullet points")
    speaker_notes: str = ""


class QuizQuestion(BaseModel):
    question: str
    options: List[str] = Field(description="Exactly 4 answer options")
    answer_index: int = Field(description="0-based index of the correct option")
    explanation: str


class MindMapBranch(BaseModel):
    label: str
    children: List[str] = Field(description="2-5 short sub-topics")


class StudyPack(BaseModel):
    title: str
    summary: str = Field(description="2-3 sentence overview")
    explanation: str = Field(description="Clear markdown explanation of the video, for a beginner")
    notes: str = Field(description="Structured markdown study notes with headings and bullets")
    slides: List[Slide]
    quiz: List[QuizQuestion]
    mind_map_center: str
    mind_map: List[MindMapBranch]


SYSTEM_PROMPT = """You are an expert teacher and instructional designer.
From the video content provided, create a complete study pack.
Rules:
- Use ONLY information present in the video. Do not invent facts.
- Write in the same language as the video unless told otherwise.
- slides: {n_slides} slides. First slide is an intro, last is a summary/takeaways.
- quiz: {n_quiz} multiple-choice questions, exactly 4 options each, one correct answer,
  with a short explanation. Vary difficulty and shuffle the correct position.
- mind_map: 4-7 branches, each with 2-5 concise children (max 6 words each).
- notes and explanation must be markdown.
Return JSON only, matching the schema."""


# --------------------------------------------------------------------------- #
# Helpers: URLs / transcripts
# --------------------------------------------------------------------------- #
YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def extract_youtube_id(url: str) -> Optional[str]:
    m = YT_ID_RE.search(url or "")
    return m.group(1) if m else None


def is_facebook_url(url: str) -> bool:
    return bool(re.search(r"(facebook\.com|fb\.watch|fb\.com)/", url or "", re.I))


def fetch_youtube_transcript(video_id: str) -> str:
    """Return the transcript text or raise. Works with youtube-transcript-api v0.x and v1.x."""
    from youtube_transcript_api import YouTubeTranscriptApi

    if hasattr(YouTubeTranscriptApi, "fetch"):  # v1.x
        api = YouTubeTranscriptApi()
        try:
            fetched = api.fetch(video_id)  # best available language
        except Exception:
            transcripts = api.list(video_id)
            fetched = next(iter(transcripts)).fetch()
        parts = [getattr(s, "text", None) or s.get("text", "") for s in fetched]
    else:  # v0.x
        parts = [s["text"] for s in YouTubeTranscriptApi.get_transcript(video_id)]
    text = " ".join(p.strip() for p in parts if p).strip()
    if not text:
        raise ValueError("Empty transcript")
    return text


def download_video(url: str, out_dir: str) -> str:
    """Download a (small) video file with yt-dlp. Public videos only."""
    import yt_dlp

    opts = {
        "outtmpl": os.path.join(out_dir, "video.%(ext)s"),
        "format": "best[height<=480][ext=mp4]/best[height<=480]/worst[ext=mp4]/worst",
        "max_filesize": MAX_UPLOAD_MB * 1024 * 1024,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
    if not os.path.exists(path):
        raise FileNotFoundError("Download finished but the file was not found.")
    return path


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #
def get_api_key() -> Optional[str]:
    key = st.session_state.get("sidebar_key") or os.getenv("GEMINI_API_KEY")
    if not key:
        try:
            key = st.secrets.get("GEMINI_API_KEY")
        except Exception:
            key = None
    return key or None


def get_model_name() -> str:
    name = os.getenv("GEMINI_MODEL")
    if not name:
        try:
            name = st.secrets.get("GEMINI_MODEL")
        except Exception:
            name = None
    return name or DEFAULT_MODEL


def upload_to_gemini(client, path: str):
    """Upload a media file to the Gemini Files API and wait until it is ACTIVE."""
    from google.genai import types

    mime = mimetypes.guess_type(path)[0] or "video/mp4"
    f = client.files.upload(file=path, config=types.UploadFileConfig(mime_type=mime))
    deadline = time.time() + 600
    while getattr(f.state, "name", str(f.state)) == "PROCESSING":
        if time.time() > deadline:
            raise TimeoutError("Gemini took too long to process the video.")
        time.sleep(3)
        f = client.files.get(name=f.name)
    if getattr(f.state, "name", str(f.state)) != "ACTIVE":
        raise RuntimeError(f"Gemini could not process the file (state={f.state}).")
    return f


JSON_HINT = """Return ONLY one JSON object (no markdown fences, no commentary) with exactly these keys:
{"title": str, "summary": str, "explanation": str (markdown), "notes": str (markdown),
 "slides": [{"title": str, "bullets": [str], "speaker_notes": str}],
 "quiz": [{"question": str, "options": [str, str, str, str], "answer_index": int (0-3), "explanation": str}],
 "mind_map_center": str,
 "mind_map": [{"label": str, "children": [str]}]}"""


def parse_study_pack(text: str) -> StudyPack:
    """Parse model output into a StudyPack, tolerating code fences / surrounding text."""
    t = (text or "").strip()
    if not t:
        raise ValueError("Gemini returned an empty response")
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise
        data = json.loads(m.group(0))
    pack = StudyPack.model_validate(data)
    # drop malformed quiz questions instead of failing the whole run
    pack.quiz = [q for q in pack.quiz if len(q.options) >= 2 and 0 <= q.answer_index < len(q.options)]
    return pack


def _etext(e: Exception) -> str:
    return f"{type(e).__name__} {e}".lower()


def _is_fatal(e: Exception) -> bool:
    msg, code = _etext(e), getattr(e, "code", None)
    return code in (401, 403) or "api key" in msg or "api_key" in msg or "permission_denied" in msg


def _is_transient(e: Exception) -> bool:
    msg, code = _etext(e), getattr(e, "code", None)
    return code in (500, 502, 503, 504) or any(
        k in msg for k in ("internal", "unavailable", "overloaded", "deadline", "timed out", "timeout", "disconnected")
    )


def _skip_model(e: Exception) -> bool:
    msg, code = _etext(e), getattr(e, "code", None)
    return code in (404, 429) or any(
        k in msg for k in ("not found", "not supported", "deprecated", "resource_exhausted", "quota")
    )


def generate_study_pack(client, contents, n_slides: int, n_quiz: int, extra: str = "",
                        notify=None, sleep=time.sleep) -> StudyPack:
    """Call Gemini and return a validated StudyPack.

    Resilience strategy (per model, in order): structured-schema call -> plain JSON call.
    Each call is retried with back-off on temporary server errors (500/503...). If a model is
    missing or out of quota the next model is tried. Bad API keys fail immediately.
    """
    from google.genai import types

    def say(msg: str):
        if notify:
            notify(msg)

    system = SYSTEM_PROMPT.format(n_slides=n_slides, n_quiz=n_quiz)
    if extra:
        system += f"\nExtra instructions from the user: {extra}"
    tiers = [
        ("structured", types.GenerateContentConfig(
            system_instruction=system, response_mime_type="application/json",
            response_schema=StudyPack, temperature=0.4)),
        ("plain JSON", types.GenerateContentConfig(
            system_instruction=system + "\n\n" + JSON_HINT,
            response_mime_type="application/json", temperature=0.4)),
    ]
    primary = get_model_name()
    models = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    last_err: Optional[Exception] = None

    for model in models:
        skip_model = False
        for tier_name, cfg in tiers:
            for attempt in range(3):
                try:
                    resp = client.models.generate_content(model=model, contents=contents, config=cfg)
                    return parse_study_pack(getattr(resp, "text", None))
                except Exception as e:
                    last_err = e
                    if _is_fatal(e):
                        raise
                    if _skip_model(e):
                        say(f"`{model}` unavailable ({type(e).__name__}); trying another model…")
                        skip_model = True
                        break
                    if _is_transient(e) and attempt < 2:
                        say(f"Gemini had a temporary error on `{model}` ({tier_name}); retrying…")
                        sleep(2 * (attempt + 1))
                        continue
                    say(f"`{model}` ({tier_name}) failed: {type(e).__name__}; trying a simpler request…")
                    break  # next tier
            if skip_model:
                break
    raise RuntimeError(f"Gemini failed after retries on all models. Last error: {last_err}")


def build_contents(client, source_kind: str, payload, tmp_dir: str, status=None):
    """Return (contents, label) for Gemini based on the chosen input."""
    from google.genai import types

    def say(msg: str):
        if status is not None:
            status.write(msg)

    if source_kind == "text":
        return [f"VIDEO TRANSCRIPT:\n\n{payload[:MAX_TRANSCRIPT_CHARS]}"], "pasted transcript"

    if source_kind == "file":
        say("Uploading video to Gemini…")
        path = os.path.join(tmp_dir, payload["name"])
        Path(path).write_bytes(payload["bytes"])
        f = upload_to_gemini(client, path)
        return [f, "Analyse this video (audio and visuals)."], "uploaded file"

    url = payload
    yt_id = extract_youtube_id(url)
    if yt_id:
        try:
            say("Fetching YouTube transcript…")
            text = fetch_youtube_transcript(yt_id)
            return [f"VIDEO TRANSCRIPT:\n\n{text[:MAX_TRANSCRIPT_CHARS]}"], "YouTube transcript"
        except Exception as e:
            say(f"No transcript available ({type(e).__name__}). Asking Gemini to watch the video directly…")
            clean = f"https://www.youtube.com/watch?v={yt_id}"
            part = types.Part(file_data=types.FileData(file_uri=clean))
            return [part, "Analyse this video (audio and visuals)."], "YouTube video (Gemini)"

    if is_facebook_url(url) or url.startswith("http"):
        say("Downloading video…")
        path = download_video(url, tmp_dir)
        say("Uploading video to Gemini…")
        f = upload_to_gemini(client, path)
        return [f, "Analyse this video (audio and visuals)."], "downloaded video"

    raise ValueError("Please paste a valid YouTube or Facebook video link.")


# --------------------------------------------------------------------------- #
# Exporters
# --------------------------------------------------------------------------- #
def _dot_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def mind_map_to_dot(pack: StudyPack) -> str:
    colors = ["#4F46E5", "#059669", "#D97706", "#DC2626", "#7C3AED", "#0891B2", "#DB2777"]
    lines = [
        "digraph G {",
        '  graph [rankdir=LR, splines=true, nodesep=0.25, ranksep=0.7, bgcolor="transparent"];',
        '  node [shape=box, style="rounded,filled", fontname="Helvetica", fontcolor="white", margin="0.15,0.08"];',
        '  edge [color="#9CA3AF"];',
        f'  root [label="{_dot_escape(pack.mind_map_center or pack.title)}", fillcolor="#111827", fontsize=16];',
    ]
    for i, br in enumerate(pack.mind_map):
        c = colors[i % len(colors)]
        lines.append(f'  b{i} [label="{_dot_escape(br.label)}", fillcolor="{c}"];')
        lines.append(f"  root -> b{i};")
        for j, ch in enumerate(br.children):
            lines.append(
                f'  b{i}_{j} [label="{_dot_escape(ch)}", fillcolor="white", fontcolor="#111827", color="{c}"];'
            )
            lines.append(f"  b{i} -> b{i}_{j} [color=\"{c}\"];")
    lines.append("}")
    return "\n".join(lines)


def slides_to_pptx(pack: StudyPack) -> bytes:
    from pptx import Presentation
    from pptx.util import Pt

    prs = Presentation()
    prs.slide_width, prs.slide_height = 12192000, 6858000  # 16:9
    for s in pack.slides:
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = s.title
        body = slide.placeholders[1].text_frame
        body.clear()
        for k, b in enumerate(s.bullets):
            p = body.paragraphs[0] if k == 0 else body.add_paragraph()
            p.text = b
            p.font.size = Pt(24)
        if s.speaker_notes:
            slide.notes_slide.notes_text_frame.text = s.speaker_notes
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def pack_to_markdown(pack: StudyPack) -> str:
    out = [f"# {pack.title}", "", f"> {pack.summary}", "", "## Explanation", "", pack.explanation, "",
           "## Notes", "", pack.notes, "", "## Slides", ""]
    for i, s in enumerate(pack.slides, 1):
        out.append(f"### {i}. {s.title}")
        out += [f"- {b}" for b in s.bullets]
        out.append("")
    out.append("## Quiz\n")
    for i, q in enumerate(pack.quiz, 1):
        out.append(f"**Q{i}. {q.question}**")
        for k, o in enumerate(q.options):
            out.append(f"- {'ABCD'[k]}. {o}")
        ans = q.options[q.answer_index] if 0 <= q.answer_index < len(q.options) else "?"
        out.append(f"\n*Answer: {ans}* — {q.explanation}\n")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
def render_slides(pack: StudyPack):
    n = len(pack.slides)
    if n == 0:
        st.info("No slides were generated.")
        return
    idx = min(st.session_state.get("slide_idx", 0), n - 1)
    c1, c2, c3 = st.columns([1, 6, 1])
    if c1.button("◀ Prev", disabled=idx == 0, width="stretch"):
        idx -= 1
    if c3.button("Next ▶", disabled=idx >= n - 1, width="stretch"):
        idx += 1
    st.session_state["slide_idx"] = idx
    c2.progress((idx + 1) / n, text=f"Slide {idx + 1} of {n}")
    s = pack.slides[idx]
    with st.container(border=True):
        st.subheader(s.title)
        for b in s.bullets:
            st.markdown(f"- {b}")
    if s.speaker_notes:
        with st.expander("Speaker notes"):
            st.write(s.speaker_notes)
    if HAS_PPTX:
        st.download_button(
            "⬇️ Download slides (.pptx)",
            slides_to_pptx(pack),
            file_name="slides.pptx",
            mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )


def _reset_quiz(n: int):
    """Callback: runs before the next script run, so widget keys can be safely cleared."""
    for i in range(n):
        st.session_state.pop(f"q_{i}", None)
    st.session_state.pop("quiz_answers", None)


def render_quiz(pack: StudyPack):
    if not pack.quiz:
        st.info("No quiz was generated.")
        return
    with st.form("quiz_form"):
        for i, q in enumerate(pack.quiz):
            st.markdown(f"**{i + 1}. {q.question}**")
            st.radio("Choose one", q.options, index=None, key=f"q_{i}", label_visibility="collapsed")
        go = st.form_submit_button("Check answers")
    if go:  # capture answers in the same run the form is submitted
        st.session_state["quiz_answers"] = {
            i: st.session_state.get(f"q_{i}") for i in range(len(pack.quiz))
        }
    answers = st.session_state.get("quiz_answers")
    if answers is None:
        return
    score = 0
    for i, q in enumerate(pack.quiz):
        correct = q.options[q.answer_index] if 0 <= q.answer_index < len(q.options) else None
        ok = answers.get(i) == correct
        score += ok
        note = "Correct ✅" if ok else ("Not answered ⚠️" if answers.get(i) is None else "Incorrect ❌")
        (st.success if ok else st.error)(f"Q{i + 1}: {note} — answer: **{correct}**. {q.explanation}")
    st.metric("Score", f"{score} / {len(pack.quiz)}")
    st.button("Retake quiz", on_click=_reset_quiz, args=(len(pack.quiz),))


def main():
    st.title("🎓 Video Study Studio")
    st.caption("Turn any video into slides, notes, an explanation, a quiz and a mind map.")

    with st.sidebar:
        st.header("Settings")
        if not (os.getenv("GEMINI_API_KEY") or _secret("GEMINI_API_KEY")):
            st.text_input("Gemini API key", type="password", key="sidebar_key",
                          help="Get a free key at https://aistudio.google.com/apikey")
        else:
            st.success("API key loaded from environment/secrets")
        n_slides = st.slider("Number of slides", 5, 15, 8)
        n_quiz = st.slider("Number of quiz questions", 3, 15, 6)
        extra = st.text_area("Extra instructions (optional)", placeholder="e.g. Write in Urdu, focus on exam topics")
        st.caption(f"Model: `{get_model_name()}`")

    tab_link, tab_file, tab_text = st.tabs(["🔗 Video link", "📁 Upload video", "📝 Paste transcript"])
    payload = kind = None
    with tab_link:
        url = st.text_input("YouTube or Facebook video URL", placeholder="https://www.youtube.com/watch?v=…")
        if url.strip():
            kind, payload = "url", url.strip()
    with tab_file:
        up = st.file_uploader("Video or audio file", type=["mp4", "mov", "webm", "mkv", "avi", "mp3", "wav", "m4a"])
        if up is not None:
            if up.size > MAX_UPLOAD_MB * 1024 * 1024:
                st.error(f"File is larger than {MAX_UPLOAD_MB} MB.")
            else:
                kind, payload = "file", {"name": Path(up.name).name, "bytes": up.getvalue()}
    with tab_text:
        txt = st.text_area("Transcript", height=200,
                           placeholder="Paste the transcript here (useful if a link is blocked or private).")
        if txt.strip():
            kind, payload = "text", txt.strip()

    if st.button("✨ Generate study pack", type="primary"):
        key = get_api_key()
        if not key:
            st.error("Please add your Gemini API key in the sidebar.")
        elif not payload:
            st.error("Paste a link, upload a video or paste a transcript first.")
        else:
            from google import genai

            client = genai.Client(api_key=key)
            try:
                with st.status("Working…", expanded=True) as status, tempfile.TemporaryDirectory() as tmp:
                    contents, label = build_contents(client, kind, payload, tmp, status)
                    status.write(f"Generating study pack from {label}…")
                    pack = generate_study_pack(client, contents, n_slides, n_quiz, extra, notify=status.write)
                    status.update(label="Done!", state="complete", expanded=False)
                st.session_state.update(pack=pack, slide_idx=0)
                st.session_state.pop("quiz_answers", None)
                for k in [k for k in st.session_state if str(k).startswith("q_")]:
                    del st.session_state[k]
            except Exception as e:
                st.error(friendly_error(e))

    pack: Optional[StudyPack] = st.session_state.get("pack")
    if not pack:
        return
    st.divider()
    st.header(pack.title)
    st.info(pack.summary)
    t = st.tabs(["📑 Slides", "📝 Notes", "💡 Explanation", "❓ Quiz", "🧠 Mind map"])
    with t[0]:
        render_slides(pack)
    with t[1]:
        st.markdown(pack.notes)
    with t[2]:
        st.markdown(pack.explanation)
    with t[3]:
        render_quiz(pack)
    with t[4]:
        st.graphviz_chart(mind_map_to_dot(pack), width="stretch")
    st.download_button("⬇️ Download everything (.md)", pack_to_markdown(pack),
                       file_name="study_pack.md", mime="text/markdown")


def _secret(name: str):
    try:
        return st.secrets.get(name)
    except Exception:
        return None


def friendly_error(e: Exception) -> str:
    msg = str(e)
    low = msg.lower()
    if isinstance(e, ImportError):
        return ("An optional component (" + str(e)[:80] + ") is not installed. "
                "Use the Upload or Paste transcript tab, or reboot the app after fixing requirements.txt.")
    if "api key" in low or "permission" in low or "401" in low or "403" in low:
        return "Gemini rejected the API key. Check that it is correct and enabled."
    if "internal" in low or "500" in low or "503" in low or "unavailable" in low or "overloaded" in low:
        return ("Gemini had a temporary server problem and kept failing after several retries. "
                "Please try again in a minute. If it keeps happening, use the 'Paste transcript' tab, "
                "reduce the number of slides/questions, or set GEMINI_MODEL to another Flash model.")
    if "429" in low or "quota" in low or "resource_exhausted" in low:
        return "Gemini rate limit / quota reached. Wait a minute and try again."
    if "private" in low or "login" in low or "sign in" in low or "unsupported url" in low:
        return ("The video could not be downloaded (private, login-protected or blocked). "
                "Try the Upload tab, or paste the transcript.")
    return f"Something went wrong: {msg[:500]}"


main()
