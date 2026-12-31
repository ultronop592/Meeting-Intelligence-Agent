"""
test_transcription.py — Unit tests for the audio chunking / transcription module.

All tests mock ffmpeg subprocess and the Groq API client so no real processes
or network calls are made.
"""
import os
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch, call
from io import BytesIO


# Ensure env vars are set before importing app modules
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite:///:memory:")

from agents.transcription import (
    _ffmpeg_available,
    _split_audio_with_ffmpeg,
    _transcribe_in_chunks,
    _validate_audio_file,
    transcribe_audio,
    MAX_GROQ_TRANSCRIPTION_BYTES,
)
from models.schemas import AgentState


# =============================================================================
# _validate_audio_file
# =============================================================================

def test_validate_audio_file_not_found():
    with pytest.raises(ValueError, match="Audio file not found"):
        _validate_audio_file("/nonexistent/path/audio.mp3")


def test_validate_audio_file_unsupported_format(tmp_path):
    fake = tmp_path / "recording.txt"
    fake.write_bytes(b"data")
    with pytest.raises(ValueError, match="Unsupported file format"):
        _validate_audio_file(str(fake))


def test_validate_audio_file_empty(tmp_path):
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="Audio file is empty"):
        _validate_audio_file(str(empty))


def test_validate_audio_file_valid(tmp_path):
    audio = tmp_path / "meeting.mp3"
    audio.write_bytes(b"fake-audio-data")
    result = _validate_audio_file(str(audio))
    assert result == audio


def test_validate_audio_file_large_file_allowed(tmp_path):
    """Files > groq_transcription_max_bytes should NOT be rejected by validation
    anymore — the chunking layer handles them."""
    audio = tmp_path / "big.wav"
    audio.write_bytes(b"x")  # real small file, but we patch st_size

    original_stat = Path.stat

    def patched_stat(self, *args, **kwargs):
        result = original_stat(self, *args, **kwargs)
        # Only fake the size; preserve st_mode so is_file() still works
        import stat as stat_mod
        result = type(result)  # Can't set attrs on os.stat_result
        # Use os.stat_result via mock that delegates mode to real result
        real = original_stat(audio)
        mock_stat = MagicMock()
        mock_stat.st_size = MAX_GROQ_TRANSCRIPTION_BYTES + 1
        mock_stat.st_mode = real.st_mode
        return mock_stat

    with patch.object(Path, "stat", patched_stat):
        result = _validate_audio_file(str(audio))
        assert result.suffix == ".wav"


# =============================================================================
# _ffmpeg_available
# =============================================================================

def test_ffmpeg_available_when_present():
    with patch("agents.transcription.shutil.which", return_value="/usr/bin/ffmpeg"):
        assert _ffmpeg_available() is True


def test_ffmpeg_not_available():
    with patch("agents.transcription.shutil.which", return_value=None):
        assert _ffmpeg_available() is False


# =============================================================================
# _split_audio_with_ffmpeg
# =============================================================================

def test_split_audio_with_ffmpeg_success(tmp_path):
    """ffmpeg returns 0 and chunk files exist → returns sorted list of paths."""
    audio_path = tmp_path / "recording.mp3"
    audio_path.write_bytes(b"fake-mp3-data")

    # Create fake chunk files that ffmpeg would produce
    chunk_dir = str(tmp_path / "chunks")
    os.makedirs(chunk_dir)
    (Path(chunk_dir) / "chunk_000.mp3").write_bytes(b"chunk0")
    (Path(chunk_dir) / "chunk_001.mp3").write_bytes(b"chunk1")
    (Path(chunk_dir) / "chunk_002.mp3").write_bytes(b"chunk2")

    mock_result = MagicMock()
    mock_result.returncode = 0

    with patch("agents.transcription.subprocess.run", return_value=mock_result):
        chunks = _split_audio_with_ffmpeg(audio_path, chunk_dir)

    assert len(chunks) == 3
    assert all(c.suffix == ".mp3" for c in chunks)
    assert chunks == sorted(chunks)


