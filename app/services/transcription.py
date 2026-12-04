"""Shared, privacy-conscious clients for speech transcription services.

Two speech-to-text engines are supported:

* **WhisperX** (``whisperx``) – the ``whisper-asr-webservice`` style API which
  accepts ``POST /asr`` with an ``audio_file`` upload and options as URL query
  parameters.
* **whisper.cpp** (``whispercpp``) – the ``whisper-server`` HTTP example which
  accepts ``POST /inference`` (or the full URL configured in
  ``WHISPERCPP_BASE_URL``) with a ``file`` upload and options as multipart
  form fields.

Both return JSON with a ``text`` key and (optionally) timed ``segments``, so
callers share a single response parser.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services import llm_usage

ENGINE_WHISPERX = "whisperx"
ENGINE_WHISPERCPP = "whispercpp"
TRANSCRIPTION_ENGINES: tuple[str, ...] = (ENGINE_WHISPERX, ENGINE_WHISPERCPP)

ENGINE_LABELS: dict[str, str] = {
    ENGINE_WHISPERX: "WhisperX",
    ENGINE_WHISPERCPP: "whisper.cpp",
}

_ENV_PREFIXES: dict[str, str] = {
    ENGINE_WHISPERX: "WHISPERX",
    ENGINE_WHISPERCPP: "WHISPERCPP",
}


class TranscriptionUnavailable(RuntimeError):
    """The configured transcription service cannot be used."""


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    segments: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class AsrRequest:
    """Engine-specific HTTP request shape for a single transcription call."""

    url: str
    file_field: str
    params: dict[str, str] = field(default_factory=dict)
    data: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)


def _env_enabled(value: str | None) -> bool:
    return (value or "").strip().lower() not in {"", "0", "false", "no", "off"}


def normalise_engine(value: Any) -> str:
    """Return a supported engine identifier, defaulting to WhisperX."""

    candidate = str(value or "").strip().lower().replace(".", "").replace("-", "").replace("_", "")
    return ENGINE_WHISPERCPP if candidate == ENGINE_WHISPERCPP else ENGINE_WHISPERX


def engine_label(engine: str) -> str:
    return ENGINE_LABELS.get(normalise_engine(engine), ENGINE_LABELS[ENGINE_WHISPERX])


def resolve_engine_from_environment() -> str:
    """Choose the transcription engine for env-configured transcription.

    ``TRANSCRIPTION_ENGINE`` selects an engine explicitly. When it is unset the
    first engine with a configured base URL wins (WhisperX before whisper.cpp)
    so existing WhisperX deployments keep their behaviour.
    """

    explicit = os.getenv("TRANSCRIPTION_ENGINE", "").strip()
    if explicit:
        return normalise_engine(explicit)
    for engine in TRANSCRIPTION_ENGINES:
        if os.getenv(f"{_ENV_PREFIXES[engine]}_BASE_URL", "").strip():
            return engine
    return ENGINE_WHISPERX


def _whispercpp_url(base: str) -> str:
    """Use a configured URL with a path as-is; otherwise append ``/inference``.

    Operators can point at whatever route their whisper.cpp server exposes
    (e.g. ``/v1/audio/transcriptions``) without a code change.
    """

    if urlsplit(base).path.strip("/"):
        return base
    return f"{base}/inference"


# Context given to Whisper before the audio. It steers spelling, casing and
# punctuation towards a support phone call, which noticeably improves accuracy
# on short, noisy telephone audio. ``TRANSCRIPTION_PROMPT`` replaces it;
# ``TRANSCRIPTION_PROMPT=off`` sends none.
DEFAULT_TRANSCRIPTION_PROMPT = (
    "Hello, thanks for calling. This is a phone call with an IT support team "
    "about computers, laptops, email, Microsoft 365, Outlook, Teams, passwords, "
    "printers, Wi-Fi and the network."
)
_PROMPT_DISABLED = {"off", "none", "false", "0", "no"}
DEFAULT_WHISPERCPP_BEAM_SIZE = 5


def transcription_prompt() -> str:
    """Return the configured transcription prompt, or ``""`` when disabled."""

    configured = os.getenv("TRANSCRIPTION_PROMPT", "").strip()
    if configured.lower() in _PROMPT_DISABLED:
        return ""
    return configured or DEFAULT_TRANSCRIPTION_PROMPT


def _whispercpp_beam_size() -> int:
    raw = os.getenv("WHISPERCPP_BEAM_SIZE", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_WHISPERCPP_BEAM_SIZE
    except ValueError:
        return DEFAULT_WHISPERCPP_BEAM_SIZE
    return min(max(value, 1), 10)


# Whisper returns nothing until the whole file is transcribed, so a long call
# needs a much longer wait than a short one: on CPU a 57-minute recording can
# easily take more than the old fixed five minutes. The wait is the minimum
# (``TRANSCRIPTION_TIMEOUT_SECONDS``) plus twice the audio length, capped.
DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS = 300.0
MAX_TRANSCRIPTION_TIMEOUT_SECONDS = 4 * 3600.0
UNKNOWN_DURATION_TIMEOUT_SECONDS = 3600.0
_TIMEOUT_PER_AUDIO_SECOND = 2.0
_CONNECT_TIMEOUT_SECONDS = 30.0


def _minimum_timeout_seconds() -> float:
    raw = os.getenv("TRANSCRIPTION_TIMEOUT_SECONDS", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS
    return min(max(value, 30.0), MAX_TRANSCRIPTION_TIMEOUT_SECONDS)


def transcription_timeout(duration_seconds: float | None) -> httpx.Timeout:
    """Return the HTTP timeout for transcribing audio *duration_seconds* long."""

    minimum = _minimum_timeout_seconds()
    duration = _as_float(duration_seconds)
    if duration is None or duration <= 0:
        wait = max(minimum, UNKNOWN_DURATION_TIMEOUT_SECONDS)
    else:
        wait = minimum + duration * _TIMEOUT_PER_AUDIO_SECOND
    wait = min(wait, MAX_TRANSCRIPTION_TIMEOUT_SECONDS)
    return httpx.Timeout(wait, connect=_CONNECT_TIMEOUT_SECONDS)


def build_asr_request(
    engine: str,
    base_url: str,
    *,
    api_key: str = "",
    language: str = "",
    prompt: str | None = None,
) -> AsrRequest:
    """Build the request URL, upload field and options for *engine*.

    *prompt* defaults to :func:`transcription_prompt`; pass ``""`` for none.
    """

    base = (base_url or "").strip().rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    if prompt is None:
        prompt = transcription_prompt()
    if normalise_engine(engine) == ENGINE_WHISPERCPP:
        # whisper-server reads options from multipart form fields;
        # ``verbose_json`` includes the timed segments used for stereo merging
        # and the confidence values used to drop hallucinated segments. Beam
        # search with temperature fallback is more accurate than the server's
        # greedy default, and non-speech tokens ("[BLANK_AUDIO]") are suppressed.
        data = {
            "response_format": "verbose_json",
            "temperature": "0.0",
            "temperature_inc": "0.2",
            "beam_size": str(_whispercpp_beam_size()),
            "suppress_non_speech": "true",
        }
        if language:
            data["language"] = language
        if prompt:
            data["prompt"] = prompt
        return AsrRequest(url=_whispercpp_url(base), file_field="file", data=data, headers=headers)
    # WhisperX /asr uses FastAPI Query(...) parameters, so options MUST be URL
    # query parameters; form fields are silently ignored. ``vad_filter`` skips
    # silence, which is where Whisper invents text.
    params = {"output": "json", "vad_filter": "true"}
    if language:
        params["language"] = language
    if prompt:
        params["initial_prompt"] = prompt
    return AsrRequest(url=f"{base}/asr", file_field="audio_file", params=params, headers=headers)


# Whisper's own thresholds for treating a segment as silence or a decoding
# failure (see openai-whisper ``transcribe``).
_NO_SPEECH_THRESHOLD = 0.6
_LOGPROB_THRESHOLD = -1.0
_COMPRESSION_RATIO_THRESHOLD = 2.4


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalised_words(text: str) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text.lower()).split())


def clean_segments(
    segments: Any, *, prompt: str | None = None
) -> list[dict[str, Any]]:
    """Drop segments Whisper most likely hallucinated.

    Removes segments that Whisper scores as silence with low confidence,
    repetition loops (high compression ratio), echoes of the prompt, empty
    text and immediate repeats of the previous segment (three or more words,
    so short replies such as "Yes." twice are kept). Segments without
    scores are kept.
    """

    if prompt is None:
        prompt = transcription_prompt()
    prompt_words = _normalised_words(prompt)
    cleaned: list[dict[str, Any]] = []
    previous = ""
    for segment in segments or ():
        if not isinstance(segment, dict):
            continue
        text = str(segment.get("text") or "").strip()
        words = _normalised_words(text)
        if not words:
            continue
        no_speech = _as_float(segment.get("no_speech_prob"))
        avg_logprob = _as_float(segment.get("avg_logprob"))
        compression = _as_float(segment.get("compression_ratio"))
        if (
            no_speech is not None
            and avg_logprob is not None
            and no_speech > _NO_SPEECH_THRESHOLD
            and avg_logprob < _LOGPROB_THRESHOLD
        ):
            continue
        if compression is not None and compression > _COMPRESSION_RATIO_THRESHOLD:
            continue
        if prompt_words and len(words) >= 12 and words in prompt_words:
            continue
        if words == previous and len(words.split()) >= 3:
            continue
        previous = words
        cleaned.append({**segment, "text": text})
    return cleaned


@dataclass(frozen=True)
class TranscriptionSettings:
    base_url: str
    api_key: str = ""
    language: str = ""
    stereo_split: bool = False
    engine: str = ENGINE_WHISPERX

    @classmethod
    def from_environment(cls, engine: str | None = None) -> "TranscriptionSettings":
        selected = normalise_engine(engine) if engine else resolve_engine_from_environment()
        prefix = _ENV_PREFIXES[selected]
        return cls(
            base_url=os.getenv(f"{prefix}_BASE_URL", "").strip().rstrip("/"),
            api_key=os.getenv(f"{prefix}_API_KEY", "").strip(),
            language=os.getenv(f"{prefix}_LANGUAGE", "").strip(),
            stereo_split=_env_enabled(os.getenv(f"{prefix}_STEREO_SPLIT")),
            engine=selected,
        )



async def record_transcription_usage(
    engine: str,
    *,
    status: str,
    started: float,
    transcript: str | None = None,
    webhook_event_id: int | None = None,
) -> None:
    """Record one speech transcription on the LLM Usage page. Never raises.

    ASR services do not report tokens, so output tokens are estimated from
    the transcript text; ``started`` is a ``time.monotonic()`` reading.
    """

    await llm_usage.record_usage(
        feature=llm_usage.SPEECH_TRANSCRIPTION_FEATURE,
        provider=normalise_engine(engine),
        model=engine_label(normalise_engine(engine)),
        status=status,
        usage=None,
        response_text=transcript,
        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        webhook_event_id=webhook_event_id,
    )


class TranscriptionClient:
    """Small reusable ASR client which never logs audio or transcripts."""

    def __init__(self, settings: TranscriptionSettings | None = None, *, timeout: float = 300.0) -> None:
        self.settings = settings or TranscriptionSettings.from_environment()
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.settings.base_url)

    async def transcribe(self, audio_path: str | Path, *, filename: str | None = None) -> TranscriptionResult:
        label = engine_label(self.settings.engine)
        if not self.available:
            raise TranscriptionUnavailable(f"{label} endpoint is not configured")
        path = Path(audio_path)
        if not path.is_file():
            raise TranscriptionUnavailable("audio is unavailable")
        request = build_asr_request(
            self.settings.engine, self.settings.base_url,
            api_key=self.settings.api_key, language=self.settings.language,
        )
        started = time.monotonic()
        try:
            result = await self._post(request, path, filename, label)
        except TranscriptionUnavailable:
            await record_transcription_usage(self.settings.engine, status="failed", started=started)
            raise
        await record_transcription_usage(
            self.settings.engine, status="succeeded", started=started, transcript=result.text
        )
        return result

    async def _post(
        self, request: AsrRequest, path: Path, filename: str | None, label: str
    ) -> TranscriptionResult:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                with path.open("rb") as audio:
                    response = await client.post(
                        request.url, params=request.params, data=request.data, headers=request.headers,
                        files={request.file_field: (filename or path.name, audio, "audio/wav")},
                    )
                    response.raise_for_status()
        except (OSError, httpx.HTTPError) as exc:
            # Do not include response bodies, URLs containing credentials, or file paths.
            raise TranscriptionUnavailable(f"{label} request failed ({type(exc).__name__})") from exc
        try:
            payload = response.json()
        except ValueError:
            text, segments = response.text.strip(), ()
        else:
            if not isinstance(payload, dict):
                raise TranscriptionUnavailable(f"{label} returned an invalid response")
            text = str(payload.get("text") or "").strip()
            raw_segments = [item for item in (payload.get("segments") or ()) if isinstance(item, dict)]
            segments = tuple(clean_segments(raw_segments))
            if raw_segments and segments:
                text = " ".join(item["text"] for item in segments)
        if not text:
            raise TranscriptionUnavailable(f"{label} returned an empty transcription")
        return TranscriptionResult(text=text, segments=segments)

