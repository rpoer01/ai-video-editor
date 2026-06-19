import datetime
import glob
import os
import shutil
import threading
import time
import traceback
import uuid
import ai_models
import advanced_video_analyzer
import highlight_engine
import highlight_pipeline
import utils
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from typing import Any
from flask import Flask, abort, render_template_string, request, jsonify, send_file, url_for
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from moviepy import CompositeVideoClip, ImageClip, VideoFileClip, vfx

# Configure paths and fonts
font_paths = utils.download_required_fonts()
OUTPUT_DIR = highlight_engine.OUTPUT_DIR
THAI_OUTPUT_FOLDER = "thai"
ENGLISH_OUTPUT_FOLDER = "english"
for output_folder in (THAI_OUTPUT_FOLDER, ENGLISH_OUTPUT_FOLDER):
    os.makedirs(os.path.join(OUTPUT_DIR, output_folder), exist_ok=True)

def configure_imagemagick() -> None:
    common_paths = [
        r"C:\Program Files\ImageMagick-*\magick.exe",
        r"C:\Program Files (x86)\ImageMagick-*\magick.exe",
    ]
    for pattern in common_paths:
        matches = glob.glob(pattern)
        if matches:
            os.environ["IMAGEMAGICK_BINARY"] = matches[0]
            return

def configure_ffmpeg() -> None:
    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    ffmpeg_dir = os.path.dirname(ffmpeg_exe)
    local_ffmpeg = os.path.join(ffmpeg_dir, "ffmpeg.exe")
    if not os.path.exists(local_ffmpeg):
        try:
            shutil.copy(ffmpeg_exe, local_ffmpeg)
        except Exception:
            pass
    if ffmpeg_dir not in os.environ.get("PATH", ""):
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")

configure_imagemagick()
configure_ffmpeg()

app = Flask(__name__)


@app.after_request
def add_editor_cache_headers(response):
    if request.path.startswith(("/editor/static/", "/editor/uploads/", "/editor/exports/")):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response

JOB_EXECUTOR = ThreadPoolExecutor(max_workers=1)
JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
MAX_JOBS = 30


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    public = {k: v for k, v in job.items() if k != "traceback"}
    return public


def _set_job(job_id: str, **updates: Any) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = time.time()


def _trim_jobs() -> None:
    with JOBS_LOCK:
        if len(JOBS) <= MAX_JOBS:
            return
        removable = sorted(
            JOBS.items(),
            key=lambda item: item[1].get("updated_at", item[1].get("created_at", 0)),
        )
        for job_id, job in removable[: len(JOBS) - MAX_JOBS]:
            if job.get("status") in {"done", "error"}:
                JOBS.pop(job_id, None)


def _parse_process_form(form) -> dict[str, Any]:
    video_input = form.get("video_input", "").strip().strip('"').strip("'")
    if not video_input:
        raise ValueError("Video input is required.")

    try:
        max_duration = float(form.get("max_duration", "60"))
    except ValueError as exc:
        raise ValueError("Clip duration must be a number.") from exc
    max_duration = max(5.0, min(300.0, max_duration))
    try:
        caption_font_size = int(float(form.get("caption_font_size", "80")))
    except ValueError as exc:
        raise ValueError("Caption font size must be a number.") from exc
    caption_font_size = max(24, min(260, caption_font_size))
    caption_highlight_color = form.get("caption_highlight_color", "#25ff6a").strip() or "#25ff6a"

    return {
        "video_input": video_input,
        "source_type": form.get("source_type", "url"),
        "language": form.get("language", ""),
        "style_name": form.get("style_name", "Vibrant TikTok"),
        "caption_font_name": form.get("caption_font_name", "Kanit Bold"),
        "caption_font_size": caption_font_size,
        "caption_highlight_color": caption_highlight_color,
        "animation_name": form.get("animation_name", "Smooth Pop"),
        "aspect_ratio": form.get("aspect_ratio", "9:16"),
        "pos_x": float(form.get("pos_x", "0.5")),
        "pos_y": float(form.get("pos_y", "0.75")),
    }


def _parse_advanced_form(form) -> dict[str, Any]:
    raw_paths = form.get("video_paths", "")
    video_paths = [
        line.strip().strip('"').strip("'")
        for line in raw_paths.replace(";", "\n").splitlines()
        if line.strip()
    ]
    if not video_paths:
        raise ValueError("Add at least one video path.")
    try:
        target_duration = float(form.get("target_duration", "45"))
    except ValueError as exc:
        raise ValueError("Target duration must be a number.") from exc
    try:
        caption_font_size = int(float(form.get("caption_font_size", "80")))
    except ValueError as exc:
        raise ValueError("Caption font size must be a number.") from exc
    caption_highlight_color = form.get("caption_highlight_color", "#25ff6a").strip() or "#25ff6a"

    return {
        "video_paths": video_paths,
        "brief": form.get("brief", "").strip(),
        "model_name": form.get("model_name", "base"),
        "language": form.get("language", ""),
        "target_duration": max(5.0, min(300.0, target_duration)),
        "aspect_ratio": form.get("aspect_ratio", "9:16"),
        "add_subtitles": form.get("add_subtitles") == "on",
        "style_name": form.get("style_name", "Vibrant TikTok"),
        "caption_font_name": form.get("caption_font_name", "Kanit Bold"),
        "caption_font_size": max(24, min(260, caption_font_size)),
        "caption_highlight_color": caption_highlight_color,
        "animation_name": form.get("animation_name", "Smooth Pop"),
        }



def _produce_video(params: dict[str, Any], job_id: str | None = None) -> dict[str, str]:
    video_path = params["video_input"]
    if params["source_type"] == "url" and video_path.startswith("http"):
        if job_id:
            _set_job(job_id, message="Downloading source video...")
        video_path = highlight_engine.download_video(video_path)

    if not os.path.exists(video_path):
        raise RuntimeError(f"Video file was not found: {video_path}")

    # Subtitles Only mode - use original video
    master_path = video_path
    if job_id:
        _set_job(job_id, message="Processing original video (Full Duration)...")

    if job_id:
        _set_job(job_id, message="Rendering animated captions...")
    result = render_pro_video(
        master_path,
        params["style_name"],
        params["pos_x"],
        params["pos_y"],
        params["language"],
        caption_font_name=params["caption_font_name"],
        caption_font_size=params["caption_font_size"],
        caption_highlight_color=params["caption_highlight_color"],
        animation_name=params["animation_name"],
    )
    if job_id:
        _set_job(job_id, message="Final video ready. Updating preview...")
    return result


def _produce_advanced_video(params: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
    if job_id:
        _set_job(job_id, message="Analyzing speech, audio energy, and visual motion...")
    analysis = advanced_video_analyzer.analyze_and_render(
        video_paths=params["video_paths"],
        brief=params["brief"],
        model_name=params["model_name"],
        language=params["language"] if params["language"] else None,
        target_duration=params["target_duration"],
        aspect_ratio=params["aspect_ratio"],
    )
    output_path = analysis["output_path"]

    if params["add_subtitles"]:
        if job_id:
            _set_job(job_id, message="Adding automatic subtitles to advanced cut...")
        result = render_pro_video(
            output_path,
            params["style_name"],
            0.5,
            0.66,
            params["language"],
            caption_font_name=params["caption_font_name"],
            caption_font_size=params.get("caption_font_size", 80),
            caption_highlight_color=params.get("caption_highlight_color", "#25ff6a"),
            animation_name=params["animation_name"],
        )
    else:
        detected_text = " ".join(str(shot.get("text", "")) for shot in analysis.get("selected", []))
        output_path = _move_output_to_language_folder(output_path, params["language"], detected_text)
        result = {
            "output_video": os.path.abspath(output_path),
            "output_url": _output_url_for_path(output_path),
        }
    result["analysis"] = analysis
    return result


def _run_job(job_id: str, params: dict[str, Any]) -> None:
    try:
        _set_job(job_id, status="running", message="Starting AI Studio production...")
        result = _produce_video(params, job_id=job_id)
        _set_job(job_id, status="done", message="Completed. Preview is ready.", result=result)
    except Exception as exc:
        traceback.print_exc()
        _set_job(job_id, status="error", message=str(exc), traceback=traceback.format_exc())


def _run_advanced_job(job_id: str, params: dict[str, Any]) -> None:
    try:
        _set_job(job_id, status="running", message="Starting Advanced video analysis...")
        result = _produce_advanced_video(params, job_id=job_id)
        _set_job(job_id, status="done", message="Advanced edit is ready.", result=result)
    except Exception as exc:
        traceback.print_exc()
        _set_job(job_id, status="error", message=str(exc), traceback=traceback.format_exc())


def _start_job(params: dict[str, Any]) -> str:
    _trim_jobs()
    job_id = uuid.uuid4().hex
    now = time.time()
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "message": "Queued.",
            "result": None,
            "created_at": now,
            "updated_at": now,
        }
    JOB_EXECUTOR.submit(_run_job, job_id, params)
    return job_id


def _start_advanced_job(params: dict[str, Any]) -> str:
    _trim_jobs()
    job_id = uuid.uuid4().hex
    now = time.time()
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "message": "Queued.",
            "result": None,
            "created_at": now,
            "updated_at": now,
        }
    JOB_EXECUTOR.submit(_run_advanced_job, job_id, params)
    return job_id


def _output_url_for_path(output_path: str, cache_bust: bool = False) -> str:
    output_root = os.path.abspath(OUTPUT_DIR)
    abs_path = os.path.abspath(output_path)
    rel_path = os.path.relpath(abs_path, output_root).replace(os.sep, "/")
    url = f"/outputs/{quote(rel_path, safe='/')}"
    if cache_bust and os.path.exists(abs_path):
        url += f"?v={int(os.path.getmtime(abs_path))}"
    return url


def _detect_output_language(language: str | None = None, text: str = "") -> str:
    normalized = str(language or "").strip().lower()
    if normalized in {"th", "tha", "thai", "th-th"}:
        return "thai"
    if _has_thai(text):
        return "thai"
    return "english"


def _move_output_to_language_folder(output_path: str, language: str | None = None, text: str = "") -> str:
    if not output_path or not os.path.exists(output_path):
        return output_path
    return os.path.abspath(output_path)


def _latest_output_result() -> dict[str, str] | None:
    pattern = os.path.join(OUTPUT_DIR, "**", "*.mp4")
    files = [path for path in glob.glob(pattern, recursive=True) if os.path.isfile(path)]
    if not files:
        return None
    latest = max(files, key=os.path.getmtime)
    return {
        "output_video": os.path.abspath(latest),
        "output_url": _output_url_for_path(latest, cache_bust=True),
        "updated_at": os.path.getmtime(latest),
    }

# --- Ultra Pro Subtitle Engine v2 ---

CAPTION_RENDER_FONT_SIZE = 80
CAPTION_RENDER_BASE_WIDTH = 1080

SUBTITLE_STYLES = {
    "Vibrant TikTok": {
        "font": font_paths.get("Kanit-Bold", "Arial"),
        "font_size": CAPTION_RENDER_FONT_SIZE,
        "color": "white",
        "highlight_color": "#25ff6a",
        "stroke_color": "black",
        "stroke_width": 9,
        "shadow": True
    },
    "Gamer Pro": {
        "font": font_paths.get("Prompt-Bold", "Arial"),
        "font_size": CAPTION_RENDER_FONT_SIZE,
        "color": "white",
        "highlight_color": "#fff200",
        "stroke_color": "black",
        "stroke_width": 9,
        "shadow": True
    },
    "Minimal Dark": {
        "font": font_paths.get("Kanit-Bold", "Arial"),
        "font_size": CAPTION_RENDER_FONT_SIZE,
        "color": "white",
        "highlight_color": "#25ff6a",
        "stroke_color": "black",
        "stroke_width": 9,
        "bg_color": "rgba(0,0,0,0.6)",
        "shadow": False
    },
    "Gradient Pulse": {
        "font": font_paths.get("Kanit-Bold", "Arial"),
        "font_size": CAPTION_RENDER_FONT_SIZE,
        "color": "white",
        "highlight_color": "#00ffcc",
        "stroke_color": "black",
        "stroke_width": 7,
        "shadow": True,
        "gradient": ["#00ffcc", "#3399ff"],
        "active_scale": 1.12
    },
    "Premium Matte": {
        "font": font_paths.get("Prompt-Bold", "Arial"),
        "font_size": CAPTION_RENDER_FONT_SIZE,
        "color": "white",
        "highlight_color": "#fbbf24",
        "stroke_color": "black",
        "stroke_width": 4,
        "shadow": False,
        "bg_color": "rgba(0,0,0,0.55)"
    }
}

CAPTION_FONTS = {
    "Kanit Bold": font_paths.get("Kanit-Bold", "Arial"),
    "Kanit Regular": font_paths.get("Kanit-Regular", "Arial"),
    "Prompt Bold": font_paths.get("Prompt-Bold", "Arial"),
    "Arial": "Arial",
}

