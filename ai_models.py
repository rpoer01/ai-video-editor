from faster_whisper import WhisperModel
import os

_WHISPER_MODELS = {}
MODEL_NAME = "small"


def get_whisper_model(model_name: str = None):
    key = model_name or MODEL_NAME
    if key not in _WHISPER_MODELS:
        _WHISPER_MODELS[key] = WhisperModel(key, device="cpu", compute_type="int8", cpu_threads=4, num_workers=2)
    return _WHISPER_MODELS[key]


def transcribe(audio_path: str, language: str = None, model_name: str = None):
    model_name = model_name or MODEL_NAME
    model = get_whisper_model(model_name)
    print(f"[*] Whisper ({model_name}): Transcribing {os.path.basename(audio_path)}...")
    segments_gen, info = model.transcribe(
        audio_path,
        language=language or None,
        beam_size=5,
        best_of=5,
        patience=2.0,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500, threshold=0.5),
        word_timestamps=True,
        condition_on_previous_text=True,
        no_speech_threshold=0.6,
        compression_ratio_threshold=2.0,
        log_prob_threshold=-1.0,
    )
    
    segments = []
    for seg in segments_gen:
        if seg.words:
            words = [{"word": w.word, "start": w.start, "end": w.end, "confidence": w.probability} for w in seg.words]
        else:
            words = [{"word": seg.text, "start": seg.start, "end": seg.end, "confidence": 1.0}]
        segments.append({
            "text": seg.text,
            "start": seg.start,
            "end": seg.end,
            "words": words
        })

    detected_lang = info.language if info else language or "th"
    return {
        "text": " ".join(s["text"] for s in segments),
        "segments": segments,
        "language": detected_lang
    }