def test_split_audio_with_ffmpeg_failure(tmp_path):
    """Non-zero exit code from ffmpeg → RuntimeError."""
    audio_path = tmp_path / "recording.mp3"
    audio_path.write_bytes(b"fake-mp3-data")

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stderr = "Error: Invalid data"

    with patch("agents.transcription.subprocess.run", return_value=mock_result):
        with pytest.raises(RuntimeError, match="ffmpeg failed to split audio"):
            _split_audio_with_ffmpeg(audio_path, str(tmp_path / "chunks"))


def test_split_audio_no_chunks_produced(tmp_path):
    """ffmpeg succeeds but produces no output files → RuntimeError."""
    audio_path = tmp_path / "recording.wav"
    audio_path.write_bytes(b"data")

    mock_result = MagicMock()
    mock_result.returncode = 0

    chunk_dir = str(tmp_path / "empty_chunks")
    os.makedirs(chunk_dir)

    with patch("agents.transcription.subprocess.run", return_value=mock_result):
        with pytest.raises(RuntimeError, match="produced no output chunks"):
            _split_audio_with_ffmpeg(audio_path, chunk_dir)


# =============================================================================
# _transcribe_in_chunks
# =============================================================================

def test_transcribe_in_chunks_ffmpeg_not_installed(tmp_path):
    """When ffmpeg is missing, raise ValueError with install instructions."""
    audio_path = tmp_path / "big.mp3"
    audio_path.write_bytes(b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1))

    with patch("agents.transcription._ffmpeg_available", return_value=False):
        with pytest.raises(ValueError, match="Install ffmpeg"):
            _transcribe_in_chunks(MagicMock(), audio_path)


def test_transcribe_in_chunks_merges_transcripts(tmp_path):
    """Two chunks each return text → merged with a space."""
    audio_path = tmp_path / "long.mp3"
    audio_path.write_bytes(b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1))

    chunk1 = tmp_path / "chunk_000.mp3"
    chunk2 = tmp_path / "chunk_001.mp3"
    chunk1.write_bytes(b"chunk1-audio")
    chunk2.write_bytes(b"chunk2-audio")

    with (
        patch("agents.transcription._ffmpeg_available", return_value=True),
        patch("agents.transcription._split_audio_with_ffmpeg", return_value=[chunk1, chunk2]),
        patch(
            "agents.transcription._call_whisper_api",
            side_effect=lambda _client, path: "Hello world" if path == chunk1 else "Goodbye world",
        ),
    ):
        result, _ = _transcribe_in_chunks(MagicMock(), audio_path)

    assert result == "Hello world Goodbye world"


def test_transcribe_in_chunks_skips_empty_chunks(tmp_path):
    """Empty chunk transcripts are skipped; non-empty ones still merged."""
    audio_path = tmp_path / "long.mp3"
    audio_path.write_bytes(b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1))

    chunk1 = tmp_path / "chunk_000.mp3"
    chunk2 = tmp_path / "chunk_001.mp3"
    chunk1.write_bytes(b"audio1")
    chunk2.write_bytes(b"audio2")

    with (
        patch("agents.transcription._ffmpeg_available", return_value=True),
        patch("agents.transcription._split_audio_with_ffmpeg", return_value=[chunk1, chunk2]),
        patch(
            "agents.transcription._call_whisper_api",
            side_effect=lambda _client, path: "Real transcript" if path == chunk1 else "",
        ),
    ):
        result, _ = _transcribe_in_chunks(MagicMock(), audio_path)

    assert result == "Real transcript"


