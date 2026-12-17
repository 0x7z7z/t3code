"""Run the WhisperX command line with fixes for newer torch versions.

Use it exactly like `python -m whisperx`: `python axis_whisperx.py <audio> --output_dir ...`.

Why it exists: WhisperX loads pyannote.audio for voice detection, and pyannote 3.x was
written for older torch. Two newer changes break it, and other software on an editor's PC
can upgrade torch at any time:
- torchaudio 2.9 removed `AudioMetaData` and `info`. pyannote uses `AudioMetaData` as a type
  hint, so `import pyannote.audio` fails before anything runs.
- torch 2.6 made `torch.load` refuse checkpoints that contain arbitrary Python objects. The
  pyannote voice-detection model is such a checkpoint, so loading it fails.
Both fixes apply only inside this process and only when the old behaviour is missing.
"""
import os
import runpy
import sys
from dataclasses import dataclass

# torch.load before 2.6: the models WhisperX downloads are the same ones it always used.
os.environ.setdefault("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD", "1")

import torchaudio  # noqa: E402


def _patch_torchaudio():
    if not hasattr(torchaudio, "AudioMetaData"):
        @dataclass
        class AudioMetaData:
            sample_rate: int
            num_frames: int
            num_channels: int
            bits_per_sample: int = 0
            encoding: str = ""

        torchaudio.AudioMetaData = AudioMetaData
    if not hasattr(torchaudio, "info"):
        def info(path, *_args, **_kwargs):
            import soundfile
            details = soundfile.info(str(path))
            return torchaudio.AudioMetaData(details.samplerate, details.frames, details.channels)

        torchaudio.info = info
    if not hasattr(torchaudio, "list_audio_backends"):
        torchaudio.list_audio_backends = lambda: ["soundfile"]


def main():
    _patch_torchaudio()
    sys.argv[0] = "whisperx"
    runpy.run_module("whisperx", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
