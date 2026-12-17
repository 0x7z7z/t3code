"""Run the WhisperX command line with GPU auto-selection and fixes for newer torch versions.

Use it exactly like `python -m whisperx`: `python axis_whisperx.py <audio> --output_dir ...`.
Pass `--device auto` to automatically use an NVIDIA CUDA GPU (`float16`) when available,
with automatic fallback to CPU (`int8`, batch size 8) if no CUDA GPU is present or if CUDA
fails at runtime (for example, out of VRAM while another GPU app is running).

Why it exists: WhisperX loads pyannote.audio for voice detection, and pyannote 3.x was
written for older torch. Two newer changes break it, and other software on an editor's PC
can upgrade torch at any time:
- torchaudio 2.9 removed `AudioMetaData` and `info`. pyannote uses `AudioMetaData` as a type
  hint, so `import pyannote.audio` fails before anything runs.
- torch 2.6 made `torch.load` refuse checkpoints that contain arbitrary Python objects. The
  pyannote voice-detection model is such a checkpoint, so loading it fails.
Both fixes apply only inside this process and only when the old behaviour is missing.
"""
import gc
import glob
import os
import runpy
import site
import sys
from dataclasses import dataclass

# torch.load before 2.6: the models WhisperX downloads are the same ones it always used.
os.environ.setdefault("TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD", "1")


def _register_cuda_dlls():
    """Make pip-installed NVIDIA cuDNN/cuBLAS/torch DLLs discoverable on Windows."""
    if os.name != "nt":
        return
    roots = []
    try:
        roots.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        user_site = site.getusersitepackages()
        if user_site:
            roots.append(user_site)
    except Exception:
        pass
    candidates = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        candidates.extend(glob.glob(os.path.join(root, "nvidia", "*", "bin")))
        torch_lib = os.path.join(root, "torch", "lib")
        if os.path.isdir(torch_lib):
            candidates.append(torch_lib)
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    existing = {os.path.normcase(p) for p in path_entries if p}
    added = []
    for directory in candidates:
        if not os.path.isdir(directory):
            continue
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(directory)
            except OSError:
                pass
        key = os.path.normcase(directory)
        if key not in existing:
            existing.add(key)
            added.append(directory)
    if added:
        os.environ["PATH"] = os.pathsep.join(added + path_entries)


_register_cuda_dlls()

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


def _probe_cuda():
    """Return (compute_type, batch_size) if CUDA is usable for WhisperX, else None."""
    try:
        import torch
        import ctranslate2
        if not torch.cuda.is_available() or ctranslate2.get_cuda_device_count() < 1:
            return None
        supported = ctranslate2.get_supported_compute_types("cuda")
        compute_type = next((c for c in ("float16", "int8_float16", "float32") if c in supported), None)
        if not compute_type:
            return None
        try:
            vram_gib = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
        except Exception:
            vram_gib = 8.0
        batch_size = 24 if vram_gib >= 10 else (16 if vram_gib >= 6 else 8)
        return compute_type, batch_size
    except Exception:
        return None


def _has_flag(args, flag):
    return any(arg == flag or arg.startswith(flag + "=") for arg in args)


def _replace_flag(args, flag, value):
    out = []
    skip = False
    replaced = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == flag:
            out.extend([flag, value])
            skip = True
            replaced = True
        elif arg.startswith(flag + "="):
            out.append(f"{flag}={value}")
            replaced = True
        else:
            out.append(arg)
    if not replaced:
        out.extend([flag, value])
    return out


def _is_auto_device(args):
    for idx, arg in enumerate(args):
        if arg == "--device=auto":
            return True
        if arg == "--device" and idx + 1 < len(args) and args[idx + 1] == "auto":
            return True
    return False


def _resolve_device_args(args, cuda_probe=_probe_cuda):
    """Expand `--device auto` into concrete CUDA or CPU args.

    Returns (resolved_args, fallback_cpu_args). `fallback_cpu_args` is populated only when
    `--device auto` selected CUDA, so runtime CUDA failures can retry cleanly on CPU.
    """
    if not _is_auto_device(args):
        return list(args), None
    cpu_args = _replace_flag(args, "--device", "cpu")
    if not _has_flag(args, "--compute_type"):
        cpu_args = _replace_flag(cpu_args, "--compute_type", "int8")
    if not _has_flag(args, "--batch_size"):
        cpu_args = _replace_flag(cpu_args, "--batch_size", "8")
    cuda = cuda_probe()
    if not cuda:
        return cpu_args, None
    compute_type, batch_size = cuda
    cuda_args = _replace_flag(args, "--device", "cuda")
    if not _has_flag(args, "--compute_type"):
        cuda_args = _replace_flag(cuda_args, "--compute_type", compute_type)
    if not _has_flag(args, "--batch_size"):
        cuda_args = _replace_flag(cuda_args, "--batch_size", str(batch_size))
    return cuda_args, cpu_args


def _clear_cuda():
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    gc.collect()


def _run_whisperx(args):
    sys.argv = ["whisperx", *args]
    runpy.run_module("whisperx", run_name="__main__", alter_sys=True)


def main():
    _patch_torchaudio()
    resolved, fallback_cpu = _resolve_device_args(sys.argv[1:])
    try:
        _run_whisperx(resolved)
    except KeyboardInterrupt:
        raise
    except SystemExit as exit_exc:
        if fallback_cpu is None or exit_exc.code in (None, 0):
            raise
        print(f"CUDA WhisperX exited ({exit_exc.code}); falling back to CPU.", file=sys.stderr, flush=True)
        _clear_cuda()
        _run_whisperx(fallback_cpu)
    except Exception as error:
        if fallback_cpu is None:
            raise
        print(f"CUDA WhisperX failed ({error}); falling back to CPU.", file=sys.stderr, flush=True)
        _clear_cuda()
        _run_whisperx(fallback_cpu)


if __name__ == "__main__":
    main()