def test_transcribe_in_chunks_all_empty_raises(tmp_path):
    """If all chunks are empty, RuntimeError is raised."""
    audio_path = tmp_path / "silent.mp3"
    audio_path.write_bytes(b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1))

    chunk1 = tmp_path / "chunk_000.mp3"
    chunk1.write_bytes(b"audio")

    with (
        patch("agents.transcription._ffmpeg_available", return_value=True),
        patch("agents.transcription._split_audio_with_ffmpeg", return_value=[chunk1]),
        patch("agents.transcription._call_whisper_api", return_value="   "),
    ):
        with pytest.raises(RuntimeError, match="no output"):
            _transcribe_in_chunks(MagicMock(), audio_path)


# =============================================================================
# transcribe_audio (LangGraph node)
# =============================================================================

def test_transcribe_audio_missing_path():
    state = AgentState(audio_file_path=None, audio_filename="test.mp3")
    result = transcribe_audio(state)
    assert any("missing" in e for e in result["errors"])


def test_transcribe_audio_no_api_key(tmp_path):
    audio = tmp_path / "meeting.mp3"
    audio.write_bytes(b"data")
    state = AgentState(audio_file_path=str(audio), audio_filename="meeting.mp3")

    with patch("agents.transcription.settings") as mock_settings:
        mock_settings.groq_api_key = ""
        mock_settings.max_upload_size_bytes = 1024 * 1024 * 1024
        mock_settings.groq_transcription_max_bytes = 25 * 1024 * 1024
        result = transcribe_audio(state)

    assert any("GROQ_API_KEY" in e for e in result["errors"])


def test_transcribe_audio_small_file_direct_path(tmp_path):
    """Files under Groq limit go through the direct (non-chunked) path."""
    audio = tmp_path / "short.mp3"
    audio.write_bytes(b"small-audio-data")
    state = AgentState(audio_file_path=str(audio), audio_filename="short.mp3")

    with (
        patch("agents.transcription._call_whisper_api", return_value="Stand-up done."),
        patch("agents.transcription.Groq"),
    ):
        result = transcribe_audio(state)

    assert result["transcript"] == "Stand-up done."
    assert "transcribe_audio" in result["completed_nodes"]


def test_transcribe_audio_large_file_uses_chunking(tmp_path):
    """Files over Groq limit automatically use chunked transcription."""
    audio = tmp_path / "big_meeting.mp3"
    # Write content larger than the Groq limit so the real stat().st_size triggers
    big_content = b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1)
    audio.write_bytes(big_content)

    state = AgentState(audio_file_path=str(audio), audio_filename="big_meeting.mp3")

    with (
        patch("agents.transcription._transcribe_in_chunks", return_value=("Full meeting transcript", [])) as mock_chunk,
        patch("agents.transcription.Groq"),
    ):
        result = transcribe_audio(state)

    mock_chunk.assert_called_once()
    assert result["transcript"] == "Full meeting transcript"
    assert "transcribe_audio" in result["completed_nodes"]


def test_transcribe_audio_chunking_ffmpeg_missing(tmp_path):
    """When ffmpeg is absent and file is large, node returns a clear error."""
    audio = tmp_path / "big.mp3"
    big_content = b"x" * (MAX_GROQ_TRANSCRIPTION_BYTES + 1)
    audio.write_bytes(big_content)

    state = AgentState(audio_file_path=str(audio), audio_filename="big.mp3")

    with (
        patch("agents.transcription._transcribe_in_chunks",
              side_effect=ValueError("Install ffmpeg to enable automatic chunked transcription")),
        patch("agents.transcription.Groq"),
    ):
        result = transcribe_audio(state)

    # ValueError from _transcribe_in_chunks is caught as 'Audio validation failed: ...'
    assert result["errors"]
    combined = " ".join(result["errors"])
    assert "Install ffmpeg" in combined or "validation failed" in combined


# =============================================================================
# Word-Level Whisper Timestamps & Speaker Attribution
# =============================================================================

