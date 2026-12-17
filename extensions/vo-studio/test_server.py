import importlib.util
import threading
from pathlib import Path
from unittest.mock import patch
import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("axis_vo_studio", HERE / "server.py")
studio = importlib.util.module_from_spec(spec)
spec.loader.exec_module(studio)


class Whisper:
    """Stands in for the WhisperX process: writes an SRT into its output folder."""

    returncode = 0

    def __init__(self, args, **_):
        output = Path(args[args.index("--output_dir") + 1])
        assert Path(args[2]).name == "axis_whisperx.py"  # Never bare "-m whisperx": see axis_whisperx.py.
        audio = Path(args[3])
        (output / (audio.stem + ".srt")).write_text("captions", encoding="utf-8")

    def poll(self):
        return self.returncode


def files(tmp_path):
    source = tmp_path / "VO Test Zoë.wav"
    cleaned = tmp_path / "VO Test Zoë_AxisVO.wav"
    source.write_bytes(b"original")
    cleaned.write_bytes(b"cleaned")
    return source, cleaned


def test_transcript_is_kept_when_the_output_cannot_be_renamed(tmp_path):
    source, cleaned = files(tmp_path)
    job = studio.Job(source, "silence", 50, True)

    def cross_drive(*_):
        raise OSError("[WinError 17] The system cannot move the file to a different disk drive")

    with (
        patch.object(job, "clean", return_value={"outputPath": str(cleaned)}),
        patch.object(studio.subprocess, "Popen", Whisper),
        patch.object(studio.os, "replace", cross_drive),
    ):
        job.run()
    assert job.phase == "done", job.error
    srt = Path(job.result["transcript"]["srt"])
    assert srt.read_text(encoding="utf-8") == "captions"
    assert srt.parent == tmp_path
    assert source.read_bytes() == b"original"
    # The working folder next to the VO is removed afterwards.
    assert not list(tmp_path.glob(".axis-transcript-*"))
    assert not job.control.exists()


def test_cancel_while_whisperx_is_starting_stops_it(tmp_path):
    source, cleaned = files(tmp_path)
    job = studio.Job(source, "silence", 50, True)
    entering = threading.Event()
    allow = threading.Event()
    killed = []

    class SlowStart(Whisper):
        returncode = None

        def __init__(self, args, **kwargs):
            entering.set()
            assert allow.wait(2)
            super().__init__(args, **kwargs)

    def kill(process):
        killed.append(process)
        if isinstance(process, SlowStart):
            process.returncode = 1

    job.process = Whisper.__new__(Whisper)  # The finished cleanup process.
    with (
        patch.object(job, "clean", return_value={"outputPath": str(cleaned)}),
        patch.object(studio.subprocess, "Popen", SlowStart),
        patch.object(studio, "kill", kill),
        patch.object(studio.time, "sleep", lambda _: None),
    ):
        worker = threading.Thread(target=job.run, daemon=True)
        worker.start()
        assert entering.wait(2)
        job.cancel()
        allow.set()
        worker.join(5)
    assert not worker.is_alive()
    assert job.phase == "cancelled"
    assert any(isinstance(process, SlowStart) for process in killed)


def test_server_module_loads_without_the_cleanup_engine():
    # The engine is imported on first use, so a missing package cannot stop the page opening.
    assert "axis_vo_cleanup" not in studio.__dict__
    assert isinstance(studio.engine, studio._Engine)


def test_second_server_cannot_take_the_port():
    first = studio.Server(("127.0.0.1", 0), studio.Handler)
    try:
        with pytest.raises(OSError):
            studio.Server(("127.0.0.1", first.server_address[1]), studio.Handler)
    finally:
        first.server_close()


def test_available_models_detects_local_cache_and_prefers_most_accurate(tmp_path):
    (tmp_path / "models--Systran--faster-whisper-large-v3").mkdir()
    (tmp_path / "models--Systran--faster-whisper-medium.en").mkdir()
    models, default = studio.available_models(tmp_path)
    by_id = {m["id"]: m for m in models}
    assert default == "large-v3"
    assert by_id["large-v3"]["installed"] is True
    assert by_id["medium.en"]["installed"] is True
    assert by_id["small.en"]["installed"] is False
    assert studio.checked_model("large-v3", tmp_path) == "large-v3"
    with pytest.raises(ValueError):
        studio.checked_model("../bad", tmp_path)


def test_transcribe_only_mode_skips_cleanup_and_uses_selected_model(tmp_path):
    source, _ = files(tmp_path)
    seen_args = []

    class CaptureWhisper(Whisper):
        def __init__(self, args, **kwargs):
            seen_args.append(list(args))
            super().__init__(args, **kwargs)

    job = studio.Job(source, "transcribe", 50, True, model="large-v3")
    with (
        patch.object(job, "clean", side_effect=AssertionError("cleanup should not run")),
        patch.object(studio.subprocess, "Popen", CaptureWhisper),
    ):
        job.run()
    assert job.phase == "done", job.error
    assert seen_args[0][seen_args[0].index("--model") + 1] == "large-v3"
    assert Path(job.result["transcript"]["srt"]).name == "VO Test Zoë_transcript.srt"
    assert job.result["transcribedPath"] == str(source)


def test_transcript_target_picks_requested_cleanup_version(tmp_path):
    source = tmp_path / "voice.wav"
    silence = tmp_path / "voice_SilenceRemoved.wav"
    breaths = tmp_path / "voice_NoBreaths.wav"
    final = tmp_path / "voice_SilenceBreathsSilence.wav"
    for p in (source, silence, breaths, final):
        p.write_bytes(b"audio")

    for target, expected in (("silence", silence), ("breaths", breaths), ("original", source), ("final", final)):
        job = studio.Job(source, "sandwich", 50, True, model="large-v3", transcript_target=target)
        fake_clean = {"outputPath": str(final), "silencePath": str(silence), "breathsPath": str(breaths)}
        with (
            patch.object(job, "clean", return_value=fake_clean),
            patch.object(studio.subprocess, "Popen", Whisper),
        ):
            job.run()
        assert job.phase == "done", job.error
        assert job.result["transcribedPath"] == str(expected)
        assert Path(job.result["transcript"]["srt"]).name == expected.stem + "_transcript.srt"
