import subprocess
import sys
from pathlib import Path

WRAPPER = Path(__file__).resolve().parent / "axis_whisperx.py"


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
