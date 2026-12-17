import importlib.util
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

WRAPPER = Path(__file__).resolve().parent / "axis_whisperx.py"


def _load_wrapper():
    spec = importlib.util.spec_from_file_location("axis_whisperx_test", WRAPPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_device_auto_resolves_cuda_with_cpu_fallback_and_respects_explicit_device():
    mod = _load_wrapper()
    base = ["clip.wav", "--output_dir", "out", "--model", "medium.en", "--device", "auto"]
    cuda_args, fallback = mod._resolve_device_args(base, cuda_probe=lambda: ("float16", 24))
    assert cuda_args == [
        "clip.wav", "--output_dir", "out", "--model", "medium.en",
        "--device", "cuda", "--compute_type", "float16", "--batch_size", "24",
    ]
    assert fallback == [
        "clip.wav", "--output_dir", "out", "--model", "medium.en",
        "--device", "cpu", "--compute_type", "int8", "--batch_size", "8",
    ]

    cpu_only, no_fallback = mod._resolve_device_args(base, cuda_probe=lambda: None)
    assert cpu_only == fallback
    assert no_fallback is None

    explicit = ["clip.wav", "--device", "cpu", "--compute_type", "int8", "--batch_size", "4"]
    resolved, fb = mod._resolve_device_args(explicit, cuda_probe=lambda: ("float16", 24))
    assert resolved == explicit
    assert fb is None


def test_main_falls_back_to_cpu_when_auto_cuda_fails():
    mod = _load_wrapper()
    calls = []

    def fake_run(args):
        calls.append(list(args))
        if "--device" in args and args[args.index("--device") + 1] == "cuda":
            raise RuntimeError("CUDA out of memory")

    with (
        patch.object(mod, "_patch_torchaudio"),
        patch.object(mod, "_probe_cuda", return_value=("float16", 24)),
        patch.object(mod, "_run_whisperx", side_effect=fake_run),
        patch.object(mod, "_clear_cuda"),
        patch.object(sys, "argv", ["axis_whisperx.py", "clip.wav", "--device", "auto"]),
    ):
        mod.main()
    assert len(calls) == 2
    assert calls[0][calls[0].index("--device") + 1] == "cuda"
    assert calls[1][calls[1].index("--device") + 1] == "cpu"
    assert calls[1][calls[1].index("--compute_type") + 1] == "int8"


def test_wrapper_imports_pyannote_and_runs_the_whisperx_cli():
    """torchaudio >= 2.9 broke `import pyannote.audio`; the wrapper must fix it in-process."""
    code = ("import runpy; ns = runpy.run_path(%r, run_name='not_main'); ns['_patch_torchaudio']();"
            "import pyannote.audio.core.io; print('imported')") % str(WRAPPER)
    try:
        import whisperx  # noqa: F401
    except ImportError:
        import pytest
        pytest.skip("WhisperX is not installed")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert "imported" in result.stdout, result.stderr[-2000:]
    help_run = subprocess.run([sys.executable, str(WRAPPER), "--help"], capture_output=True, text=True, timeout=120)
    assert help_run.returncode == 0, help_run.stderr[-2000:]
    assert "--vad_method" in help_run.stdout