def test_assign_speakers_to_words():
    from agents.transcription import assign_speakers_to_words

    words = [
        {"word": "Hello", "start": 0.1, "end": 0.4},
        {"word": "everyone", "start": 0.5, "end": 0.9},
        {"word": "Updates", "start": 2.1, "end": 2.6},
    ]
    speaker_segments = [
        {"speaker": "Alice", "start": 0.0, "end": 1.5},
        {"speaker": "Bob", "start": 2.0, "end": 3.0},
    ]

    assigned = assign_speakers_to_words(words, speaker_segments)
    assert len(assigned) == 3
    assert assigned[0]["speaker"] == "Alice"
    assert assigned[1]["speaker"] == "Alice"
    assert assigned[2]["speaker"] == "Bob"


def test_transcribe_audio_provides_word_level_timestamps(tmp_path):
    from agents.transcription import VerboseTranscriptionResult

    audio = tmp_path / "meeting.mp3"
    audio.write_bytes(b"small-audio-data")
    state = AgentState(audio_file_path=str(audio), audio_filename="meeting.mp3")

    mock_segments = [
        {"text": "Hello world.", "start": 0.0, "end": 1.2},
    ]
    mock_words = [
        {"word": "Hello", "start": 0.0, "end": 0.5},
        {"word": "world.", "start": 0.6, "end": 1.2},
    ]
    verbose_result = VerboseTranscriptionResult(mock_segments, mock_words)

    mock_diarization = [
        {"speaker": "SPEAKER_00", "start": 0.0, "end": 1.5},
    ]

    with (
        patch("agents.transcription._try_diarize", return_value=mock_diarization),
        patch("agents.transcription._call_whisper_verbose", return_value=verbose_result),
        patch("agents.transcription.Groq"),
    ):
        result = transcribe_audio(state)

    assert result["transcript"] == "Hello world."
    assert "transcript_words" in result
    assert len(result["transcript_words"]) == 2
    assert result["transcript_words"][0]["word"] == "Hello"
    assert result["transcript_words"][0]["speaker"] == "SPEAKER_00"
    assert result["transcript_words"][0]["start"] == 0.0
    assert result["transcript_words"][0]["end"] == 0.5
    assert result["transcript_words"][1]["word"] == "world."
    assert result["transcript_words"][1]["speaker"] == "SPEAKER_00"


def test_transcribe_audio_chunk_empty_input():
    from agents.transcription import transcribe_audio_chunk

    assert transcribe_audio_chunk(b"") == ""
    assert transcribe_audio_chunk(b"too-short") == ""


def test_transcribe_audio_chunk_success():
    from agents.transcription import transcribe_audio_chunk

    mock_client = MagicMock()
    mock_client.audio.transcriptions.create.return_value = "Good morning everyone"

    with patch("agents.transcription.Groq", return_value=mock_client):
        result = transcribe_audio_chunk(
            audio_bytes=b"0" * 500,
            filename="chunk.webm",
            prompt="Standup update",
        )

    assert result == "Good morning everyone"
    assert mock_client.audio.transcriptions.create.called
    kwargs = mock_client.audio.transcriptions.create.call_args[1]
    assert kwargs["language"] == "en"
    assert kwargs["prompt"] == "Standup update"


def test_transcribe_audio_chunk_handles_exception_gracefully():
    from agents.transcription import transcribe_audio_chunk

    mock_client = MagicMock()
    mock_client.audio.transcriptions.create.side_effect = RuntimeError("Whisper timeout")

    with patch("agents.transcription.Groq", return_value=mock_client):
        result = transcribe_audio_chunk(
            audio_bytes=b"0" * 500,
            filename="chunk.webm",
        )

    assert result == ""


# =============================================================================
# Task 1: Extract speech MP3 first, -c:a copy chunking, skip completed chunks
# =============================================================================