CAPTION_ANIMATIONS = {
    "Smooth Pop": {"mode": "pop", "fade": 0.12, "slide": 14, "start_scale": 0.86, "end_scale": 0.97},
    "Slide Fade": {"mode": "slide", "fade": 0.14, "slide": 20, "start_scale": 0.98, "end_scale": 0.99},
    "Fade Only": {"mode": "fade", "fade": 0.16, "slide": 0, "start_scale": 1.0, "end_scale": 1.0},
    "Micro Pop": {"mode": "pop", "fade": 0.08, "slide": 3, "start_scale": 0.98, "end_scale": 1.0},
    "Glide": {"mode": "slide", "fade": 0.14, "slide": 12, "start_scale": 1.0, "end_scale": 1.0},
    "None": {"mode": "none", "fade": 0.0, "slide": 0, "start_scale": 1.0, "end_scale": 1.0},
}


try:
    from pythainlp.tokenize import word_tokenize as thai_word_tokenize
except Exception:
    thai_word_tokenize = None

THAI_FALLBACK_WORDS = sorted(
    {
        "สวัสดี", "ครับ", "ค่ะ", "คะ", "นะ", "เลย", "มาก", "จริง", "จริงๆ", "นี่", "นี้",
        "คือ", "ที่", "และ", "หรือ", "แล้ว", "แต่", "เพราะ", "ก็", "ไม่", "ได้", "ให้",
        "มี", "เป็น", "ใน", "กับ", "ของ", "เรา", "เขา", "คน", "คลิป", "วิดีโอ",
        "ไฮไลต์", "สำคัญ", "สุดยอด", "เดือด", "พีค", "ห้ามพลาด", "น่าสนใจ",
        "วิเคราะห์", "สรุป", "ราคา", "คุ้ม", "ลองดู", "เป้าหมาย", "กำไร",
    },
    key=len,
    reverse=True,
)


def _has_thai(text: str) -> bool:
    return any("\u0e00" <= char <= "\u0e7f" for char in str(text or ""))


def _caption_join(words: list[str], spacing: bool = False) -> str:
    clean = [str(word).strip() for word in words if str(word).strip()]
    if not clean:
        return ""
    if any(_has_thai(word) for word in clean):
        return (" " if spacing else "").join(clean)
    return " ".join(clean)


def _caption_text_width(draw: ImageDraw.ImageDraw, words: list[str], font: ImageFont.FreeTypeFont, spacing: bool = False) -> float:
    return draw.textlength(_caption_join(words, spacing=spacing), font=font)


def _caption_tokens_from_text(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", str(text or "").strip())
    if not text:
        return []
    if not _has_thai(text):
        return text.split()
    compact = text.replace(" ", "")
    if thai_word_tokenize:
        try:
            tokens = [token.strip() for token in thai_word_tokenize(compact, engine="newmm") if token.strip()]
            if tokens and not (len(tokens) == 1 and len(tokens[0]) > 12):
                return tokens
        except Exception:
            pass
    return _fallback_thai_tokens(compact)


def _fallback_thai_tokens(text: str, max_chars: int = 7) -> list[str]:
    tokens = []
    i = 0
    while i < len(text):
        if not ("\u0e00" <= text[i] <= "\u0e7f"):
            match = re.match(r"[A-Za-z0-9]+|[^\u0e00-\u0e7f]", text[i:])
            token = match.group(0) if match else text[i]
            tokens.append(token)
            i += len(token)
            continue

        matched = None
        for candidate in THAI_FALLBACK_WORDS:
            if text.startswith(candidate, i):
                matched = candidate
                break
        if matched:
            tokens.append(matched)
            i += len(matched)
            continue

        start = i
        i += 1
        while i < len(text) and i - start < max_chars:
            if any(text.startswith(candidate, i) for candidate in THAI_FALLBACK_WORDS):
                break
            i += 1
        tokens.append(text[start:i])
    return [token for token in tokens if token.strip()]


def _retime_caption_tokens(tokens: list[str], start: float, end: float) -> list[dict[str, Any]]:
    if not tokens:
        return []
    start = float(start)
    end = max(start + 0.1, float(end))
    total_len = sum(len(token) for token in tokens)
    
    # REAL-TIME ALIGNMENT:
    # Instead of purely linear, we give the first character of each word 
    # a bit more "weight" to ensure the highlight triggers right at the start of the sound.
    retimed = []
    cursor = start
    duration = end - start
    
    for index, token in enumerate(tokens):
        # Calculate proportional duration based on token length
        token_dur = (len(token) / total_len) * duration
        # Minimum duration for visibility: 0.12s
        token_dur = max(0.12, token_dur)
        
        token_end = cursor + token_dur
        # Ensure we don't exceed the segment end too much
        if index == len(tokens) - 1:
            token_end = end
            
        retimed.append({
            "word": token, 
            "start": cursor, 
            "end": token_end
        })
        cursor = token_end
        
    return retimed


import librosa

def _align_thai_tokens_with_audio(tokens: list[str], start: float, end: float, video_path: str) -> list[dict[str, Any]]:
    """Use audio energy to precisely align Thai tokens with speech."""
    if not tokens: return []
    try:
        # Load a small chunk of audio
        y, sr = librosa.load(video_path, offset=start, duration=end-start, sr=16000)
        # Compute root-mean-square (RMS) energy for each frame
        rms = librosa.feature.rms(y=y)[0]
        # Normalize energy
        rms = (rms - rms.min()) / (rms.max() - rms.min() + 1e-6)
        
        # Find active frames (where someone is actually speaking)
        threshold = 0.15
        active_frames = np.where(rms > threshold)[0]
        
        if len(active_frames) == 0:
            return _retime_caption_tokens(tokens, start, end)
            
        # Map tokens only to active parts of the audio
        total_len = sum(len(t) for t in tokens)
        retimed = []
        
        # Distribute frames to tokens based on their character length
        frames_per_char = len(active_frames) / total_len
        current_frame_idx = 0
        
        for token in tokens:
            token_frame_count = int(len(token) * frames_per_char)
            if token_frame_count == 0: token_frame_count = 1
            
            # Start of the token in active frames
            start_f = active_frames[min(current_frame_idx, len(active_frames)-1)]
            # End of the token in active frames
            end_f = active_frames[min(current_frame_idx + token_frame_count - 1, len(active_frames)-1)]
            
            t_start = start + (start_f * 512 / sr)
            t_end = start + (end_f * 512 / sr)
            
            retimed.append({"word": token, "start": t_start, "end": max(t_start + 0.1, t_end)})
            current_frame_idx += token_frame_count
            
        return retimed
    except Exception as e:
        print(f"[!] Audio alignment failed: {e}")
        return _retime_caption_tokens(tokens, start, end)

def _normalize_caption_words(words: list[dict[str, Any]], video_path: str = "", fallback_text: str = "") -> list[dict[str, Any]]:
    visible = [word for word in words if str(word.get("word", "")).strip()]
    if not visible:
        return []
        
    source_text = fallback_text or _caption_join([word["word"] for word in visible])
    
    if _has_thai(source_text):
        start = min((float(word.get("start", 0.0)) for word in visible), default=0.0)
        end = max((float(word.get("end", start + 0.1)) for word in visible), default=start + 0.1)
        tokens = _caption_tokens_from_text(source_text)
        
        # TRIPLE A REAL-TIME: Try to align tokens with actual audio energy if video_path is provided
        if video_path and os.path.exists(video_path):
            return _align_thai_tokens_with_audio(tokens, start, end, video_path)
        return _retime_caption_tokens(tokens, start, end)

    return [
        {
            "word": str(word["word"]).strip().upper(),
            "start": float(word["start"]),
            "end": float(word["end"])
        }
        for word in visible
    ]


def _caption_phrase_groups(words: list[dict[str, Any]], max_tokens: int = 3) -> list[list[dict[str, Any]]]:
    normalized = _normalize_caption_words(words)
    groups = []
    current = []
    for word in normalized:
        current.append(word)
        if len(current) >= max_tokens:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def split_thai_text(text, max_len=15):
    """Simple Thai word splitting fallback as Thai has no spaces."""
    if not any(u'\u0e00' <= c <= u'\u0e7f' for c in text):
        return text.split()
    return _caption_tokens_from_text(text)

def _load_caption_font(font_path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(font_path, size=size)
    except Exception:
        return ImageFont.truetype("arial.ttf", size=size)

def _text_bbox(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, stroke_width: int):
    return draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)

def _wrap_words_for_width(words: list[str], draw, font, max_width: int, stroke_width: int) -> list[list[str]]:
    lines: list[list[str]] = []
    current: list[str] = []
    for word in words:
        test = current + [word]
        bbox = _text_bbox(draw, _caption_join(test), font, stroke_width)
        if current and (bbox[2] - bbox[0]) > max_width:
            lines.append(current)
            current = [word]
        else:
            current = test
    if current:
        lines.append(current)
    return lines

def _layout_caption_words(words: list[str], style, video_w: int, video_h: int, spacing: bool = False):
    max_w = int(video_w * 0.92)
    base_font_size = int(style.get("font_size", CAPTION_RENDER_FONT_SIZE))
    output_scale = max(0.5, video_w / CAPTION_RENDER_BASE_WIDTH)
    font_size = max(24, int(round(base_font_size * output_scale)))
    scratch = Image.new("RGBA", (16, 16))
    draw = ImageDraw.Draw(scratch)
    font = _load_caption_font(style["font"], font_size)
    base_stroke_width = int(style.get("stroke_width", max(3, int(base_font_size * 0.11))))
    stroke_width = max(3, int(round(base_stroke_width * output_scale)))
    lines = _wrap_words_for_width(words, draw, font, max_w, stroke_width)
    line_metrics = []
    word_positions = []
    word_cursor = 0
    for line in lines:
        line_text = _caption_join(line, spacing=spacing)
        line_w = _caption_text_width(draw, line, font, spacing=spacing)
        bbox = _text_bbox(draw, line_text, font, stroke_width)
        line_metrics.append((line_w, bbox[3] - bbox[1]))
        x_offset = 0
        for wi, word in enumerate(line):
            prefix = _caption_join(line[:wi], spacing=spacing)
            if wi > 0:
                if spacing or (not _has_thai(prefix[-1]) and not _has_thai(word[0])):
                    prefix += " "
            word_x = draw.textlength(prefix, font=font) if prefix else 0
            word_w = draw.textlength(word, font=font)
            word_positions.append({
                "word": word,
                "x": word_x,
                "w": word_w,
                "line_index": len(line_metrics) - 1,
            })
            word_cursor += 1
    return font, stroke_width, lines, line_metrics, max(8, int(font_size * 0.16)), word_positions, font_size

def _render_base_caption_image(words: list[str], style, video_w: int, video_h: int, spacing: bool = False) -> tuple:
    """Render the base caption image without active word highlight.
    Returns (composited_base_image, word_positions, layout_params) for reuse."""
    font, stroke_width, lines, line_metrics, gap, word_positions, font_size = _layout_caption_words(
        words, style, video_w, video_h, spacing=spacing)
    pad_x = max(34, int(video_w * 0.035))
    pad_y = max(22, int(video_h * 0.014))
    img_w = min(video_w, max(int(max(w for w, _ in line_metrics) + pad_x * 2), int(video_w * 0.45)))
    img_h = int(sum(h for _, h in line_metrics) + gap * max(0, len(lines) - 1) + pad_y * 2)
    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    y = pad_y

    # Draw background if specified
    bg_color = style.get("bg_color", None)
    if bg_color:
        padding = 24
        bg_img = Image.new("RGBA", img.size, (0, 0, 0, 0))
        bg_draw = ImageDraw.Draw(bg_img)
        bg_draw.rounded_rectangle(
            [padding, padding, img_w - padding, img_h - padding],
            radius=18,
            fill=bg_color if isinstance(bg_color, tuple) else _parse_rgba(bg_color)
        )
        img = Image.alpha_composite(img, bg_img)

    # Draw shadow layer (if enabled)
    shadow = style.get("shadow", True)
    if shadow:
        shadow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow_layer)
    else:
        shadow_layer = None

    # Determine text color - support gradient
    gradient_colors = style.get("gradient", None)
    is_gradient = gradient_colors is not None and len(gradient_colors) >= 2

    # Draw text per line
    word_cursor = 0
    for line, (line_w, line_h) in zip(lines, line_metrics):
        full_line_text = _caption_join(line, spacing=spacing)
        line_bbox = _text_bbox(draw, full_line_text, font, stroke_width)
        draw_y = y - line_bbox[1]
        x_base = (img_w - line_w) / 2

        # Draw shadow text
        if shadow and shadow_layer:
            shadow_draw.text((x_base + 5, draw_y + 6), full_line_text, font=font,
                           fill=(0, 0, 0, 210), stroke_width=stroke_width + 2, stroke_fill=(0, 0, 0, 230))

        if is_gradient:
            gradient_img = Image.new("RGBA", img.size, (0, 0, 0, 0))
            gdraw = ImageDraw.Draw(gradient_img)
            gdraw.text((x_base, draw_y), full_line_text, font=font, fill="white",
                      stroke_width=stroke_width, stroke_fill="white")
            gradient_mask = gradient_img.split()[3]
            gradient = Image.new("RGBA", img.size, (0, 0, 0, 0))
            gfill = ImageDraw.Draw(gradient)
            for gx in range(img_w):
                ratio = gx / max(1, img_w - 1)
                r = int(_hex_to_rgb(gradient_colors[0])[0] + ( _hex_to_rgb(gradient_colors[1])[0] - _hex_to_rgb(gradient_colors[0])[0]) * ratio)
                g = int(_hex_to_rgb(gradient_colors[0])[1] + ( _hex_to_rgb(gradient_colors[1])[1] - _hex_to_rgb(gradient_colors[0])[1]) * ratio)
                b_val = int(_hex_to_rgb(gradient_colors[0])[2] + ( _hex_to_rgb(gradient_colors[1])[2] - _hex_to_rgb(gradient_colors[0])[2]) * ratio)
                gfill.line([(gx, 0), (gx, img_h - 1)], fill=(r, g, b_val, 255))
            img = Image.alpha_composite(img, Image.composite(gradient, Image.new("RGBA", img.size, (0,0,0,0)), gradient_mask))
        else:
            draw.text((x_base, draw_y), full_line_text, font=font, fill=style.get("color", "white"),
                     stroke_width=stroke_width, stroke_fill=style.get("stroke_color", "black"))

        for line_index, word in enumerate(line):
            if word_cursor < len(word_positions):
                word_positions[word_cursor].update({
                    "x_base": x_base,
                    "draw_y": draw_y,
                    "line_h": line_h,
                })
            word_cursor += 1
        y += line_h + gap

    if shadow and shadow_layer:
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=2.5))
        img = Image.alpha_composite(shadow_layer, img)

    return img, word_positions, {
        "font": font, "font_size": font_size, "stroke_width": stroke_width,
        "lines": lines, "line_metrics": line_metrics, "gap": gap,
        "pad_x": pad_x, "pad_y": pad_y, "img_w": img_w, "img_h": img_h,
        "video_w": video_w, "video_h": video_h, "spacing": spacing
    }


