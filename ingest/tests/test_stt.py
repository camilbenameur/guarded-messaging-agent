"""Tests for `ingest.stt.WhisperSTT` — the real faster-whisper STT hook.

Exercises actual transcription against the committed OGG fixtures + their
ground-truth `.txt` files (`tests/fixtures/audio/`), plus the end-to-end
headline path: ingest scenario -> `Worker.process_pending()` -> search finds
a message whose only text anywhere comes from a transcribed voice note.

Model-dependent tests share a module-scoped `loaded_stt` fixture that loads
the `WHISPER_MODEL` (default `small`, see `.env.example`) once — real
network download on first run, cached after under `HF_HOME=/models`
(`ingest/Dockerfile`, `./data/models` volume in `docker-compose.yml`). If
the model genuinely can't be loaded (e.g. no network in a CI sandbox), the
model-dependent tests are skipped rather than failing — but a skip must
not hide a broken download in CI: with `REQUIRE_STT=1` (set in
`.github/workflows/ci.yml`) a model that cannot be loaded fails the run
instead. On a dev machine with network access these tests are expected to
actually pass.

Robustness tests (empty/corrupt audio) use a plain, unloaded `WhisperSTT` —
they exercise the early-return failure paths that never touch the model, so
they must run regardless of model availability.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from shared.fake_bridge import FakeBridge
from shared.store import Store

from ingest import stt as stt_module
from ingest.stt import FAILURE_TEXT, WhisperSTT, _ffmpeg_to_pcm16k_mono, _pcm_wav_to_float32
from ingest.worker import Worker

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
AUDIO_DIR = FIXTURES_DIR / "audio"
SCENARIO_PATH = FIXTURES_DIR / "scenario.json"


def _normalize(text: str) -> str:
    """lowercase + strip accents, for fuzzy substring checks against real
    ASR output (normalize case/accents; fuzzy — assert key
    tokens, not exact strings).
    """
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in nfkd if not unicodedata.combining(c))


_WORD_RE = re.compile(r"\w+")


@pytest.fixture()
def stt_instance() -> WhisperSTT:
    """An unloaded `WhisperSTT` — for the failure paths that return before
    ever touching ffmpeg/the model, so these tests run even if the model
    can't be downloaded.
    """
    return WhisperSTT()


REQUIRE_STT_ENV = "REQUIRE_STT"


def _load_or_skip(client: WhisperSTT, require: bool) -> WhisperSTT:
    """Load the model; if that fails, skip the test, or fail it when `require`
    is set (CI), so a blocked download cannot leave the voice-note tests
    silently untested behind a green run.
    """
    try:
        client._load_model()
    except Exception as exc:  # environment-dependent (no network, no cache)
        message = f"faster-whisper model {client.model_name!r} unavailable: {exc}"
        if require:
            pytest.fail(f"{message} ({REQUIRE_STT_ENV} is set)", pytrace=False)
        pytest.skip(message)
    return client


@pytest.fixture(scope="module")
def loaded_stt() -> WhisperSTT:
    require = os.environ.get(REQUIRE_STT_ENV, "").strip().lower() in ("1", "true", "yes", "on")
    return _load_or_skip(WhisperSTT(), require)


class _BrokenModel(WhisperSTT):
    def _load_model(self) -> None:
        raise OSError("offline")


def test_unavailable_model_skips_by_default_and_fails_when_required() -> None:
    with pytest.raises(pytest.skip.Exception, match="offline"):
        _load_or_skip(_BrokenModel(), require=False)
    with pytest.raises(pytest.fail.Exception, match=f"{REQUIRE_STT_ENV} is set"):
        _load_or_skip(_BrokenModel(), require=True)


# -- real transcription quality, against committed fixtures + ground truth -----


def test_transcribes_french_rdv_clip_with_key_tokens(loaded_stt: WhisperSTT) -> None:
    """Ground truth (`fr_meeting.txt`): "On se voit demain à 15h pour le
    rendez-vous." — the headline "rdv demain 15h" clip.
    """
    audio_bytes = (AUDIO_DIR / "fr_meeting.ogg").read_bytes()
    result = loaded_stt.transcribe(audio_bytes, {})

    assert result.text != FAILURE_TEXT
    normalized = _normalize(result.text)
    assert "demain" in normalized
    assert "15" in normalized
    assert result.language == "fr"


def test_transcribes_french_dossier_clip(loaded_stt: WhisperSTT) -> None:
    """Ground truth (`fr_dossier.txt`): "Le dossier a été envoyé au client
    ce matin."
    """
    audio_bytes = (AUDIO_DIR / "fr_dossier.ogg").read_bytes()
    result = loaded_stt.transcribe(audio_bytes, {})

    assert result.text != FAILURE_TEXT
    assert "dossier" in _normalize(result.text)
    assert result.language == "fr"


def test_transcribes_english_report_clip(loaded_stt: WhisperSTT) -> None:
    """Ground truth (`en_report.txt`): "Can you send me the report before
    Friday morning?"
    """
    audio_bytes = (AUDIO_DIR / "en_report.ogg").read_bytes()
    result = loaded_stt.transcribe(audio_bytes, {})

    assert result.text != FAILURE_TEXT
    assert "report" in _normalize(result.text)
    assert result.language == "en"


def test_transcribes_english_meeting_clip_with_duration_and_confidence(
    loaded_stt: WhisperSTT,
) -> None:
    """Ground truth (`en_meeting.txt`): "The meeting has been moved to
    three PM." Also covers the `(text, language, duration, confidence)`
    return shape end to end.
    """
    audio_bytes = (AUDIO_DIR / "en_meeting.ogg").read_bytes()
    result = loaded_stt.transcribe(audio_bytes, {})

    assert result.text != FAILURE_TEXT
    assert "meeting" in _normalize(result.text)
    assert result.language == "en"
    assert result.duration is not None
    assert result.duration > 0
    assert result.confidence is not None
    assert 0.0 < result.confidence <= 1.0


# -- robustness: empty/corrupt audio never poisons the loop --------------------


def test_an_empty_whisper_model_means_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHISPER_MODEL", "")  # `WHISPER_MODEL=` in .env
    assert WhisperSTT().model_name == stt_module.DEFAULT_MODEL


def test_empty_audio_returns_failure_sentinel(stt_instance: WhisperSTT) -> None:
    result = stt_instance.transcribe(b"", {})
    assert result.text == FAILURE_TEXT
    assert result.confidence == 0.0


def test_corrupt_audio_returns_failure_sentinel(stt_instance: WhisperSTT) -> None:
    garbage = b"not a real audio container, just garbage bytes" * 20
    result = stt_instance.transcribe(garbage, {})
    assert result.text == FAILURE_TEXT
    assert result.confidence == 0.0


# -- end-to-end headline test: ingest -> process_pending -> search -------------


def test_headline_ingest_process_pending_search_finds_voice_note(
    loaded_stt: WhisperSTT, tmp_path: Path
) -> None:
    """The differentiator: a keyword spoken *only* in a voice note (never
    typed as text anywhere in `scenario.json`) is searchable once the
    derivation pass runs. This is the headline demo test: searching for
    a keyword spoken only in a voice note returns that message.
    """
    store = Store(tmp_path / "messages.db")
    bridge = FakeBridge(SCENARIO_PATH)
    media_dir = tmp_path / "media"
    worker = Worker(bridge=bridge, store=store, stt=loaded_stt, media_dir=media_dir)

    worker.run_once()
    updated = worker.process_pending(modality="audio")
    assert updated > 0

    # Sanity: "rendez" (from "rendez-vous", fr_meeting.ogg / evt-002) never
    # appears in any scenario text message — only in the transcribed audio.
    for event in bridge.events:
        if event.text:
            assert "rendez" not in _normalize(event.text)

    results = store.search("rendez")
    assert any(r["id"] == "evt-002" for r in results)

    msg = store.get_message("evt-002")
    assert msg is not None
    assert msg["processed"] == 1
    assert msg["content_text"] != "[voice note]"
    assert "demain" in _normalize(msg["content_text"])
    assert msg["media_meta"]["kind"] == "audio"
    assert msg["media_meta"]["language"] == "fr"
    assert isinstance(msg["media_meta"]["confidence"], float)
    assert isinstance(msg["media_meta"]["duration"], float)
    # Original transport media_meta (from scenario.json) survives alongside
    # the derived STT fields.
    assert msg["media_meta"]["mime"] == "audio/ogg"


# -- bounds on decoding untrusted audio (no model needed) -----------------------------


def test_decoded_audio_is_capped_at_max_seconds() -> None:
    audio_bytes = (AUDIO_DIR / "en_meeting.ogg").read_bytes()  # about 2.8 s of speech
    full = _pcm_wav_to_float32(_ffmpeg_to_pcm16k_mono(audio_bytes))
    capped = _pcm_wav_to_float32(_ffmpeg_to_pcm16k_mono(audio_bytes, max_seconds=1))

    assert full.size > 2.5 * 16000
    assert 0.9 * 16000 <= capped.size <= 1.1 * 16000


class _FixedModel:
    def transcribe(self, audio: object, vad_filter: bool) -> tuple[list, SimpleNamespace]:
        segment = SimpleNamespace(text=" the first part ", avg_logprob=-0.1)
        return [segment], SimpleNamespace(duration=1.0, language="en")


@pytest.mark.parametrize(
    ("cap", "text"), [(1, "the first part (truncated)"), (60, "the first part")]
)
def test_a_transcript_cut_at_the_cap_says_so(
    stt_instance: WhisperSTT,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cap: int,
    text: str,
) -> None:
    def decode(data: bytes) -> bytes:
        return _ffmpeg_to_pcm16k_mono(data, max_seconds=cap)

    monkeypatch.setattr(stt_module, "MAX_AUDIO_SECONDS", cap)
    monkeypatch.setattr(stt_module, "_ffmpeg_to_pcm16k_mono", decode)
    monkeypatch.setattr(stt_instance, "_load_model", _FixedModel)
    clip = (AUDIO_DIR / "en_meeting.ogg").read_bytes()  # about 2.8 s of speech

    assert stt_instance.transcribe(clip, {}).text == text
    assert ("audio_truncated" in caplog.text) is (cap == 1)


def test_ffmpeg_that_runs_too_long_is_killed_and_transcribe_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_bytes = (AUDIO_DIR / "en_meeting.ogg").read_bytes()
    with pytest.raises(subprocess.TimeoutExpired):
        _ffmpeg_to_pcm16k_mono(audio_bytes, timeout=0.001)

    def too_slow(data: bytes) -> bytes:
        return _ffmpeg_to_pcm16k_mono(data, timeout=0.001)

    monkeypatch.setattr("ingest.stt._ffmpeg_to_pcm16k_mono", too_slow)
    result = WhisperSTT().transcribe(audio_bytes, {})
    assert result.text == FAILURE_TEXT and result.confidence == 0.0


_DASH_MANIFEST = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT4S"
     profiles="urn:mpeg:dash:profile:isoff-main:2011">
<Period><AdaptationSet mimeType="audio/mp4"><Representation id="a" bandwidth="1000">
<SegmentList duration="4"><Initialization sourceURL="{url}/init"/><SegmentURL media="{url}/1"/>
</SegmentList></Representation></AdaptationSet></Period></MPD>"""


def test_a_manifest_sent_as_a_voice_note_makes_no_request(stt_instance: WhisperSTT) -> None:
    """Anyone can send a voice note, so its bytes must not choose a URL to fetch."""
    hits: list[str] = []

    class Recorder(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_error(404)

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Recorder) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        manifest = _DASH_MANIFEST.format(url=f"http://127.0.0.1:{server.server_port}")
        result = stt_instance.transcribe(manifest.encode(), {})
        server.shutdown()

    assert hits == []
    assert result.text == FAILURE_TEXT


def test_a_model_load_failure_logs_its_cause(
    stt_instance: WhisperSTT, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def no_model() -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(stt_module, "_ffmpeg_to_pcm16k_mono", lambda data: b"wav")
    monkeypatch.setattr(stt_module, "_pcm_wav_to_float32", lambda data: _OneSample())
    monkeypatch.setattr(stt_instance, "_load_model", no_model)
    assert stt_instance.transcribe(b"ogg", {}).text == FAILURE_TEXT
    assert "no space left on device" in caplog.text


class _OneSample:
    size = 1