def test_extract_speech_mp3_success_and_command_flags(tmp_path):
    """_extract_speech_mp3 runs ffmpeg -vn -ac 1 -ar 16000 -c:a libmp3lame -b:a 32k."""
    from agents.transcription import _extract_speech_mp3

    video = tmp_path / "meeting.mp4"
    video.write_bytes(b"fake-video-bytes" * 100)
    out_dir = str(tmp_path / "speech_out")
    os.makedirs(out_dir)

    captured_cmds = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        (Path(out_dir) / "speech.mp3").write_bytes(b"compact-mp3")
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        return res

    with patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription.subprocess.run", side_effect=fake_run):
        working, ok, elapsed = _extract_speech_mp3(video, out_dir)

    assert ok is True
    assert working == Path(out_dir) / "speech.mp3"
    assert elapsed >= 0.0
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert "-vn" in cmd
    assert "-ac" in cmd and cmd[cmd.index("-ac") + 1] == "1"
    assert "-ar" in cmd and cmd[cmd.index("-ar") + 1] == "16000"
    assert "-c:a" in cmd and cmd[cmd.index("-c:a") + 1] == "libmp3lame"
    assert "-b:a" in cmd and cmd[cmd.index("-b:a") + 1] == "32k"


def test_extract_speech_mp3_falls_back_on_failure(tmp_path):
    """If ffmpeg fails, _extract_speech_mp3 returns the original input path and cleans up partial file."""
    from agents.transcription import _extract_speech_mp3

    video = tmp_path / "meeting.mp4"
    video.write_bytes(b"fake-video-bytes")
    out_dir = str(tmp_path / "speech_fail")
    os.makedirs(out_dir)

    def fake_run(cmd, **kwargs):
        (Path(out_dir) / "speech.mp3").write_bytes(b"")  # partial empty file
        res = MagicMock()
        res.returncode = 1
        res.stderr = "Conversion error"
        return res

    with patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription.subprocess.run", side_effect=fake_run):
        working, ok, _ = _extract_speech_mp3(video, out_dir)

    assert ok is False
    assert working == video
    assert not (Path(out_dir) / "speech.mp3").exists()


def test_split_audio_uses_copy_codec_for_speech_mp3(tmp_path):
    """Chunking an already-extracted speech.mp3 uses -c:a copy instead of re-encoding."""
    speech_mp3 = tmp_path / "speech.mp3"
    speech_mp3.write_bytes(b"mp3-data")
    chunk_dir = str(tmp_path / "chunks")
    os.makedirs(chunk_dir)
    (Path(chunk_dir) / "chunk_000.mp3").write_bytes(b"c0")

    captured_cmds = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        res = MagicMock()
        res.returncode = 0
        res.stderr = ""
        return res

    with patch("agents.transcription._get_audio_duration_seconds", return_value=0.0), \
         patch("agents.transcription._detect_silence_intervals", return_value=[]), \
         patch("agents.transcription.subprocess.run", side_effect=fake_run):
        chunks = _split_audio_with_ffmpeg(speech_mp3, chunk_dir, copy_codec=True)

    assert len(chunks) == 1
    segment_cmd = captured_cmds[0]
    assert "-c:a" in segment_cmd and segment_cmd[segment_cmd.index("-c:a") + 1] == "copy"
    assert "libmp3lame" not in segment_cmd


def test_transcribe_in_chunks_skips_already_completed_chunks(tmp_path):
    """Chunks present in completed_chunks are not re-sent to Whisper API."""
    audio_path = tmp_path / "speech.mp3"
    audio_path.write_bytes(b"x")

    c0 = tmp_path / "chunk_000.mp3"
    c1 = tmp_path / "chunk_001.mp3"
    c0.write_bytes(b"0")
    c1.write_bytes(b"1")

    mock_client = MagicMock()
    completed = {
        0: {"plain": ["Already transcribed chunk zero."], "timed": [], "words": []}
    }

    with patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription._split_audio_with_ffmpeg", return_value=[c0, c1]), \
         patch("agents.transcription._call_whisper_api", return_value="Newly transcribed chunk one.") as mock_api:
        plain, _ = _transcribe_in_chunks(
            mock_client,
            audio_path,
            want_timed=False,
            completed_chunks=completed,
        )

    assert mock_api.call_count == 1
    assert mock_api.call_args[0][1] == c1
    assert "Already transcribed chunk zero." in plain
    assert "Newly transcribed chunk one." in plain