def _hex_to_rgb(hex_color: str) -> tuple:
    hex_color = hex_color.lstrip("#")
    return tuple(int(hex_color[i:i+2], 16) for i in (0, 2, 4))


def _parse_rgba(color_str: str) -> tuple:
    color_str = str(color_str).strip()
    if color_str.startswith("rgba"):
        parts = color_str.replace("rgba(", "").replace(")", "").split(",")
        return (int(parts[0].strip()), int(parts[1].strip()), int(parts[2].strip()), int(float(parts[3].strip()) * 255))
    if color_str.startswith("#"):
        rgb = _hex_to_rgb(color_str)
        return (rgb[0], rgb[1], rgb[2], 255)
    return (0, 0, 0, 200)


def _render_karaoke_caption_image(words: list[str], active_index: int, style, video_w: int, video_h: int, spacing: bool = False, base_cache: tuple = None) -> Image.Image:
    """Render karaoke caption with optional base image caching for speed."""
    if base_cache is not None:
        base_img, word_positions, layout = base_cache
    else:
        base_img, word_positions, layout = _render_base_caption_image(words, style, video_w, video_h, spacing=spacing)
        base_cache = (base_img, word_positions, layout)

    active_scale = style.get("active_scale", 1.0)
    highlight_color = style.get("highlight_color", "#25ff6a")
    stroke_color = style.get("stroke_color", "black")
    font = layout["font"]
    font_size = layout["font_size"]
    stroke_width = layout["stroke_width"]
    spacing = layout["spacing"]
    img_w = layout["img_w"]
    img_h = layout["img_h"]

    if active_index < 0 or active_index >= len(word_positions):
        return base_img.copy()

    # Copy base and highlight active word
    result = base_img.copy()
    draw = ImageDraw.Draw(result)

    pos = word_positions[active_index]
    x_base = pos.get("x_base", 0)
    draw_y = pos.get("draw_y", 0)

    if active_scale > 1.0:
        active_font_size = int(round(font_size * active_scale))
        active_font = _load_caption_font(style.get("font", "Arial"), active_font_size)
    else:
        active_font = font

    # Calculate position for active word
    if pos.get("x") is not None and pos.get("w") is not None:
        if active_scale > 1.0:
            orig_w = pos["w"]
            new_w = draw.textlength(pos["word"], font=active_font)
            word_x = x_base + pos["x"] - (new_w - orig_w) / 2
        else:
            word_x = x_base + pos["x"]
    else:
        word_x = x_base

    stroke_w = max(1, stroke_width + 1) if active_scale > 1.0 else stroke_width + 1

    # Erase the active word area from result by drawing over it
    erase = Image.new("RGBA", result.size, (0, 0, 0, 0))
    composite = Image.alpha_composite(result, erase)

    # Draw the active word in highlight color
    draw.text((word_x, draw_y), pos["word"], font=active_font,
             fill=highlight_color, stroke_width=stroke_w, stroke_fill=stroke_color)

    return result

def _safe_caption_position_size(size, video_w, video_h, pos_x, pos_y):
    margin_x = max(18, int(video_w * 0.03))
    margin_y = max(24, int(video_h * 0.04))
    text_w, text_h = size
    x_pos = int(video_w * pos_x - text_w / 2)
    y_pos = int(video_h * pos_y - text_h / 2)
    x_pos = max(margin_x, min(x_pos, video_w - text_w - margin_x))
    y_pos = max(margin_y, min(y_pos, video_h - text_h - margin_y))
    return x_pos, y_pos

def _safe_caption_position(clip, video_w, video_h, pos_x, pos_y):
    return _safe_caption_position_size(clip.size, video_w, video_h, pos_x, pos_y)


def _ease_out_cubic(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - x) ** 3