def test_transcribe_audio_cleans_up_temp_speech_dir(tmp_path):
    """transcribe_audio uses extracted speech.mp3 and deletes temp dir afterwards."""
    video = tmp_path / "standup.mp4"
    video.write_bytes(b"video-data")
    created_dirs = []
    real_tempdir = __import__("tempfile").TemporaryDirectory

    class SpyTempDir(real_tempdir):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_dirs.append(self.name)

    def fake_extract(input_path, out_dir):
        sp = Path(out_dir) / "speech.mp3"
        sp.write_bytes(b"mp3-bytes")
        return sp, True, 0.05

    state = AgentState(audio_file_path=str(video), audio_filename="standup.mp4")

    with patch("agents.transcription.tempfile.TemporaryDirectory", SpyTempDir), \
         patch("agents.transcription._extract_speech_mp3", side_effect=fake_extract), \
         patch("agents.transcription._try_diarize", return_value=[]), \
         patch("agents.transcription._call_whisper_verbose", return_value=[{"text": "Hello team.", "start": 0.0, "end": 1.0}]):
        result = transcribe_audio(state)

    assert result["transcript"] == "Hello team."
    assert len(created_dirs) == 1
    assert not os.path.exists(created_dirs[0])


# =============================================================================
# Task 3: Reliable transcription (VerboseTranscriptionResult, 429 retry-after,
#         env concurrency, chunk checkpoint persistence)
# =============================================================================

def test_verbose_transcription_result_is_unwrapped_class():
    """VerboseTranscriptionResult must not have tenacity .retry attribute."""
    from agents.transcription import VerboseTranscriptionResult

    assert isinstance(VerboseTranscriptionResult, type)
    assert not hasattr(VerboseTranscriptionResult, "retry")
    res = VerboseTranscriptionResult([{"text": "hi", "start": 0.0, "end": 1.0}], [{"word": "hi", "start": 0.0, "end": 1.0}])
    assert len(res) == 1
    assert res.words == [{"word": "hi", "start": 0.0, "end": 1.0}]


def test_rate_limit_429_respects_retry_after_and_max_attempts():
    """On 429 RateLimitError, _call_with_retry_after sleeps for Retry-After and stops at max_attempts."""
    import httpx
    from groq import RateLimitError
    from agents.transcription import _call_with_retry_after

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    resp = httpx.Response(429, headers={"retry-after": "3.5"}, request=req)
    err = RateLimitError("rate limited", response=resp, body=None)

    call_count = 0

    def flaky():
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise err
        return "ok"

    sleep_calls = []
    with patch("agents.transcription.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        out = _call_with_retry_after(flaky, max_attempts=4)

    assert out == "ok"
    assert call_count == 3
    assert sleep_calls == pytest.approx([3.5, 3.5], abs=0.05)

    # Exhausting max_attempts re-raises RateLimitError
    always_fail = MagicMock(side_effect=err)
    sleep_calls.clear()
    with patch("agents.transcription.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        with pytest.raises(RateLimitError):
            _call_with_retry_after(always_fail, max_attempts=2)
    assert always_fail.call_count == 2
    assert sleep_calls == pytest.approx([3.5], abs=0.05)


def test_transcription_concurrency_configurable_from_env(tmp_path, monkeypatch):
    """TRANSCRIPTION_CONCURRENCY env var sets ThreadPoolExecutor max_workers."""
    monkeypatch.setenv("TRANSCRIPTION_CONCURRENCY", "2")
    audio_path = tmp_path / "speech.mp3"
    audio_path.write_bytes(b"x")
    chunks = [tmp_path / f"chunk_{i:03d}.mp3" for i in range(4)]
    for c in chunks:
        c.write_bytes(b"c")

    captured_workers = []
    real_pool = __import__("concurrent.futures").futures.ThreadPoolExecutor

    class SpyPool(real_pool):
        def __init__(self, max_workers=None, *args, **kwargs):
            captured_workers.append(max_workers)
            super().__init__(max_workers=max_workers, *args, **kwargs)

    with patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription._split_audio_with_ffmpeg", return_value=chunks), \
         patch("agents.transcription._call_whisper_api", return_value="chunk text"), \
         patch("agents.transcription.concurrent.futures.ThreadPoolExecutor", SpyPool):
        _transcribe_in_chunks(MagicMock(), audio_path, want_timed=False)

    assert captured_workers == [2]


def test_transcribe_audio_resumes_from_checkpoint_chunk_transcripts(tmp_path):
    """A retried job with checkpoint_state['chunk_transcripts'] skips already-done chunks."""
    audio_path = tmp_path / "big_meeting.mp3"
    audio_path.write_bytes(b"audio-bytes")
    c0 = tmp_path / "chunk_000.mp3"
    c1 = tmp_path / "chunk_001.mp3"
    c0.write_bytes(b"0")
    c1.write_bytes(b"1")

    state = AgentState(
        audio_file_path=str(audio_path),
        audio_filename="big_meeting.mp3",
        checkpoint_state={
            "chunk_transcripts": {
                "0": {
                    "plain": ["Chunk zero already finished."],
                    "timed": [{"text": "Chunk zero already finished.", "start": 0.0, "end": 5.0}],
                    "words": [],
                }
            }
        },
    )

    with patch("agents.transcription._extract_speech_mp3", return_value=(audio_path, True, 0.1)), \
         patch("agents.transcription._try_diarize", return_value=[]), \
         patch("agents.transcription.MAX_GROQ_TRANSCRIPTION_BYTES", 1), \
         patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription._split_audio_with_ffmpeg", return_value=[c0, c1]), \
         patch("agents.transcription._call_whisper_verbose", return_value=[{"text": "Chunk one new.", "start": 0.0, "end": 4.0}]) as mock_verbose:
        result = transcribe_audio(state)

    assert mock_verbose.call_count == 1
    assert mock_verbose.call_args[0][1] == c1
    assert "Chunk zero already finished." in result["transcript"]
    assert "Chunk one new." in result["transcript"]


# =============================================================================
# Task 4: Configurable Whisper model via GROQ_WHISPER_MODEL
# =============================================================================

def test_whisper_model_configurable_from_env(tmp_path, monkeypatch):
    """GROQ_WHISPER_MODEL overrides the model passed to Groq audio transcriptions."""
    from agents.transcription import _call_whisper_api, _call_whisper_verbose, get_whisper_model

    audio = tmp_path / "sample.mp3"
    audio.write_bytes(b"mp3-bytes")

    monkeypatch.setenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
    assert get_whisper_model() == "whisper-large-v3-turbo"

    mock_client = MagicMock()
    mock_client.audio.transcriptions.create.return_value = "turbo text"
    out = _call_whisper_api(mock_client, audio)
    assert out == "turbo text"
    assert mock_client.audio.transcriptions.create.call_args.kwargs["model"] == "whisper-large-v3-turbo"

    mock_client.audio.transcriptions.create.reset_mock()
    mock_client.audio.transcriptions.create.return_value = {"segments": [{"text": "hello", "start": 0.0, "end": 1.0}], "words": []}
    _call_whisper_verbose(mock_client, audio)
    assert mock_client.audio.transcriptions.create.call_args.kwargs["model"] == "whisper-large-v3-turbo"


# =============================================================================
# Task 5: 5-min duration chunking (<24 MB), concurrency 3, RPM/ASPH limits,
#         timestamps & speaker label consistency
# =============================================================================

def test_transcribe_audio_chunks_by_5min_duration_even_under_24mb(tmp_path):
    """Files < 24 MB still chunk into 5-min (300s) segments if duration > 300s, keeping timestamps & speakers."""
    small_mp3 = tmp_path / "meeting_36m.mp3"
    small_mp3.write_bytes(b"small-8mb-placeholder")  # way under 24 MB

    c0 = tmp_path / "chunk_000.mp3"
    c1 = tmp_path / "chunk_001.mp3"
    c0.write_bytes(b"c0")
    c1.write_bytes(b"c1")

    state = AgentState(audio_file_path=str(small_mp3), audio_filename="meeting_36m.mp3")

    from agents.transcription import VerboseTranscriptionResult

    def fake_verbose(client, path):
        if path == c0:
            return VerboseTranscriptionResult(
                [{"text": "Hello from start.", "start": 1.0, "end": 4.0}],
                [{"word": "Hello", "start": 1.0, "end": 1.5}],
            )
        return VerboseTranscriptionResult(
            [{"text": "Wrap up at five minutes.", "start": 2.0, "end": 5.0}],
            [{"word": "Wrap", "start": 2.0, "end": 2.5}],
        )

    speaker_turns = [
        {"speaker": "SPEAKER_00", "start": 0.0, "end": 20.0},
        {"speaker": "SPEAKER_01", "start": 295.0, "end": 320.0},
    ]

    with patch("agents.transcription._extract_speech_mp3", return_value=(small_mp3, True, 0.2)), \
         patch("agents.transcription._get_audio_duration_seconds", return_value=500.0), \
         patch("agents.transcription._ffmpeg_available", return_value=True), \
         patch("agents.transcription._split_audio_with_ffmpeg", return_value=[c0, c1]), \
         patch("agents.transcription._try_diarize", return_value=speaker_turns), \
         patch("agents.transcription._call_whisper_verbose", side_effect=fake_verbose):
        res = transcribe_audio(state)

    assert "Hello from start." in res["transcript"]
    assert "Wrap up at five minutes." in res["transcript"]
    # Word in chunk 1 gets 300s offset and matches SPEAKER_01 at 302.0s
    words = res["transcript_words"]
    assert words[0]["speaker"] == "SPEAKER_00" and words[0]["start"] == 1.0
    assert words[1]["speaker"] == "SPEAKER_01" and words[1]["start"] == 302.0
    assert "SPEAKER_00: Hello from start." in res["diarized_transcript"]
    assert "SPEAKER_01: Wrap up at five minutes." in res["diarized_transcript"]


def test_whisper_rate_limiter_respects_rpm_and_413_asph_wait():
    """WhisperRateLimiter paces requests past RPM and _call_with_retry_after parses Groq 413 try-again duration."""
    import httpx
    from groq import APIError
    from agents.transcription import WhisperRateLimiter, _call_with_retry_after, _parse_wait_from_error_message

    assert _parse_wait_from_error_message("Please try again in 1m12.5s.") == pytest.approx(72.5)
    assert _parse_wait_from_error_message("Please try again in 3.25s.") == pytest.approx(3.25)

    limiter = WhisperRateLimiter(rpm=2, asph=1800, max_wait_seconds=10.0)
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        limiter._req_timestamps.clear()  # advance window so next loop acquires slot

    with patch("agents.transcription.time.sleep", side_effect=fake_sleep):
        limiter.acquire()
        limiter.acquire()
        limiter.acquire()  # 3rd call hits rpm=2 and waits

    assert len(sleeps) == 1
    assert sleeps[0] == 10.0

    # Test 413 rate_limit_exceeded with "try again in 1.5s" triggers retry
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/audio/transcriptions")
    resp = httpx.Response(413, request=req)
    err = APIError("Please try again in 1.5s (code rate_limit_exceeded)", request=req, body=None)
    err.status_code = 413

    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise err
        return "ok"

    retry_sleeps = []
    with patch("agents.transcription.time.sleep", side_effect=lambda s: retry_sleeps.append(s)):
        out = _call_with_retry_after(flaky, max_attempts=3)

    assert out == "ok"
    assert calls == 2
    assert retry_sleeps == pytest.approx([1.5], abs=0.05)