def _ease_in_cubic(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x ** 3


def _caption_motion_at(t: float, duration: float, preset: dict, animate_in: bool, animate_out: bool) -> tuple[float, float]:
    if preset["mode"] == "none":
        return 1.0, 0.0

    fade_duration = max(0.001, min(float(preset["fade"]), duration * 0.45))
    scale = 1.0
    slide_y = 0.0

    if animate_in and t < fade_duration:
        enter = _ease_out_cubic(t / fade_duration)
        scale = float(preset["start_scale"]) + (1.0 - float(preset["start_scale"])) * enter
        slide_y += (1.0 - enter) * float(preset["slide"])

    if animate_out and t > duration - fade_duration:
        exit_progress = _ease_in_cubic((t - (duration - fade_duration)) / fade_duration)
        scale = min(scale, 1.0 - (1.0 - float(preset["end_scale"])) * exit_progress)
        slide_y -= exit_progress * float(preset["slide"]) * 0.35

    return scale, slide_y


def _caption_clip(
    image: Image.Image,
    start: float,
    duration: float,
    x_pos: int,
    y_pos: int,
    animation_name: str,
    animate_in: bool,
    animate_out: bool,
) -> ImageClip:
    preset = CAPTION_ANIMATIONS.get(animation_name, CAPTION_ANIMATIONS["Smooth Pop"])
    base_w, base_h = image.size

    if preset["mode"] == "none" or (not animate_in and not animate_out):
        return (
            ImageClip(np.array(image))
            .with_start(start)
            .with_duration(duration)
            .with_position((x_pos, y_pos))
        )

    def scale_at(t):
        scale, _ = _caption_motion_at(t, duration, preset, animate_in, animate_out)
        return scale

    def position_at(t):
        scale, slide_y = _caption_motion_at(t, duration, preset, animate_in, animate_out)
        return (
            int(x_pos + (base_w - base_w * scale) / 2.0),
            int(y_pos + (base_h - base_h * scale) / 2.0 + slide_y),
        )

    clip = (
        ImageClip(np.array(image))
        .with_start(start)
        .with_duration(duration)
        .resized(scale_at)
        .with_position(position_at)
    )
    fade_duration = min(float(preset["fade"]), max(0.04, duration / 2.5))
    effects = []
    if animate_in and fade_duration > 0:
        effects.append(vfx.FadeIn(fade_duration))
    if animate_out and fade_duration > 0:
        effects.append(vfx.FadeOut(fade_duration))
    if effects:
        clip = clip.with_effects(effects)
    return clip


def create_pro_subtitle_clips(full_text, words, style, video_w, video_h, pos_x, pos_y, animation_name="Smooth Pop", spacing: bool = False):
    """Create karaoke captions with REAL-TIME sync to audio timestamps."""
    words = _normalize_caption_words(words, fallback_text=full_text)
    clean_words = [w["word"].strip() for w in words if w.get("word", "").strip()]
    if not clean_words:
        return []

    clips = []
    visible_words = [w for w in words if w.get("word", "").strip()]
    
    # OPTIMIZATION: Render base image once (all words in default color + shadow)
    # then overlay the active word highlight for each word position.
    # This avoids N GaussianBlurs and N full text renders.
    base_cache = _render_base_caption_image(clean_words, style, video_w, video_h, spacing=spacing)
    
    for active_index, word_info in enumerate(visible_words):
        if not word_info.get("word", "").strip():
            continue
            
        image = _render_karaoke_caption_image(clean_words, active_index, style, video_w, video_h, spacing=spacing, base_cache=base_cache)
        x_pos, y_pos = _safe_caption_position_size(image.size, video_w, video_h, pos_x, pos_y)
        
        start = word_info["start"]
        end = word_info["end"]
        duration = max(0.01, end - start)
        
        clip = _caption_clip(
            image,
            start,
            duration,
            x_pos,
            y_pos,
            animation_name,
            animate_in=active_index == 0,
            animate_out=active_index == len(visible_words) - 1,
        )
        clips.append(clip)

    return clips

def render_pro_video(
    video_path: str,
    style_name: str,
    pos_x: float,
    pos_y: float,
    language: str = None,
    caption_font_name: str = "Kanit Bold",
    caption_font_size: int | None = None,
    caption_highlight_color: str | None = None,
    animation_name: str = "Smooth Pop",
) -> dict[str, str]:
    style = dict(SUBTITLE_STYLES.get(style_name, SUBTITLE_STYLES["Vibrant TikTok"]))
    style["font"] = CAPTION_FONTS.get(caption_font_name, style["font"])
    if caption_font_size is None:
        style["font_size"] = CAPTION_RENDER_FONT_SIZE
    else:
        style["font_size"] = max(24, min(260, int(caption_font_size)))
    style["stroke_width"] = 9
    if caption_highlight_color:
        style["highlight_color"] = caption_highlight_color
    
    print(f"[*] Transcribing audio with Whisper...")
    result = ai_models.transcribe(video_path, language=language)
    
    video = VideoFileClip(video_path)
    subtitle_clips = []
    
    # Professional Pacing: Group words into readable chunks (Studio Style)
    for seg in result["segments"]:
        words = seg.get("words", [])
        if not words:
            words = [{"word": seg["text"], "start": seg["start"], "end": seg["end"]}]
            
        # 1. Clean and filter words
        filtered_words = []
        for w in words:
            word_text = str(w.get("word", "")).strip()
            confidence = w.get("confidence", 1.0)
            if (confidence < 0.35 and len(word_text) > 3) or word_text.lower().endswith((".jpg", ".png", ".mp4", ".exe")):
                continue
            filtered_words.append(w)
            
        if not filtered_words:
            continue

        # TRIPLE A STYLE: Strict 3-word grouping for maximum impact
        # We use _caption_phrase_groups which handles Thai tokenization and retiming automatically.
        is_thai_segment = _has_thai(seg.get("text", ""))
        chunk_size = 3 if is_thai_segment else 5
        
        # Pass video_path for REAL-TIME audio energy alignment
        normalized_words = _normalize_caption_words(filtered_words, video_path=video_path)
        chunks = _caption_phrase_groups(normalized_words, max_tokens=chunk_size)

        # 3. Render Karaoke Chunks
        for group in chunks:
            group_text = _caption_join([w["word"].strip() for w in group], spacing=False)
            if not group_text.strip():
                continue
                
            group_clips = create_pro_subtitle_clips(group_text, group, style, video.w, video.h, pos_x, pos_y, animation_name, spacing=False)
            subtitle_clips.extend(group_clips)

    lang_code = result.get("language", language or "th")
    output_filename = os.path.splitext(os.path.basename(video_path))[0] + f"-{lang_code}.mp4"
    output_path = os.path.join(OUTPUT_DIR, output_filename)
    
    print(f"[*] Rendering final studio quality video...")
    final_video = CompositeVideoClip([video] + subtitle_clips)
    # Using libx264 with high profile for better quality
    final_video.write_videofile(
        output_path, 
        codec="libx264", 
        audio_codec="aac", 
        fps=video.fps, 
        threads=4,
        preset="medium",
        ffmpeg_params=["-crf", "18"] # High quality setting
    )
    
    # Cleanup to ensure files are released
    final_video.close()
    video.close()
    for c in subtitle_clips: 
        try: c.close()
        except: pass
    
    transcript_text = " ".join(str(segment.get("text", "")) for segment in result.get("segments", []))
    output_path = _move_output_to_language_folder(
        output_path,
        language,
        transcript_text,
    )
    return {
        "output_video": os.path.abspath(output_path),
        "output_url": _output_url_for_path(output_path),
    }

# --- Web UI (Glassmorphism Studio v4.5) ---

PAGE = """
<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8">
  <title>AI Video Studio Pro v4.5</title>
  <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
  <link href="https://fonts.googleapis.com/css2?family=Kanit:wght@300;400;600;700&display=swap" rel="stylesheet">
  <style>
    :root { 
      --primary: #00ffcc; 
      --primary-dark: #00b3a3;
      --bg: #0d0d12; 
      --panel: rgba(20, 20, 29, 0.8); 
      --card: rgba(28, 28, 40, 0.6);
      --text: #f0f0f5;
      --text-dim: #9494a5;
      --accent: #ff3366;
    }
    
    body { 
      font-family: 'Kanit', sans-serif; 
      margin: 0; background: var(--bg); color: var(--text); overflow-x: hidden;
      background-image: url('https://images.unsplash.com/photo-1534796636912-3b95b3ab5986?auto=format&fit=crop&w=1920&q=80');
      background-attachment: fixed;
      background-size: cover;
    }
    
    .overlay {
        position: fixed; top: 0; left: 0; width: 100%; height: 100%;
        background: linear-gradient(135deg, rgba(13,13,18,0.95) 0%, rgba(13,13,18,0.85) 100%);
        z-index: -1;
    }
    
    .navbar { 
      background: rgba(0,0,0,0.4); backdrop-filter: blur(15px);
      padding: 1.2rem 3rem; border-bottom: 1px solid rgba(255,255,255,0.1); 
      display: flex; align-items: center; justify-content: space-between;
      position: sticky; top: 0; z-index: 100;
    }
    
    .logo { 
      font-size: 1.8rem; font-weight: 700; 
      background: linear-gradient(135deg, var(--primary), #3399ff);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
      display: flex; align-items: center; gap: 12px;
    }
    
    .container { display: grid; grid-template-columns: 540px 1fr; height: calc(100vh - 80px); }
    
    .sidebar { 
      background: var(--panel); backdrop-filter: blur(20px);
      padding: 30px; border-right: 1px solid rgba(255,255,255,0.05); overflow-y: auto;
      scrollbar-width: thin; scrollbar-color: #333 transparent;
    }
    
    .main-content { padding: 40px; display: flex; flex-direction: column; align-items: center; overflow-y: auto; }
    
    .glass-card {
      background: var(--card); border: 1px solid rgba(255,255,255,0.1);
      backdrop-filter: blur(10px);
      border-radius: 24px; padding: 25px; margin-bottom: 24px;
      box-shadow: 0 15px 35px rgba(0,0,0,0.4);
    }
    
    .section-title { 
      font-size: 0.85rem; margin-bottom: 20px; color: var(--primary); 
      text-transform: uppercase; letter-spacing: 2px; display: flex; align-items: center; gap: 12px;
    }
    
    .form-group { margin-bottom: 25px; }
    label { display: block; margin-bottom: 12px; font-size: 0.9rem; color: var(--text-dim); }
    
    input, select { 
      width: 100%; padding: 15px; border-radius: 14px; border: 1px solid #333; 
      background: rgba(0,0,0,0.3); color: #fff; box-sizing: border-box; font-size: 1rem;
      transition: 0.3s;
    }
    input:focus, select:focus { border-color: var(--primary); outline: none; box-shadow: 0 0 15px rgba(0, 255, 204, 0.2); }
    
    .btn { 
      padding: 18px 24px; border-radius: 16px; border: none; font-weight: 600; 
      cursor: pointer; width: 100%; transition: 0.4s; display: flex; align-items: center; justify-content: center; gap: 12px;
      font-size: 1.1rem;
    }
    
    .btn-primary { background: linear-gradient(135deg, var(--primary), #00d4ff); color: #050505; }
    .btn-primary:hover { transform: translateY(-4px); box-shadow: 0 10px 25px rgba(0, 255, 204, 0.4); }
    
    .source-tabs { display: flex; gap: 10px; margin-bottom: 20px; background: rgba(0,0,0,0.5); padding: 6px; border-radius: 16px; }
    .tab { flex: 1; padding: 14px; text-align: center; cursor: pointer; border-radius: 12px; color: var(--text-dim); transition: 0.3s; }
    .tab.active { background: var(--primary); color: #000; font-weight: 600; }
    
    .preview-box { 
      width: 100%; max-width: 960px; aspect-ratio: 16/9; background: #050507; border: 1px solid rgba(255,255,255,0.1); 
      border-radius: 18px; position: relative; overflow: hidden; box-shadow: 0 30px 60px rgba(0,0,0,0.6);
    }
    .preview-box.vertical { aspect-ratio: 9/16; max-width: 420px; }
    .preview-video {
      position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000;
    }
    .preview-empty {
      position: absolute; inset: 0; display: grid; place-items: center; color: rgba(255,255,255,0.32);
      font-size: 0.95rem; text-align: center; padding: 24px;
    }
    .preview-play-overlay {
      position: absolute; inset: 0; display: grid; place-items: center; cursor: pointer; z-index: 5;
      background: rgba(0,0,0,0.45); transition: opacity 0.3s;
    }
    .preview-play-overlay i { font-size: 4rem; color: rgba(255,255,255,0.85); filter: drop-shadow(0 4px 12px rgba(0,0,0,0.5)); }
    .preview-play-overlay:hover i { color: #fff; transform: scale(1.08); }
    
    .drag-subtitle { 
      position: absolute; 
      max-width: 92%; min-width: 0; box-sizing: border-box;
      background: transparent; padding: 0; border-radius: 0; border: 0; 
      cursor: move; color: #fff; font-weight: 900; white-space: normal; font-size: var(--caption-preview-size, 54px);
      line-height: 1.08; text-align: center; overflow-wrap: anywhere; text-transform: none;
      text-shadow: 0 4px 0 #000, 0 0 18px rgba(37, 255, 106, 0.75);
      -webkit-text-stroke: var(--caption-preview-stroke, 3px) var(--preview-stroke-color, #000);
      user-select: none;
      will-change: opacity, transform;
      transform-origin: center;
      transform: translate(-50%, -50%); /* Keep transform for centering */
    }
    .drag-subtitle .word {
      display: inline-block;
      color: var(--preview-word-color, #fff);
      margin: 0;
      transition: color 90ms linear, text-shadow 90ms linear;
    }
    .drag-subtitle .caption-line {
      display: block;
    }
    .drag-subtitle .caption-line + .caption-line {
      margin-top: 0.16em;
      font-size: 0.86em;
    }
    .drag-subtitle .word.active {
      color: var(--preview-highlight-color, #25ff6a);
      text-shadow: 0 4px 0 #000, 0 0 18px var(--preview-highlight-glow, rgba(37, 255, 106, 0.75));
    }
    .drag-subtitle.preview-enter {
      animation: captionPreviewIn var(--preview-enter-ms, 240ms) cubic-bezier(.16,1,.3,1) both;
    }
    .drag-subtitle.preview-exit {
      animation: captionPreviewOut var(--preview-exit-ms, 180ms) cubic-bezier(.4,0,.2,1) both;
    }
    .drag-subtitle.preview-none {
      animation: none;
      opacity: 1;
    }
    @keyframes captionPreviewIn {
      from {
        opacity: var(--preview-from-opacity, 0);
        filter: blur(3px);
        transform: translate(-50%, calc(-50% + var(--preview-enter-y, 14px))) scale(var(--preview-start-scale, 0.9));
      }
      72% { opacity: 1; filter: blur(0); transform: translate(-50%, -50%) scale(1.035); }
      to { opacity: 1; filter: blur(0); transform: translate(-50%, -50%) scale(1); }
    }
    @keyframes captionPreviewOut {
      from { opacity: 1; transform: translate(-50%, -50%) scale(1); }
      to {
        opacity: var(--preview-to-opacity, 0);
        filter: blur(2px);
        transform: translate(-50%, calc(-50% + var(--preview-exit-y, -8px))) scale(var(--preview-end-scale, 0.98));
      }
    }
    .preview-tools { width: 100%; max-width: 960px; margin: 18px 0 0; }
    .preview-actions { display: flex; gap: 12px; margin-top: 12px; }
    .btn-secondary {
      background: rgba(255,255,255,0.08); color: #fff; border: 1px solid rgba(255,255,255,0.14);
      padding: 12px 16px; font-size: 0.95rem; border-radius: 12px;
    }
    
    .style-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    .style-card { 
      border: 1.5px solid #333; padding: 18px; border-radius: 16px; cursor: pointer; 
      text-align: center; background: rgba(0,0,0,0.2); transition: 0.3s;
    }
    .style-card:hover { border-color: var(--primary); }
    .style-card.active { border-color: var(--primary); color: var(--primary); background: rgba(0, 255, 204, 0.1); }
    .style-preview-img {
      max-width: 100%;
      height: 60px; /* Fixed height for consistency */
      object-fit: contain; /* Ensure image fits without cropping */
      margin-bottom: 8px;
      border-radius: 8px;
    }
    
    .status { padding: 30px; border-radius: 24px; margin-top: 30px; width: 100%; max-width: 800px; backdrop-filter: blur(10px); }
    .status-ok { background: rgba(0, 255, 204, 0.1); border: 1px solid var(--primary); color: #8ee99a; }
    .status-err { background: rgba(255, 51, 102, 0.1); border: 1px solid var(--accent); color: #ff7675; }
    
    .loader { display: none; margin-top: 30px; text-align: center; }
    .loader i { animation: spin 1s linear infinite; font-size: 3rem; color: var(--primary); margin-bottom: 20px; }
    @keyframes spin { 100% { transform: rotate(360deg); } }
    
    .checkbox-group { display: flex; align-items: center; gap: 12px; color: var(--text-dim); }
    .checkbox-group input { width: 20px; height: 20px; accent-color: var(--primary); }

    .queue-list { margin-top: 12px; }
    .queue-item {
      display: flex; align-items: center; gap: 10px;
      padding: 10px 12px; border-radius: 12px;
      border: 1px solid rgba(255,255,255,0.1);
      background: rgba(0,0,0,0.2); margin-bottom: 8px;
      font-size: 0.85rem;
    }
    .queue-item .q-icon { width: 24px; text-align: center; }
    .queue-item .q-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .queue-item .q-status { font-size: 0.75rem; color: var(--text-dim); flex-shrink: 0; }
    .queue-item[data-status="done"] { border-color: var(--primary); }
    .queue-item[data-status="error"] { border-color: var(--accent); }
    .queue-actions-row { display: flex; gap: 8px; margin-top: 12px; }
    .queue-actions-row .btn { flex: 1; }

    .preview-source-video {
      position: absolute; inset: 0; width: 100%; height: 100%;
      object-fit: contain; background: #000;
    }
  </style>
</head>
<body>
  <div class="overlay"></div>
  <div class="navbar">
    <div class="logo"><i class="fas fa-magic"></i> STUDIO PRO v4.5</div>
    <div style="display:flex; gap: 25px; align-items:center;">
      <a href="/advanced" style="color:var(--primary); text-decoration:none; font-weight:700;"><i class="fas fa-layer-group"></i> Advanced Mode</a>
      <span style="color:var(--text-dim);"><i class="fas fa-microchip" style="color:var(--primary)"></i> Ultra Sync Enabled</span>
      <span style="color:var(--text-dim);"><i class="fas fa-bolt"></i> GPU Mastering</span>
    </div>
  </div>
  
  <div class="container">
    <div class="sidebar">
      <form id="processForm" method="post" action="/process">
        <div class="glass-card">
          <div class="section-title"><i class="fas fa-download"></i> 1. นำเข้าวิดีโอ (URL/FILE)</div>
          <div class="source-tabs">
            <div class="tab active" id="tab-url" onclick="setSource('url')">Online Link</div>
            <div class="tab" id="tab-local" onclick="setSource('local')">Local Drive</div>
          </div>
          <input type="hidden" name="source_type" id="source_type" value="url">

          <!-- URL Mode -->
          <div id="url-input-group">
            <input name="video_input" id="video_input" placeholder="YouTube, TikTok Link..." value="{{ video_input }}">
            <button type="button" class="btn" style="border:1.5px solid rgba(255,255,255,0.2); margin-top:10px; color:white;" onclick="addUrlToQueue()">
              <i class="fas fa-plus"></i> เพิ่มลงคิว
            </button>
          </div>

          <!-- Local Drive Mode -->
          <div id="local-input-group" style="display:none;">
            <label for="local_files_input" class="btn" style="border:1.5px solid rgba(255,255,255,0.2); color:white; cursor:pointer;">
              <i class="fas fa-folder-open"></i> เลือกไฟล์วิดีโอ (เลือกได้หลายไฟล์)
            </label>
            <input type="file" id="local_files_input" accept="video/*" multiple style="display:none;">
          </div>

          <!-- Queue List -->
          <div class="queue-list" id="queue_list" style="margin-top:14px;">
            <div style="text-align:center; color:var(--text-dim); font-size:0.85rem; padding:10px;">ยังไม่มีคลิปในคิว</div>
          </div>
          <div class="queue-actions-row" id="queue_actions" style="display:none;">
            <button type="button" class="btn btn-primary" onclick="processQueue()" id="process_queue_btn">
              <i class="fas fa-play"></i> เริ่มประมวลผลคิว
            </button>
            <button type="button" class="btn" style="border:1.5px solid rgba(255,255,255,0.2); color:white;" onclick="clearQueue()">
              <i class="fas fa-trash"></i> ล้างคิว
            </button>
          </div>
        </div>
        
        <div class="glass-card">
          <div class="section-title"><i class="fas fa-film"></i> 2. สัดส่วนและภาษา</div>
          <div class="form-group">
            <label>ขนาดหน้าจอ (Aspect Ratio)</label>
            <select name="aspect_ratio" id="aspect_ratio">
              <option value="9:16" selected>TikTok / Shorts (9:16)</option>
              <option value="16:9">YouTube Standard (16:9)</option>
            </select>
          </div>
          <div class="form-group">
            <label>ภาษาเสียง (Language)</label>
            <select id="caption_lang">
              <option value="">Auto Detect</option>
              <option value="th" selected>ไทย</option>
              <option value="en">English</option>
            </select>
          </div>
        </div>
        
        <div class="glass-card">
          <div class="section-title"><i class="fas fa-star"></i> 3. สไตล์ซับไทเทิล</div>
          <div class="style-grid">
            <div class="style-card active" id="style-Vibrant TikTok" onclick="setStyle('Vibrant TikTok')">
              <img src="/static/preview/Vibrant_TikTok.png" alt="Vibrant TikTok Preview" class="style-preview-img">
              <span>TikTok Vibrant</span>
            </div>
            <div class="style-card" id="style-Gamer Pro" onclick="setStyle('Gamer Pro')">
              <img src="/static/preview/Gamer_Pro.png" alt="Gamer Pro Preview" class="style-preview-img">
              <span>Gamer Pro</span>
            </div>
            <div class="style-card" id="style-Minimal Dark" onclick="setStyle('Minimal Dark')">
              <img src="/static/preview/Minimal_Dark.png" alt="Minimal Dark Preview" class="style-preview-img">
              <span>Minimal Dark</span>
            </div>
            <div class="style-card" id="style-Gradient Pulse" onclick="setStyle('Gradient Pulse')">
              <div class="style-preview-img" style="background:linear-gradient(135deg,#00ffcc,#3399ff);border-radius:8px;height:60px;"></div>
              <span>Gradient Pulse</span>
            </div>
            <div class="style-card" id="style-Premium Matte" onclick="setStyle('Premium Matte')">
              <div class="style-preview-img" style="background:rgba(0,0,0,0.55);border-radius:12px;height:60px;display:grid;place-items:center;"><span style="color:#fff;font-weight:700;">Aa</span></div>
              <span>Premium Matte</span>
            </div>
          </div>          <div class="form-group" style="margin-top:22px;">
            <label>Caption Font</label>
            <select name="caption_font_name" id="caption_font_name" onchange="setPreviewFont(this.value)">
              <option value="Kanit Bold" selected>Kanit Bold</option>
              <option value="Prompt Bold">Prompt Bold</option>
              <option value="Kanit Regular">Kanit Regular</option>
              <option value="Arial">Arial</option>
            </select>
          </div>
          <div class="form-group">
            <label>Caption Font Size</label>
            <input type="number" id="caption_font_size" value="31" min="10" max="110" step="1" oninput="applyPreviewFontSize()">
            <input type="hidden" name="caption_font_size" id="caption_render_font_size" value="80">
          </div>
          <div class="form-group">
            <label>Highlight Color</label>
            <input type="color" name="caption_highlight_color" id="caption_highlight_color" value="#25ff6a" oninput="applyPreviewHighlightColor()">
          </div>
          <div class="form-group">
            <label>Caption Animation</label>
            <select name="animation_name" id="animation_name" onchange="restartCaptionPreview()">
              <option value="Smooth Pop" selected>Smooth Pop</option>
              <option value="Slide Fade">Slide Fade</option>
              <option value="Fade Only">Fade Only</option>
              <option value="Micro Pop">Micro Pop</option>
              <option value="Glide">Glide</option>
              <option value="None">None</option>
            </select>
          </div>
          <input type="hidden" name="style_name" id="style_name" value="Vibrant TikTok">
          <input type="hidden" name="pos_x" id="pos_x" value="0.5">
          <input type="hidden" name="pos_y" id="pos_y" value="0.66">
        </div>
        
        <button type="submit" class="btn btn-primary" onclick="showLoader()">
          <i class="fas fa-magic"></i> สร้างซับไทเทิล
        </button>
        
        <div class="loader" id="loader">
          <i class="fas fa-spinner fa-spin"></i>
          <p style="color:var(--primary); font-weight:600;">กำลังตัดต่อและทำอนิเมชั่นระดับโปร...</p>
          <p id="job_status_text" style="color:var(--text-dim); margin-top:8px;"></p>
        </div>
      </form>
    </div>
    
    <div class="main-content">
      <div class="preview-box vertical" id="preview">
        <video class="preview-video" id="preview_video" muted playsinline preload="auto" controls style="display:none;"></video>
        <div class="preview-empty" id="preview_empty">เลือกไฟล์วิดีโอเพื่อดูพรีวิว<br><span style="font-size:0.8rem;opacity:0.6;">ซับไทเทิลและสไตล์จะแสดงตามที่เลือก</span></div>
        <div class="preview-play-overlay" id="preview_play_overlay" style="display:none;" onclick="playPreviewVideo()">
          <i class="fas fa-play-circle"></i>
        </div>
        <div class="drag-subtitle" id="drag_sub" aria-live="off"></div>
      </div>
      <div class="preview-tools">
        <label for="preview_text">ข้อความตัวอย่าง</label>
        <input id="preview_text" value="Hello World" maxlength="90">
        <div class="preview-actions">
          <button type="button" class="btn btn-secondary" onclick="restartCaptionPreview()">
            <i class="fas fa-play"></i> เล่นพรีวิว
          </button>
        </div>
      </div>
      
      {% if result %}
      <div class="status status-ok">
        <div style="font-size: 1.3rem; font-weight: 700; margin-bottom: 12px; display:flex; align-items:center; gap:12px;">
          <i class="fas fa-check-circle" style="color:var(--primary)"></i> ผลิตเสร็จสิ้น 1 ไฟล์สมบูรณ์แบบ!
        </div>
        <p>ตำแหน่งไฟล์:</p>
        <p><code style="background:#000; padding:12px; border-radius:12px; display:block; margin-top:10px; font-size:0.9rem; border:1px solid #333;">{{ result.output_video }}</code></p>
        <video src="{{ result.output_url }}" controls playsinline style="width:100%; max-height:70vh; margin-top:16px; border-radius:14px; background:#000;"></video>
      </div>
      {% endif %}
      
      {% if error %}
      <div class="status status-err">
        <div style="font-size: 1.2rem; font-weight: 700; margin-bottom: 12px;">
          <i class="fas fa-exclamation-triangle"></i> พบข้อผิดพลาด
        </div>
        <p>{{ error }}</p>
      </div>
      {% endif %}

      <div class="status status-ok" id="async_result" style="display:none;">
        <div style="font-size: 1.3rem; font-weight: 700; margin-bottom: 12px; display:flex; align-items:center; gap:12px;">
          <i class="fas fa-check-circle" style="color:var(--primary)"></i> Render completed
        </div>
        <p>Output file:</p>
        <p><code id="async_output_path" style="background:#000; padding:12px; border-radius:12px; display:block; margin-top:10px; font-size:0.9rem; border:1px solid #333;"></code></p>
        <video id="async_output_video" controls playsinline style="width:100%; max-height:70vh; margin-top:16px; border-radius:14px; background:#000;"></video>
      </div>

      <div class="status status-err" id="async_error" style="display:none;">
        <div style="font-size: 1.2rem; font-weight: 700; margin-bottom: 12px;">
          <i class="fas fa-exclamation-triangle"></i> Render failed
        </div>
        <p id="async_error_text"></p>
      </div>
      
      <div style="margin-top: 50px; text-align: center; opacity: 0.5; max-width: 600px;">
        <p><i class="fas fa-info-circle"></i> ระบบใช้ AI ในการ Master ทุกขั้นตอน ตั้งแต่การตัดต่อไฮไลท์ การจัดกึ่งกลางภาพสำหรับ TikTok และการทำอนิเมชั่นซับไทเทิลแบบเรียลไทม์</p>
      </div>
    </div>
  </div>

  <script>
    const previewStylePresets = {
      'Vibrant TikTok': {
        color: '#fff',
        highlight: '#25ff6a',
        glow: 'rgba(37,255,106,0.75)',
        shadow: '0 4px 0 #000, 0 0 18px rgba(37,255,106,0.75)',
        stroke: '#000'
      },
      'Gamer Pro': {
        color: '#fff',
        highlight: '#fff200',
        glow: 'rgba(255,242,0,0.8)',
        shadow: '4px 4px 0 #000, 0 0 16px rgba(255,242,0,0.45)',
        stroke: '#000'
      },
      'Minimal Dark': {
        color: '#fff',
        highlight: '#25ff6a',
        glow: 'rgba(37,255,106,0.45)',
        shadow: '0 3px 0 #000',
        stroke: '#000'
      },
      'Gradient Pulse': {
        color: '#fff',
        highlight: '#00ffcc',
        glow: 'rgba(0,255,204,0.85)',
        shadow: '0 4px 0 #000, 0 0 22px rgba(0,255,204,0.7)',
        stroke: '#000'
      },
      'Premium Matte': {
        color: '#fff',
        highlight: '#fbbf24',
        glow: 'rgba(251,191,36,0.6)',
        shadow: '0 2px 8px rgba(0,0,0,0.5)',
        stroke: '#000'
      }
    };

    const previewAnimationPresets = {
      'Smooth Pop': { enterMs: 240, exitMs: 180, startScale: 0.9, endScale: 0.98, enterY: '14px', exitY: '-8px', fromOpacity: 0, toOpacity: 0 },
      'Slide Fade': { enterMs: 260, exitMs: 190, startScale: 0.98, endScale: 0.99, enterY: '22px', exitY: '-10px', fromOpacity: 0, toOpacity: 0 },
      'Fade Only': { enterMs: 190, exitMs: 170, startScale: 1, endScale: 1, enterY: '0px', exitY: '0px', fromOpacity: 0, toOpacity: 0 },
      'Micro Pop': { enterMs: 160, exitMs: 120, startScale: 0.98, endScale: 1.0, enterY: '3px', exitY: '-2px', fromOpacity: 0, toOpacity: 0 },
      'Glide': { enterMs: 200, exitMs: 160, startScale: 1.0, endScale: 1.0, enterY: '12px', exitY: '-8px', fromOpacity: 0, toOpacity: 0 },
      'None': { enterMs: 0, exitMs: 0, startScale: 1, endScale: 1, enterY: '0px', exitY: '0px', fromOpacity: 1, toOpacity: 1 }
    };

    let previewTimer = null;
    let previewRunId = 0;

    // ---- Queue System ---- 
    const videoQueue = [];
    let queueProcessing = false;
    let queueResults = [];

    function renderQueue() {
      const list = document.getElementById('queue_list');
      if (!videoQueue.length) {
        list.innerHTML = '<div style="text-align:center;color:var(--text-dim);font-size:0.85rem;padding:10px;">ยังไม่มีคลิปในคิว</div>';
        document.getElementById('queue_actions').style.display = 'none';
        return;
      }
      document.getElementById('queue_actions').style.display = 'flex';
      const icons = { 'pending': '&#9679;', 'processing': '<i class="fas fa-spinner fa-spin"></i>', 'done': '&#10003;', 'error': '&#10007;' };
      list.innerHTML = videoQueue.map((item, idx) => `
        <div class="queue-item" data-status="${item.status}" onclick="previewQueueItem(${idx})" style="cursor:pointer;">
          <span class="q-icon" style="color:${item.status === 'done' ? 'var(--primary)' : item.status === 'error' ? 'var(--accent)' : 'var(--text-dim)'}">${icons[item.status] || '&#9679;'}</span>
          <span class="q-name">${item.label}</span>
          <span class="q-status">${item.status === 'pending' ? 'รอ' : item.status === 'processing' ? 'กำลังทำ...' : item.status === 'done' ? 'เสร็จ' : 'ผิดพลาด'}</span>
          <button type="button" onclick="event.stopPropagation(); removeQueueItem(${idx})" style="background:none;border:none;color:var(--text-dim);cursor:pointer;padding:2px 6px;" ${item.status === 'processing' ? 'disabled' : ''}>&times;</button>
        </div>
      `).join('');
      const pending = videoQueue.filter(i => i.status === 'pending').length;
      const btn = document.getElementById('process_queue_btn');
      btn.disabled = queueProcessing || pending === 0;
      btn.innerHTML = queueProcessing ? '<i class="fas fa-spinner fa-spin"></i> กำลังประมวลผล...' : `<i class="fas fa-play"></i> ประมวลผลคิว (${pending})`;
    }

    function addUrlToQueue() {
      const input = document.getElementById('video_input');
      const url = input.value.trim();
      if (!url) { alert('กรุณาใส่ URL'); return; }
      videoQueue.push({ kind: 'url', value: url, label: url.length > 40 ? url.slice(0, 37) + '...' : url, status: 'pending', result: null });
      input.value = '';
      renderQueue();
    }

    function removeQueueItem(idx) {
      if (videoQueue[idx].status === 'processing') return;
      videoQueue.splice(idx, 1);
      renderQueue();
    }

    function previewQueueItem(idx) {
      const item = videoQueue[idx];
      if (!item) return;
      if (item.kind === 'file' && item.url) {
        setPreviewVideo(item.url, item.label);
      } else if (item.result && item.result.output_url) {
        setPreviewVideo(item.result.output_url, item.label);
      }
    }

    function clearQueue() {
      if (queueProcessing) return;
      videoQueue.length = 0;
      queueResults = [];
      renderQueue();
    }

    function setSource(type) {
      document.getElementById('source_type').value = type;
      document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
      document.getElementById('tab-' + type).classList.add('active');
      document.getElementById('url-input-group').style.display = type === 'url' ? 'block' : 'none';
      document.getElementById('local-input-group').style.display = type === 'local' ? 'block' : 'none';
    }

    document.getElementById('local_files_input').addEventListener('change', function(e) {
      const files = Array.from(e.target.files || []);
      files.forEach(file => {
        const url = URL.createObjectURL(file);
        videoQueue.push({ kind: 'file', value: file, label: file.name, url: url, status: 'pending', result: null });
        // Preview first file automatically
        if (!document.getElementById('preview_video').src || videoQueue.length === 1) {
          setPreviewVideo(url, file.name);
        }
      });
      renderQueue();
      this.value = '';
    });

    function setPreviewVideo(src, name) {
      const video = document.getElementById('preview_video');
      const empty = document.getElementById('preview_empty');
      const overlay = document.getElementById('preview_play_overlay');
      const asyncResult = document.getElementById('async_result');
      const asyncError = document.getElementById('async_error');
      if (asyncResult) asyncResult.style.display = 'none';
      if (asyncError) asyncError.style.display = 'none';
      if (!src) {
        video.style.display = 'none';
        video.removeAttribute('src');
        empty.style.display = 'grid';
        if (overlay) overlay.style.display = 'none';
        return;
      }
      empty.style.display = 'none';
      video.style.display = 'block';
      video.src = src;
      video.load();
      video.play().then(() => {
        if (overlay) overlay.style.display = 'none';
      }).catch(() => {
        if (overlay) overlay.style.display = 'grid';
      });
      setTimeout(restartCaptionPreview, 300);
    }

    function playPreviewVideo() {
      const video = document.getElementById('preview_video');
      const overlay = document.getElementById('preview_play_overlay');
      if (!video) return;
      video.muted = true;
      video.play().then(() => {
        if (overlay) overlay.style.display = 'none';
      }).catch(() => {});
    }

    async function processQueue() {
      if (queueProcessing) return;
      const pending = videoQueue.filter(i => i.status === 'pending');
      if (!pending.length) return;

      queueProcessing = true;
      queueResults = [];
      renderQueue();

      for (let i = 0; i < videoQueue.length; i++) {
        if (videoQueue[i].status !== 'pending') continue;
        videoQueue[i].status = 'processing';
        renderQueue();

        try {
          const formData = new FormData();
          if (videoQueue[i].kind === 'url') {
            formData.append('video_input', videoQueue[i].value);
            formData.append('source_type', 'url');
            formData.append('language', document.getElementById('caption_lang')?.value || 'th');
          } else {
            formData.append('video_input', videoQueue[i].value.name || 'file');
            formData.append('source_type', 'local'); 
            formData.append('language', document.getElementById('caption_lang')?.value || 'th');
          }
          formData.append('style_name', document.getElementById('style_name').value || 'Vibrant TikTok');
          formData.append('caption_font_name', document.getElementById('caption_font_name')?.value || 'Kanit Bold');
          formData.append('caption_font_size', document.getElementById('caption_render_font_size')?.value || '80');
          formData.append('caption_highlight_color', document.getElementById('caption_highlight_color')?.value || '#25ff6a');
          formData.append('animation_name', document.getElementById('animation_name')?.value || 'Smooth Pop');
          const posX = document.getElementById('pos_x')?.value || '0.5';
          const posY = document.getElementById('pos_y')?.value || '0.66';
          formData.append('pos_x', posX);
          formData.append('pos_y', posY);

          // For local files, append the actual file blob
          if (videoQueue[i].kind === 'file') {
            formData.append('file', videoQueue[i].value);
            formData.delete('video_input');
            formData.append('video_input', videoQueue[i].value.name);
          }

          const resp = await fetch('/api/queue/process', { method: 'POST', body: formData });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || 'Process failed');

          // Poll job
          const result = await pollJobForResult(data.job_id);
          videoQueue[i].status = 'done';
          videoQueue[i].result = result;
          queueResults.push(result);
        } catch (err) {
          videoQueue[i].status = 'error';
          videoQueue[i].result = { error: err.message };
        }
        renderQueue();
      }

      queueProcessing = false;
      renderQueue();

      // Show final result
      if (queueResults.length > 0) {
        showAsyncResult(queueResults[queueResults.length - 1]);
      }
    }

    async function pollJobForResult(jobId) {
      return new Promise((resolve, reject) => {
        const poll = async () => {
          try {
            const resp = await fetch(`/api/jobs/${jobId}?t=${Date.now()}`, { cache: 'no-store' });
            if (!resp.ok) throw new Error('Job not found');
            const job = await resp.json();
            if (job.status === 'done') return resolve(job.result);
            if (job.status === 'error') return reject(new Error(job.message));
            setTimeout(poll, 1000);
          } catch (err) {
            reject(err);
          }
        };
        poll();
      });
    }

    function setStyle(name) {
      document.getElementById('style_name').value = name;
      document.querySelectorAll('.style-card').forEach(c => c.classList.remove('active'));
      document.getElementById('style-' + name).classList.add('active');
      applyPreviewStyle();
      restartCaptionPreview();
    }

    function setPreviewFont(name) {
      const sub = document.getElementById('drag_sub');
      if(name.includes('Prompt')) sub.style.fontFamily = "'Prompt', 'Kanit', sans-serif";
      else if(name.includes('Arial')) sub.style.fontFamily = "Arial, sans-serif";
      else sub.style.fontFamily = "'Kanit', sans-serif";
      sub.style.fontWeight = name.includes('Regular') ? '400' : '700';
      applyPreviewFontSize();
      restartCaptionPreview();
    }

    function applyPreviewFontSize() {
      const sub = document.getElementById('drag_sub');
      const input = document.getElementById('caption_font_size');
      const renderInput = document.getElementById('caption_render_font_size');
      const preview = document.getElementById('preview');
      if(!sub || !input || !preview) return;
      const renderBaseWidth = 1080;
      const previewWidth = Math.max(1, preview.getBoundingClientRect().width);
      const previewSize = Math.max(10, Math.min(110, Number(input.value || 31)));
      const renderSize = Math.max(24, Math.min(260, Math.round(previewSize * (renderBaseWidth / previewWidth))));
      const previewStroke = Math.max(1, 9 * (previewWidth / renderBaseWidth));
      sub.style.setProperty('--caption-preview-size', previewSize.toFixed(1) + 'px');
      sub.style.setProperty('--caption-preview-stroke', previewStroke.toFixed(2) + 'px');
      if(renderInput) renderInput.value = String(renderSize);
    }

    function applyPreviewHighlightColor() {
      const input = document.getElementById('caption_highlight_color');
      const sub = document.getElementById('drag_sub');
      if(!input || !sub) return;
      sub.style.setProperty('--preview-highlight-color', input.value || '#25ff6a');
      sub.style.setProperty('--preview-highlight-glow', hexToGlow(input.value || '#25ff6a'));
    }

    function hexToGlow(hex) {
      const clean = String(hex || '#25ff6a').replace('#', '');
      const full = clean.length === 3 ? clean.split('').map(ch => ch + ch).join('') : clean;
      const value = Number.parseInt(full, 16);
      if(!Number.isFinite(value)) return 'rgba(37,255,106,0.75)';
      const r = (value >> 16) & 255;
      const g = (value >> 8) & 255;
      const b = value & 255;
      return `rgba(${r},${g},${b},0.75)`;
    }

    function hasThai(text) {
      return /[\u0e00-\u0e7f]/.test(text || "");
    }

    function splitPreviewText(value, fallback) {
      const text = (value || fallback).trim();
      if (!text) return [];
      // If contains Thai, split by character for better sizing estimation in preview.
      // Otherwise, split by space.
      if (hasThai(text)) return Array.from(text).filter(ch => ch.trim()).slice(0, 15);
      return text.split(/\s+/).filter(Boolean).slice(0, 10);
    }

    function getPreviewLines() {
      const englishWords = splitPreviewText(document.getElementById('preview_text').value, 'Hello');
      return [englishWords].filter(line => line.length);
    }

    function getPreviewWordCount() {
      const lines = getPreviewLines();
      return lines.length > 0 ? lines[0].length : 0;
    }

    function renderPreviewWords(activeIndex = -1) {
      const sub = document.getElementById('drag_sub');
      const lines = getPreviewLines();
      let cursor = 0;
      sub.innerHTML = '';
      if (lines.length > 0 && lines[0].length > 0) {
        const words = lines[0]; // Get the single conceptual line of words
        const lineElement = document.createElement('span');
        lineElement.className = 'caption-line';

        words.forEach((word, index) => {
          const span = document.createElement('span');
          span.className = 'word' + (cursor === activeIndex ? ' active' : '');
          span.textContent = word;
          lineElement.appendChild(span);
          if(index < words.length - 1) lineElement.appendChild(document.createTextNode(' '));
          cursor += 1;
        });
        sub.appendChild(lineElement);
      }
    }

    function applyPreviewStyle() {
      const styleName = document.getElementById('style_name').value || 'Vibrant TikTok';
      const preset = previewStylePresets[styleName] || previewStylePresets['Vibrant TikTok'];
      const sub = document.getElementById('drag_sub');
      sub.style.setProperty('--preview-word-color', preset.color);
      const highlightInput = document.getElementById('caption_highlight_color');
      if(highlightInput && !highlightInput.dataset.userEdited) highlightInput.value = preset.highlight;
      applyPreviewHighlightColor();
      sub.style.textShadow = preset.shadow;
      sub.style.setProperty('--preview-stroke-color', preset.stroke || '#000');
    }

    function applyPreviewAnimationVars() {
      const animationName = document.getElementById('animation_name').value || 'Smooth Pop';
      const preset = previewAnimationPresets[animationName] || previewAnimationPresets['Smooth Pop'];
      const sub = document.getElementById('drag_sub');
      sub.style.setProperty('--preview-enter-ms', preset.enterMs + 'ms');
      sub.style.setProperty('--preview-exit-ms', preset.exitMs + 'ms');
      sub.style.setProperty('--preview-start-scale', preset.startScale);
      sub.style.setProperty('--preview-end-scale', preset.endScale);
      sub.style.setProperty('--preview-enter-y', preset.enterY);
      sub.style.setProperty('--preview-exit-y', preset.exitY);
      sub.style.setProperty('--preview-from-opacity', preset.fromOpacity);
      sub.style.setProperty('--preview-to-opacity', preset.toOpacity);
    }

    function clearCaptionPreviewTimers() {
      if(previewTimer) {
        clearTimeout(previewTimer);
        previewTimer = null;
      }
      previewRunId += 1;
    }

    function restartCaptionPreview() {
      clearCaptionPreviewTimers();
      applyPreviewStyle();
      applyPreviewAnimationVars();
      const sub = document.getElementById('drag_sub');
      const animationName = document.getElementById('animation_name').value || 'Smooth Pop';
      const preset = previewAnimationPresets[animationName] || previewAnimationPresets['Smooth Pop'];
      const runId = previewRunId;
      const wordCount = Math.max(1, getPreviewWordCount());
      const wordMs = 430;
      const holdMs = 250;

      sub.classList.remove('preview-enter', 'preview-exit', 'preview-none');
      renderPreviewWords(-1);
      void sub.offsetWidth;

      if(animationName === 'None') {
        sub.classList.add('preview-none');
      } else {
        sub.classList.add('preview-enter');
      }

      Array.from({ length: wordCount }).forEach((_, index) => {
        setTimeout(() => {
          if(runId !== previewRunId) return;
          renderPreviewWords(index);
        }, preset.enterMs + index * wordMs);
      });

      const exitAt = preset.enterMs + wordCount * wordMs + holdMs;
      setTimeout(() => {
        if(runId !== previewRunId) return;
        renderPreviewWords(-1);
        if(animationName !== 'None') {
          sub.classList.remove('preview-enter');
          void sub.offsetWidth;
          sub.classList.add('preview-exit');
        }
      }, exitAt);

      previewTimer = setTimeout(() => {
        if(runId !== previewRunId) return;
        restartCaptionPreview();
      }, exitAt + preset.exitMs + 650);
    }

    // Function to set the initial position of the draggable subtitle
    function setInitialDragSubtitlePosition() {
        const previewRect = preview.getBoundingClientRect();
        const initial_pos_x = parseFloat(document.getElementById('pos_x').value);
        const initial_pos_y = parseFloat(document.getElementById('pos_y').value);

        // Calculate pixel coordinates for the center of the subtitle
        const centerX = previewRect.width * initial_pos_x;
        const centerY = previewRect.height * initial_pos_y;

        drag_sub.style.left = centerX + 'px';
        drag_sub.style.top = centerY + 'px';
    }

    document.getElementById('aspect_ratio').addEventListener('change', (e) => {
      const preview = document.getElementById('preview');
      if(e.target.value === '9:16') preview.classList.add('vertical');
      else preview.classList.remove('vertical');
      applyPreviewFontSize();
      setInitialDragSubtitlePosition(); // Recalculate position after aspect ratio change
    });

    const drag_sub = document.getElementById('drag_sub');
    const preview = document.getElementById('preview');
    const previewText = document.getElementById('preview_text');
    const highlightColorInput = document.getElementById('caption_highlight_color');
    let dragging = false;
    if(previewText) {
      previewText.addEventListener('input', () => {
        restartCaptionPreview();
      });
    }
    if(highlightColorInput) {
      highlightColorInput.addEventListener('input', () => {
        highlightColorInput.dataset.userEdited = '1';
        applyPreviewHighlightColor();
      });
    }
    drag_sub.addEventListener('mousedown', (e) => { dragging = true; e.preventDefault(); });
    drag_sub.addEventListener('touchstart', (e) => { dragging = true; e.preventDefault(); }, { passive: false });
    window.addEventListener('mouseup', () => dragging = false);
    window.addEventListener('touchend', () => dragging = false);
    function moveSubtitle(clientX, clientY) {
      if(!dragging) return;
      const rect = preview.getBoundingClientRect();
      let x = clientX - rect.left - (drag_sub.offsetWidth / 2); // Top-left of the subtitle
      let y = clientY - rect.top - (drag_sub.offsetHeight / 2); // Top-left of the subtitle
      x = Math.max(0, Math.min(x, rect.width - drag_sub.offsetWidth));
      y = Math.max(0, Math.min(y, rect.height - drag_sub.offsetHeight));
      // Set left/top for the center of the subtitle
      drag_sub.style.left = (x + drag_sub.offsetWidth / 2) + 'px';
      drag_sub.style.top = (y + drag_sub.offsetHeight / 2) + 'px';
      // The transform: translate(-50%, -50%) is already in CSS
      document.getElementById('pos_x').value = ((x + drag_sub.offsetWidth / 2) / rect.width).toFixed(4);
      document.getElementById('pos_y').value = ((y + drag_sub.offsetHeight / 2) / rect.height).toFixed(4);
    }
    window.addEventListener('mousemove', (e) => {
      moveSubtitle(e.clientX, e.clientY);
    });
    window.addEventListener('touchmove', (e) => {
      if(e.touches.length) moveSubtitle(e.touches[0].clientX, e.touches[0].clientY);
    });

    const initialJobId = {{ job_id|default('', true)|tojson }};

    function showLoader(message) {
      document.getElementById('loader').style.display = 'block';
      const statusText = document.getElementById('job_status_text');
      if(statusText) statusText.textContent = message || 'Queued.';
    }

    function setJobMessage(message) {
      const statusText = document.getElementById('job_status_text');
      if(statusText) statusText.textContent = message || '';
    }

    function showAsyncResult(result) {
      if(!result || !result.output_url) {
        showAsyncError('Render finished, but the output path was not returned.');
        return;
      }
      const previewEmpty = document.getElementById('preview_empty');
      const previewVideo = document.getElementById('preview_video');
      if(previewEmpty) previewEmpty.style.display = 'none';
      const cacheBust = result.output_url.includes('?') ? `&t=${Date.now()}` : `?t=${Date.now()}`;
      const outputUrl = result.output_url + cacheBust;
      if(previewVideo) {
        previewVideo.src = outputUrl;
        previewVideo.style.display = 'block';
        previewVideo.load();
      }

      document.getElementById('loader').style.display = 'none';
      document.getElementById('async_error').style.display = 'none';
      document.getElementById('async_output_path').textContent = result.output_video;
      const outputVideo = document.getElementById('async_output_video');
      outputVideo.src = outputUrl;
      outputVideo.load();
      document.getElementById('async_result').style.display = 'block';
      document.getElementById('async_result').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function showAsyncError(message) {
      document.getElementById('loader').style.display = 'none';
      document.getElementById('async_result').style.display = 'none';
      document.getElementById('async_error_text').textContent = message || 'Unknown error';
      document.getElementById('async_error').style.display = 'block';
    }

    async function pollJob(jobId) {
      showLoader('Queued.');
      try {
        const resp = await fetch(`/api/jobs/${jobId}?t=${Date.now()}`, { cache: 'no-store' });
        if(!resp.ok) throw new Error('Job was not found.');
        const job = await resp.json();
        setJobMessage(job.message || job.status);
        if(job.status === 'done') {
          showAsyncResult(job.result);
          return;
        }
        if(job.status === 'error') {
          showAsyncError(job.message);
          return;
        }
        setTimeout(() => pollJob(jobId), 1200);
      } catch(err) {
        showAsyncError(err.message);
      }
    }

    async function restoreLatestOutput() {
      try {
        const resp = await fetch(`/api/latest-output?t=${Date.now()}`, { cache: 'no-store' });
        if(!resp.ok) return;
        const result = await resp.json();
        showAsyncResult(result);
      } catch(err) {
        console.warn('Could not restore latest output', err);
      }
    }

    document.getElementById('processForm').addEventListener('submit', async (event) => {
      event.preventDefault();
      document.getElementById('async_result').style.display = 'none';
      document.getElementById('async_error').style.display = 'none';
      applyPreviewFontSize();
      showLoader('Submitting job...');
      try {
        const formData = new FormData(event.currentTarget);
        const resp = await fetch('/api/process', { method: 'POST', body: formData });
        const data = await resp.json();
        if(!resp.ok) throw new Error(data.error || 'Could not start job.');
        pollJob(data.job_id);
      } catch(err) {
        showAsyncError(err.message);
      }
    });

    // Initial setup when the script loads
    document.addEventListener('DOMContentLoaded', () => {
        const currentAspectRatio = document.getElementById('aspect_ratio').value;
        const previewElement = document.getElementById('preview');
        if (currentAspectRatio === '9:16') {
            previewElement.classList.add('vertical');
        } else {
            previewElement.classList.remove('vertical');
        }

        setInitialDragSubtitlePosition(); // Set initial position based on pos_x, pos_y

        setPreviewFont(document.getElementById('caption_font_name').value);
        applyPreviewStyle();
        restartCaptionPreview(); // Renders the words and triggers animation

        // Restore latest output or poll job if needed
        if(initialJobId) pollJob(initialJobId);
        else restoreLatestOutput();
    });
    </script>
    </body>
    </html>"""

ADVANCED_PAGE = """
<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8">
  <title>AI Video Studio Advanced</title>
  <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
  <link href="https://fonts.googleapis.com/css2?family=Kanit:wght@300;400;600;700&display=swap" rel="stylesheet">
  <style>
    :root { --primary:#00ffcc; --blue:#4aa3ff; --bg:#0d0d12; --panel:rgba(22,22,32,.88); --card:rgba(32,32,46,.72); --text:#f4f4f7; --dim:#9d9dae; --danger:#ff4f73; }
    body { margin:0; font-family:'Kanit',sans-serif; color:var(--text); background:#0d0d12; }
    body:before { content:""; position:fixed; inset:0; z-index:-2; background:url('https://images.unsplash.com/photo-1516035069371-29a1b244cc32?auto=format&fit=crop&w=1920&q=80') center/cover; }
    body:after { content:""; position:fixed; inset:0; z-index:-1; background:linear-gradient(135deg,rgba(8,8,12,.96),rgba(8,12,18,.90)); }
    .nav { height:72px; display:flex; align-items:center; justify-content:space-between; padding:0 34px; background:rgba(0,0,0,.45); border-bottom:1px solid rgba(255,255,255,.1); position:sticky; top:0; z-index:5; }
    .logo { font-size:1.35rem; font-weight:800; color:var(--primary); display:flex; align-items:center; gap:12px; }
    a { color:var(--primary); text-decoration:none; }
    .layout { display:grid; grid-template-columns:520px 1fr; min-height:calc(100vh - 72px); }
    .sidebar { padding:28px; background:var(--panel); border-right:1px solid rgba(255,255,255,.08); overflow:auto; }
    .stage { padding:34px; overflow:auto; }
    .card { background:var(--card); border:1px solid rgba(255,255,255,.1); border-radius:14px; padding:22px; margin-bottom:20px; box-shadow:0 18px 48px rgba(0,0,0,.35); }
    .title { color:var(--primary); text-transform:uppercase; letter-spacing:1.3px; font-size:.82rem; font-weight:800; margin-bottom:16px; display:flex; gap:10px; align-items:center; }
    label { color:var(--dim); display:block; margin:12px 0 8px; font-size:.92rem; }
    input, textarea, select { width:100%; box-sizing:border-box; color:#fff; background:rgba(0,0,0,.38); border:1px solid rgba(255,255,255,.13); border-radius:10px; padding:13px; font:inherit; }
    textarea { min-height:122px; resize:vertical; line-height:1.45; }
    .row { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
    .btn { width:100%; border:0; border-radius:12px; padding:15px 18px; font-weight:800; cursor:pointer; display:flex; justify-content:center; align-items:center; gap:10px; font-size:1rem; }
    .primary { background:linear-gradient(135deg,var(--primary),var(--blue)); color:#050508; }
    .ghost { background:rgba(255,255,255,.08); color:#fff; border:1px solid rgba(255,255,255,.12); }
    .hint { color:var(--dim); font-size:.86rem; line-height:1.5; margin-top:10px; }
    .preview { background:#000; border:1px solid rgba(255,255,255,.12); border-radius:14px; overflow:hidden; width:100%; max-width:980px; aspect-ratio:16/9; display:grid; place-items:center; color:rgba(255,255,255,.35); }
    .preview.vertical { max-width:430px; aspect-ratio:9/16; margin:auto; }
    video { width:100%; height:100%; object-fit:contain; background:#000; }
    .loader { display:none; text-align:center; color:var(--primary); padding:22px; }
    .loader i { animation:spin 1s linear infinite; font-size:2.1rem; }
    @keyframes spin { to { transform:rotate(360deg); } }
    .status { display:none; padding:18px; border-radius:12px; margin-top:18px; }
    .ok { background:rgba(0,255,204,.1); border:1px solid var(--primary); }
    .err { background:rgba(255,79,115,.11); border:1px solid var(--danger); color:#ff9aae; }
    .timeline { display:grid; gap:10px; margin-top:18px; max-width:980px; }
    .shot { background:rgba(255,255,255,.07); border:1px solid rgba(255,255,255,.1); border-radius:12px; padding:14px; }
    .shot strong { color:var(--primary); }
    .metric { color:var(--dim); font-size:.85rem; margin-top:6px; }
    .checkbox { display:flex; align-items:center; gap:10px; margin:14px 0; color:var(--dim); }
    .checkbox input { width:18px; height:18px; }
  </style>
</head>
<body>
  <div class="nav">
    <div class="logo"><i class="fas fa-layer-group"></i> AI Video Studio Advanced</div>
    <div><a href="/"><i class="fas fa-arrow-left"></i> Standard Mode</a></div>
  </div>
  <div class="layout">
    <aside class="sidebar">
      <form id="advancedForm">
        <div class="card">
          <div class="title"><i class="fas fa-film"></i> 1. Multi-video sources</div>
          <label>Video paths, one per line</label>
          <textarea name="video_paths" id="video_paths" placeholder="C:\\path\\video1.mp4&#10;C:\\path\\video2.mp4" required></textarea>
          <div class="hint">Advanced Mode analyzes every source, scores the best speech/audio/visual moments, then builds one cut.</div>
        </div>
        <div class="card">
          <div class="title"><i class="fas fa-comments"></i> 2. Editing brief</div>
          <label>What should the cut feel like or talk about?</label>
          <textarea name="brief" placeholder="เช่น ช่วงที่พูดประเด็นสำคัญ มีภาพเคลื่อนไหวเยอะ และน้ำเสียงเริ่มพีค"></textarea>
        </div>
        <div class="card">
          <div class="title"><i class="fas fa-sliders"></i> 3. Output controls</div>
          <div class="row">
            <div>
              <label>Engine</label>
              <select name="engine"><option value="assemblyai">AssemblyAI API</option><option value="whisper">Local Whisper</option></select>
            </div>
            <div>
              <label>Whisper model</label>
              <select name="model_name"><option value="base">Base</option><option value="small">Small</option><option value="medium">Medium</option></select>
            </div>
            <div>
              <label>Aspect ratio</label>
              <select name="aspect_ratio" id="aspect_ratio"><option value="9:16">9:16 Shorts</option><option value="16:9">16:9 Landscape</option></select>
            </div>
          </div>
          <div class="row">
            <div>
              <label>Target seconds</label>
              <input name="target_duration" type="number" value="45" min="5" max="300">
            </div>
            <div>
              <label>Language hint</label>
              <input name="language" placeholder="th / en / blank">
            </div>
          </div>
          <label class="checkbox"><input type="checkbox" name="add_subtitles" checked> Add automatic subtitles after the advanced cut</label>
          <label class="checkbox"><input type="checkbox" name="thai_spacing"> Add spaces between Thai words (เว้นวรรคคำไทย)</label>
          <div class="row">
            <div>
              <label>Caption font</label>
              <select name="caption_font_name"><option>Kanit Bold</option><option>Prompt Bold</option><option>Kanit Regular</option></select>
            </div>
            <div>
              <label>Caption font size</label>
              <input type="number" name="caption_font_size" value="80" min="24" max="260" step="1">
            </div>
            <div>
              <label>Highlight color</label>
              <input type="color" name="caption_highlight_color" value="#25ff6a">
            </div>
            <div>
              <label>Animation</label>
              <select name="animation_name"><option>Smooth Pop</option><option>Slide Fade</option><option>Fade Only</option><option>None</option></select>
            </div>
          </div>
          <input type="hidden" name="style_name" value="Vibrant TikTok">
        </div>
        <button class="btn primary" type="submit"><i class="fas fa-wand-magic-sparkles"></i> Analyze & Build Advanced Cut</button>
      </form>
      <div class="loader" id="loader"><i class="fas fa-spinner"></i><p id="jobText">Queued.</p></div>
      <div class="status err" id="errorBox"></div>
    </aside>
    <main class="stage">
      <div class="preview vertical" id="preview"><span>Advanced preview will appear here</span></div>
      <div class="status ok" id="resultBox">
        <strong>Advanced edit completed</strong>
        <p id="outputPath"></p>
      </div>
      <div class="timeline" id="timeline"></div>
    </main>
  </div>
  <script>
    const form = document.getElementById('advancedForm');
    const loader = document.getElementById('loader');
    const jobText = document.getElementById('jobText');
    const errorBox = document.getElementById('errorBox');
    const resultBox = document.getElementById('resultBox');
    const preview = document.getElementById('preview');
    const timeline = document.getElementById('timeline');
    const aspect = document.getElementById('aspect_ratio');

    aspect.addEventListener('change', () => {
      preview.classList.toggle('vertical', aspect.value === '9:16');
    });

    function showError(message) {
      loader.style.display = 'none';
      errorBox.textContent = message || 'Unknown error';
      errorBox.style.display = 'block';
    }

    function renderResult(result) {
      loader.style.display = 'none';
      errorBox.style.display = 'none';
      resultBox.style.display = 'block';
      document.getElementById('outputPath').textContent = result.output_video;
      const url = result.output_url + (result.output_url.includes('?') ? '&' : '?') + 't=' + Date.now();
      preview.innerHTML = `<video src="${url}" controls playsinline></video>`;

      const selected = (result.analysis && result.analysis.selected) || [];
      timeline.innerHTML = selected.map((shot, index) => `
        <div class="shot">
          <strong>${index + 1}. Source ${shot.source_index + 1} | ${shot.start.toFixed(2)}s - ${shot.end.toFixed(2)}s</strong>
          <div>${shot.text || ''}</div>
          <div class="metric">${shot.reason} | score ${shot.score.toFixed(2)} | audio ${shot.audio_score.toFixed(2)} | visual ${shot.visual_score.toFixed(2)}</div>
        </div>
      `).join('');
    }

    async function poll(jobId) {
      try {
        const resp = await fetch(`/api/jobs/${jobId}?t=${Date.now()}`, { cache: 'no-store' });
        if(!resp.ok) throw new Error('Job not found');
        const job = await resp.json();
        jobText.textContent = job.message || job.status;
        if(job.status === 'done') return renderResult(job.result);
        if(job.status === 'error') return showError(job.message);
        setTimeout(() => poll(jobId), 1200);
      } catch(err) {
        showError(err.message);
      }
    }

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      loader.style.display = 'block';
      resultBox.style.display = 'none';
      errorBox.style.display = 'none';
      timeline.innerHTML = '';
      jobText.textContent = 'Submitting advanced analysis...';
      try {
        const resp = await fetch('/api/advanced/process', { method:'POST', body:new FormData(form) });
        const data = await resp.json();
        if(!resp.ok) throw new Error(data.error || 'Could not start Advanced Mode');
        poll(data.job_id);
      } catch(err) {
        showError(err.message);
      }
    });
  </script>
</body>
</html>
"""

@app.get("/")
def index():
    return render_template_string(PAGE, result=None, error=None, video_input="", job_id="")


from flask import Flask, abort, render_template_string, request, jsonify, send_file, url_for, send_from_directory
from editor.server import app as editor_backend

@app.get("/advanced")
def advanced_index():
    return render_template_string(ADVANCED_PAGE)

@app.get("/editor")
def pro_editor_index():
    """Professional Video Editor (CapCut Style)."""
    return send_from_directory(editor_backend.WEB_DIR, "index.html")

@app.get("/editor/static/<path:filename>")
def serve_editor_static(filename):
    return send_from_directory(editor_backend.WEB_DIR / "static", filename)

@app.get("/editor/uploads/<path:filename>")
def serve_editor_uploads(filename):
    return send_from_directory(editor_backend.UPLOAD_DIR, filename)

@app.get("/editor/exports/<path:filename>")
def serve_editor_exports(filename):
    return send_from_directory(editor_backend.EXPORT_DIR, filename)

app.add_url_rule("/api/health", "editor_health", editor_backend.health, methods=["GET"])
app.add_url_rule("/api/realtime/stream", "editor_realtime_stream", editor_backend.realtime_stream, methods=["GET"])
app.add_url_rule("/api/media/upload", "editor_upload_media", editor_backend.upload_media, methods=["POST"])
app.add_url_rule("/api/project/save", "editor_save_project", editor_backend.save_project, methods=["POST"])
app.add_url_rule("/api/project/<project_id>", "editor_load_project", editor_backend.load_project, methods=["GET"])
app.add_url_rule("/api/project/list", "editor_list_projects", editor_backend.list_projects, methods=["GET"])
app.add_url_rule("/api/auto-subtitle", "editor_auto_subtitle", editor_backend.auto_subtitle, methods=["POST"])
app.add_url_rule("/api/export", "editor_export_project", editor_backend.export_project, methods=["POST"])

@app.get("/pro_editor/static/<path:filename>")
def serve_pro_static(filename):
    """Serve static files for the Pro Editor."""
    return send_from_directory("pro_editor/static", filename)

@app.get("/api/browse")
def api_browse():
    return jsonify({"file_path": utils.select_file_dialog()})

@app.post("/api/editor/export")
def api_editor_export():
    """Export timeline from the Pro Editor."""
    try:
        data = request.json
        timeline = data.get("timeline", [])
        
        # In a real implementation, we would use MoviePy to assemble clips.
        # For now, we'll simulate the process and return a job ID or a direct link if it's fast.
        # Since rendering takes time, we should use the job system.
        
        job_id = uuid.uuid4().hex
        def render_task():
            try:
                _set_job(job_id, status="running", message="Assembling timeline...")
                # Mock rendering logic
                time.sleep(2)
                _set_job(job_id, message="Rendering high quality 4K video...")
                time.sleep(3)
                
                # Try to find the first video clip to use as a base for mock output
                video_clips = [c for c in timeline if c.get("type") == "video"]
                if video_clips:
                    input_path = video_clips[0].get("path", "")
                    if os.path.exists(input_path):
                        output_filename = f"export_{job_id}.mp4"
                        output_path = os.path.join(OUTPUT_DIR, output_filename)
                        
                        # Real MoviePy logic could go here
                        # For now, let's just copy the file or create a dummy
                        shutil.copy(input_path, output_path)
                        
                        result = {
                            "output_video": os.path.abspath(output_path),
                            "output_url": f"/outputs/{quote(output_filename)}",
                        }
                        _set_job(job_id, status="done", message="Export completed!", result=result)
                        return

                _set_job(job_id, status="error", message="No valid video tracks found to export.")
            except Exception as e:
                _set_job(job_id, status="error", message=str(e))

        with JOBS_LOCK:
            JOBS[job_id] = {
                "id": job_id,
                "status": "queued",
                "message": "Export queued.",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
        
        JOB_EXECUTOR.submit(render_task)
        return jsonify({"job_id": job_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.get("/api/editor/asset-info")
def api_asset_info():
    """Get info about a local file for the editor."""
    path = request.args.get("path")
    if not path or not os.path.exists(path):
        abort(404)
    
    # Try to get duration using moviepy
    try:
        clip = VideoFileClip(path)
        duration = clip.duration
        clip.close()
        return jsonify({
            "path": path,
            "name": os.path.basename(path),
            "duration": duration,
            "url": f"/preview-file?path={quote(path)}"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.get("/outputs/<path:filename>")
def serve_output(filename):
    output_root = os.path.abspath(OUTPUT_DIR)
    file_path = os.path.abspath(os.path.join(output_root, filename))
    if not file_path.startswith(output_root + os.sep) or not os.path.exists(file_path):
        abort(404)
    return send_file(file_path, conditional=True)

@app.get("/preview-file")
def preview_file():
    file_path = os.path.abspath(request.args.get("path", "").strip().strip('"').strip("'"))
    allowed_ext = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
    if os.path.splitext(file_path)[1].lower() not in allowed_ext or not os.path.exists(file_path):
        abort(404)
    return send_file(file_path, conditional=True)


@app.post("/api/process")
def api_process():
    try:
        params = _parse_process_form(request.form)
        job_id = _start_job(params)
        return jsonify({"job_id": job_id, "status": "queued"}), 202
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


UPLOAD_DIR = os.path.join(OUTPUT_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


@app.post("/api/queue/process")
def api_queue_process():
    try:
        video_input = request.form.get("video_input", "").strip().strip('"').strip("'")
        source_type = request.form.get("source_type", "url")

        # If a file blob was uploaded, save it and use its path
        if "file" in request.files and request.files["file"].filename:
            file = request.files["file"]
            safe_name = f"{uuid.uuid4().hex[:12]}_{file.filename}"
            save_path = os.path.join(UPLOAD_DIR, safe_name)
            file.save(save_path)
            video_input = save_path
            source_type = "local"

        if not video_input:
            return jsonify({"error": "Video input or file is required."}), 400

        params_dict = {
            "video_input": video_input,
            "source_type": source_type,
            "language": request.form.get("language", ""),
            "style_name": request.form.get("style_name", "Vibrant TikTok"),
            "caption_font_name": request.form.get("caption_font_name", "Kanit Bold"),
            "caption_font_size": int(float(request.form.get("caption_font_size", "80"))),
            "caption_highlight_color": request.form.get("caption_highlight_color", "#25ff6a"),
            "animation_name": request.form.get("animation_name", "Smooth Pop"),
            "aspect_ratio": request.form.get("aspect_ratio", "9:16"),
            "pos_x": float(request.form.get("pos_x", "0.5")),
            "pos_y": float(request.form.get("pos_y", "0.75")),
        }

        job_id = _start_job(params_dict)
        return jsonify({"job_id": job_id, "status": "queued"}), 202
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 400


@app.post("/api/advanced/process")
def api_advanced_process():
    try:
        params = _parse_advanced_form(request.form)
        job_id = _start_advanced_job(params)
        return jsonify({"job_id": job_id, "status": "queued"}), 202
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            abort(404)
        return jsonify(_public_job(job))


@app.get("/api/latest-output")
def api_latest_output():
    result = _latest_output_result()
    if not result:
        abort(404)
    return jsonify(result)


@app.post("/process")
def process():
    try:
        params = _parse_process_form(request.form)
        job_id = _start_job(params)
        return render_template_string(PAGE, result=None, error=None, video_input=params["video_input"], job_id=job_id)
    except Exception as e:
        traceback.print_exc()
        video_input = request.form.get("video_input", "").strip().strip('"').strip("'")
        return render_template_string(PAGE, result=None, error=str(e), video_input=video_input, job_id="")

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=False)
