#!/usr/bin/env python3
"""Clean a VO into new lossless WAV files. Never edits a source or a timeline.

Silence settings match Remove Silence From Audio. Breath selection and rendering
match project 49's detect.py, pick_breaths.py and render.py, with bounded memory.
"""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import numpy as np
import soundfile as sf

from axis_transcript import timed_words

TRANSCRIBE_TIMEOUT_SECONDS = 18000
JOB_TIMEOUT_SECONDS = 21540  # Leave a minute for cleanup before CEP's six-hour hard stop.
MODES = ("silence", "breaths", "both", "sandwich")
FRICATIVE_STARTS = ("s", "z", "f", "v", "h", "j", "ch", "ph", "th", "x")
FRICATIVE_ENDS = FRICATIVE_STARTS + ("sh", "ce", "dge")
# Share of a run's time per step, measured on a 21-minute VO on CPU.
STEP_WEIGHTS = {"silence": 6, "transcribe": 88, "breaths": 3, "final-silence": 3}
STEP_LABELS = {"silence": "Removing silence", "transcribe": "Reading the words",
               "breaths": "Lowering breaths", "final-silence": "Removing silence again"}
# WhisperX reports transcription 0-100, then alignment 0-100. Alignment's own
# number reaches 100 at once with the slow part still to come, so it is not shown.
TRANSCRIBE_SHARE = 80


def fricative_word(word, edge):
    spelling = re.sub("[^a-z]", "", word.lower())
    return spelling.startswith(FRICATIVE_STARTS) if edge == "start" else spelling.endswith(FRICATIVE_ENDS)


def frame_at(rms, hf, sr, seconds):
    # Features describe 20 ms windows centred 10 ms after each hop.
    index = int(round((seconds * sr - int(sr * .01)) / int(sr * .01)))
    if not 0 <= index < len(rms):
        return -math.inf, 0
    return rms[index], hf[index]


def kill_tree(process):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        finally:
            if process.poll() is None:
                process.kill()
    else:
        try:
            # Let a worker unwind its WhisperX finally block before forcing its group closed.
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.communicate(timeout=15)


def managed_process(command, log=None):
    return subprocess.Popen(command, stdout=log or subprocess.PIPE,
                            stderr=subprocess.STDOUT if log else subprocess.PIPE,
                            encoding="utf-8", errors="replace",
                            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                               else {"start_new_session": True}))


class Progress:
    """Publish the running step for the panel. A failed write never affects the job."""

    def __init__(self, filename, steps):
        self.filename, self.steps = filename, steps
        self.audio_seconds, self.index, self.step_percent = None, 0, None

    def start(self, step):
        self.index, self.step_percent = self.steps.index(step), None
        self.write()

    def update(self, step_percent):
        self.step_percent = step_percent
        self.write()

    def overall(self):
        total = sum(STEP_WEIGHTS[step] for step in self.steps)
        done = sum(STEP_WEIGHTS[step] for step in self.steps[:self.index])
        if self.step_percent is not None:
            done += STEP_WEIGHTS[self.steps[self.index]] * self.step_percent / 100
        return 100 * done / total

    def write(self):
        if not self.filename:
            return
        data = {"steps": [STEP_LABELS[step] for step in self.steps], "index": self.index,
                "stepPercent": self.step_percent, "percent": self.overall(),
                "audioSeconds": self.audio_seconds}
        pending = Path(str(self.filename) + ".tmp")
        try:
            pending.write_text(json.dumps(data), encoding="utf-8")
            os.replace(pending, self.filename)
        except OSError:
            pass


def whisperx_percent(text, raw, aligning):
    """Scale transcription to TRANSCRIBE_SHARE, then hold there through alignment."""
    for value in re.findall(r"Progress: (\d+(?:\.\d+)?)%", text):
        value = float(value)
        aligning = aligning or (raw is not None and (raw >= 100 or value < raw - 1))
        raw = value
    if raw is None:
        return None, None, aligning
    return TRANSCRIBE_SHARE if aligning else raw * TRANSCRIBE_SHARE / 100, raw, aligning


def measure_frames(source):
    with sf.SoundFile(source) as audio:
        sr = audio.samplerate
        hop, win = int(sr * .01), int(sr * .02)
        if hop < 1 or win < 2:
            raise ValueError("Unsupported sample rate")
        # The reference excludes the final partial/terminal window.
        count = max(0, (len(audio) - win) // hop)
        rms, hf = np.empty(count), np.empty(count)
        window = np.hanning(win)
        high = np.fft.rfftfreq(win, 1 / sr) > 2000
        for offset in range(0, count, 2048):
            size = min(2048, count - offset)
            audio.seek(offset * hop)
            mono = audio.read((size - 1) * hop + win, always_2d=True).mean(1)
            frames = np.lib.stride_tricks.sliding_window_view(mono, win)[::hop][:size] * window
            rms[offset:offset + size] = 20 * np.log10(np.sqrt((frames ** 2).mean(1)) + 1e-9)
            spectrum = np.abs(np.fft.rfft(frames, axis=1))
            hf[offset:offset + size] = spectrum[:, high].sum(1) / (spectrum.sum(1) + 1e-9)
    return rms, hf, sr


def select_breaths(rms, hf, sr, words):
    hop = int(sr * .01)
    counted = (rms > -50) & (rms < -34) & (hf > .6)
    closed = counted.copy()
    for k in (1, 2):
        closed[k:-k] |= counted[:-2 * k] & counted[2 * k:]
    changes = np.diff(np.r_[False, closed, False].astype(np.int8))
    selected = []
    for i, j in zip(np.where(changes == 1)[0], np.where(changes == -1)[0]):
        a, b = i * hop / sr + .01, (j - 1) * hop / sr + .01 + .01
        if not .09 <= b - a <= .7:
            continue
        sl = slice(int(a * 100), int(b * 100))
        if not (rms[sl].mean() < -40.5 and .6 < hf[sl].mean() < .93):
            continue
        inside = [w for w in words if w["start"] < a < w["end"] - .01]
        if inside:
            word = inside[0]
            if (word["word"][-1] not in '.,?!;:"' or
                    (a - word["start"]) / (word["end"] - word["start"]) < .4):
                continue
        overlap = sum(max(0, min(b, w["end"]) - max(a, w["start"])) for w in words)
        # WhisperX edges have the same 40/60 ms tolerance as pick_breaths.py.
        if overlap > .06 and any(a < w["start"] < b - .04 for w in words):
            continue
        previous = [w for w in words if w["start"] < a - .01]
        if not previous or previous[-1]["word"][-1] not in '.,?!;:"':
            continue
        selected.append({"a": a, "b": b,
                         "prev": max((w["end"] for w in words if w["end"] <= a + .02), default=0),
                         "next": min((w["start"] for w in words if w["start"] > a + .02), default=math.inf)})
    return selected


def breath_regions(source, words):
    rms, hf, sr = measure_frames(source)
    selected = select_breaths(rms, hf, sr, words)
    regions = []
    with sf.SoundFile(source) as audio:
        def level(t):
            audio.seek(min(len(audio), max(0, int(t * sr))))
            mono = audio.read(max(1, int(.005 * sr)), always_2d=True).mean(1)
            return 20 * np.log10(np.sqrt((mono ** 2).mean()) + 1e-9) if len(mono) else -math.inf
        for candidate in selected:
            a = max(candidate["a"] - .02, candidate["prev"] + .005)
            next_word = next((w for w in words if abs(w["start"] - candidate["next"]) < .0001), None)
            margin = .08 if next_word and fricative_word(next_word["word"], "start") else .02
            b = min(candidate["b"] + .03, candidate["next"] - margin)
            # Never undo the word-boundary clamps to rescue a short candidate.
            if b - a < .07:
                continue
            while b - a > .06 and level(a) > -38:
                a += .005
            while b - a > .06 and level(b - .005) > -38:
                b -= .005
            # A sibilant can be quieter than the existing level clamp. Its very
            # high spectral share, or a louder voiced onset, distinguishes it
            # from the reference breath band (-50..-40 dB, .60..93 share).
            while b - a > .06:
                db, share = frame_at(rms, hf, sr, b - .005)
                if not (db > -60 and (share > .93 or (share > .6 and db > -40))):
                    break
                b -= .005
            if b - a < .07 or max(level(t) for t in np.arange(a, b - .005, .005)) > -30:
                continue
            regions.append((int(a * sr), int(b * sr)))
    return regions, sr


def render_breaths(source, destination, regions):
    """Only mutate region slices; retain sample format, channels and sample count."""
    with sf.SoundFile(source) as audio:
        subtype = audio.subtype
        formats = {"PCM_U8": ("int16", 256), "PCM_16": ("int16", 1),
                   "PCM_24": ("int32", 256), "PCM_32": ("int32", 1),
                   "FLOAT": ("float32", 1), "DOUBLE": ("float64", 1)}
        if subtype not in formats:
            raise ValueError("Breath rendering requires lossless PCM or float audio")
        dtype, quantum = formats[subtype]
        floor, fade = 10 ** (-40 / 20), max(1, int(.01 * audio.samplerate))
        with sf.SoundFile(destination, "w", samplerate=audio.samplerate, channels=audio.channels,
                          format="WAV", subtype=subtype) as output:
            offset = 0
            for block in audio.blocks(blocksize=65536, dtype=dtype, always_2d=True):
                gain = np.ones(len(block))
                for a, b in regions:
                    lo, hi = max(a, offset), min(b, offset + len(block))
                    if hi <= lo:
                        continue
                    pos = np.arange(lo, hi) - a
                    envelope = np.full(hi - lo, floor)
                    fd = min(fade, (b - a) // 2)
                    if fd > 1:
                        rise = .5 - .5 * np.cos(np.linspace(0, np.pi, fd))
                        head, tail = pos < fd, pos >= b - a - fd
                        envelope[head] = 1 - (1 - floor) * rise[pos[head]]
                        envelope[tail] = floor + (1 - floor) * rise[pos[tail] - (b - a - fd)]
                    gain[lo - offset:hi - offset] = np.minimum(gain[lo - offset:hi - offset], envelope)
                changed = gain != 1
                values = block[changed].astype(np.float64) * gain[changed, None]
                if dtype.startswith("int"):
                    values = np.round(values / quantum) * quantum
                block[changed] = values.astype(dtype)
                output.write(block)
                offset += len(block)


def _detect_silence_fast(sound, min_silence_len=100, silence_thresh=-45):
    """Exact numpy equivalent of pydub.silence.detect_silence(..., seek_step=1)."""
    from pydub.utils import db_to_float
    seg_len = len(sound)
    if seg_len < min_silence_len:
        return []
    thresh = db_to_float(silence_thresh) * sound.max_possible_amplitude
    sw, ch, fr = sound.sample_width, sound.channels, sound.frame_rate
    raw = sound._data
    dtype_map = {1: np.int8, 2: "<i2", 4: "<i4"}
    if sw not in dtype_map and sw != 3:
        from pydub.silence import detect_silence
        return detect_silence(sound, min_silence_len=min_silence_len, silence_thresh=silence_thresh)
    n_frames = len(raw) // (sw * ch)
    ms = np.arange(seg_len + 1, dtype=np.int64)
    pos = np.floor(ms * (fr / 1000.0)).astype(np.int64)
    bucket_sq = np.zeros(seg_len, dtype=np.float64)
    # Process in 50-second chunks so memory stays bounded on long VOs.
    chunk_ms = 50000
    for m0 in range(0, seg_len, chunk_ms):
        m1 = min(seg_len, m0 + chunk_ms)
        f0 = int(pos[m0])
        f1 = min(n_frames, int(pos[m1]))
        if f1 <= f0:
            continue
        sub = raw[f0 * sw * ch:f1 * sw * ch]
        if sw == 3:
            b = np.frombuffer(sub, dtype=np.uint8).reshape(-1, 3)
            v = (b[:, 0].astype(np.int32)
                 | (b[:, 1].astype(np.int32) << 8)
                 | (b[:, 2].astype(np.int32) << 16))
            v = np.where(v >= 0x800000, v - 0x1000000, v)
            frames = v.reshape(-1, ch)
        else:
            frames = np.frombuffer(sub, dtype=dtype_map[sw]).reshape(-1, ch)
        if sw <= 2:
            i64 = frames.astype(np.int64)
            fsq = (i64 * i64).sum(axis=1, dtype=np.int64).astype(np.float64)
        else:
            f64 = frames.astype(np.float64)
            fsq = (f64 * f64).sum(axis=1)
        cs_chunk = np.empty(len(fsq) + 1, dtype=np.float64)
        cs_chunk[0] = 0.0
        np.cumsum(fsq, out=cs_chunk[1:])
        rel_start = np.minimum(pos[m0:m1] - f0, len(fsq))
        rel_end = np.minimum(pos[m0 + 1:m1 + 1] - f0, len(fsq))
        bucket_sq[m0:m1] = cs_chunk[rel_end] - cs_chunk[rel_start]
    cs = np.empty(seg_len + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(bucket_sq, out=cs[1:])
    sums = cs[min_silence_len:] - cs[:-min_silence_len]
    counts = (pos[min_silence_len:] - pos[:-min_silence_len]) * ch
    rms = np.sqrt(np.maximum(sums, 0.0) / np.maximum(counts, 1))
    # audioop.rms truncates sqrt(mean(x^2)) to int, so verify borderline windows directly.
    exact_zero = sums == 0.0
    silent = np.where(exact_zero, 0.0 <= thresh, rms < thresh - 2.0)
    ambig = np.flatnonzero(~exact_zero & (rms >= thresh - 2.0) & (rms <= thresh + 2.0))
    for i in ambig:
        silent[i] = sound[int(i):int(i) + min_silence_len].rms <= thresh
    idx = np.flatnonzero(silent)
    if len(idx) == 0:
        return []
    gaps = np.flatnonzero(np.diff(idx) > min_silence_len)
    range_starts = np.r_[idx[0], idx[gaps + 1]]
    range_ends = np.r_[idx[gaps], idx[-1]] + min_silence_len
    return [[int(a), int(b)] for a, b in zip(range_starts, range_ends)]


def _detect_nonsilent_fast(sound, min_silence_len=100, silence_thresh=-45):
    silent_ranges = _detect_silence_fast(sound, min_silence_len=min_silence_len, silence_thresh=silence_thresh)
    len_seg = len(sound)
    if not silent_ranges:
        return [[0, len_seg]]
    if silent_ranges[0][0] == 0 and silent_ranges[0][1] == len_seg:
        return []
    prev_end = 0
    nonsilent = []
    for start_i, end_i in silent_ranges:
        nonsilent.append([prev_end, start_i])
        prev_end = end_i
    if prev_end != len_seg:
        nonsilent.append([prev_end, len_seg])
    if nonsilent and nonsilent[0] == [0, 0]:
        nonsilent.pop(0)
    return nonsilent


def silence_ranges(sound, keep_ms):
    """The ranges used by pydub split_on_silence, before consonant protection."""
    ranges = _detect_nonsilent_fast(sound, min_silence_len=100, silence_thresh=-45)
    if not ranges:
        ranges = _detect_nonsilent_fast(sound, min_silence_len=100, silence_thresh=sound.dBFS - 16)
    ranges = [[a - keep_ms, b + keep_ms] for a, b in ranges]
    for left, right in zip(ranges, ranges[1:]):
        if right[0] < left[1]:
            left[1] = right[0] = (left[1] + right[0]) // 2
    return [[max(0, a), min(len(sound), b)] for a, b in ranges]


def consonant_edge(db, share):
    # Breaths, f/th/h and room hiss share the -55..-40 dB, .60-.93 band, so audio
    # alone only extends over sibilants (above .93) or still-voiced sound. Weak
    # fricatives are protected by spelling where word timings exist.
    return db > -60 and (share > .93 or db > -45)


def protect_silence_edges(ranges, rms, hf, sr, duration_ms, words):
    protected = []
    for start, end in ranges:
        a, b = start, end
        # WhisperX may begin at the vowel. Spelling also protects weaker voiced
        # fricatives on the post-breath pass, on that same sample clock.
        for word in words:
            ws, we = word["start"] * 1000, word["end"] * 1000
            if abs(ws - start) <= 120 and we >= start and fricative_word(word["word"], "start"):
                a = min(a, max(start - 120, math.floor(ws - 80)))
            if abs(we - end) <= 120 and ws <= end and fricative_word(word["word"], "end"):
                b = max(b, min(end + 120, math.ceil(we + 80)))
        while a > max(0, start - 120):
            if not consonant_edge(*frame_at(rms, hf, sr, (a - 10) / 1000)):
                break
            a = max(0, start - 120, a - 5)
        while b < min(duration_ms, end + 120):
            if not consonant_edge(*frame_at(rms, hf, sr, (b + 10) / 1000)):
                break
            b = min(duration_ms, end + 120, b + 5)
        a, b = max(0, a), min(duration_ms, b)
        # Extensions can meet across short gaps. Keep their union exactly once.
        if protected and a <= protected[-1][1]:
            protected[-1][1] = max(protected[-1][1], b)
        else:
            protected.append([a, b])
    return protected


def remove_silence(source, destination, keep_ms=50, words=None):
    from pydub import AudioSegment
    sound = AudioSegment.from_file(source)
    ranges = silence_ranges(sound, keep_ms)
    rms, hf, sr = measure_frames(source)
    ranges = protect_silence_edges(ranges, rms, hf, sr, len(sound), words or [])
    chunks = [sound[a:b]._data for a, b in ranges if b > a]
    combined = sound._spawn(b"".join(chunks)) if chunks else sound
    if len(combined) == 0:
        combined = sound
    combined.export(destination, format="wav")


def load_words(filename, duration):
    words, _ = timed_words(json.loads(Path(filename).read_text(encoding="utf-8-sig")))
    if not words or any(w["end"] > duration + .1 for w in words):
        raise ValueError("Word timings must match the audio being cleaned")
    return sorted(words, key=lambda w: (w["start"], w["end"]))


def transcribe_words(source, directory, progress=None):
    # Use Axis's existing WhisperX command and timing parser, on the post-silence audio.
    # Unbuffered output goes to a file so its progress lines can be read while it runs.
    log_path = directory / "whisperx.log"
    percent, raw, aligning, read_to = None, None, False, 0
    deadline = time.monotonic() + TRANSCRIBE_TIMEOUT_SECONDS
    with log_path.open("wb") as log:
        process = managed_process([sys.executable, "-u", str(Path(__file__).resolve().parent / "axis_whisperx.py"), str(source), "--output_dir", str(directory),
                                 "--output_format", "json", "--model", "medium.en",
                                 "--device", "auto", "--print_progress", "True"], log)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("whisperx", TRANSCRIBE_TIMEOUT_SECONDS)
            try:
                process.wait(timeout=min(1, remaining))
                break
            except subprocess.TimeoutExpired:
                with log_path.open("rb") as log:
                    log.seek(read_to)
                    chunk = log.read()
                # Leave a partial last line until the rest of it arrives.
                chunk = chunk[:chunk.rfind(b"\n") + 1]
                read_to += len(chunk)
                before = percent
                percent, raw, aligning = whisperx_percent(chunk.decode("utf-8", "replace"), raw, aligning)
                if progress and percent != before:
                    progress.update(percent)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        raise ValueError("WhisperX timed out. Cleanup stopped and its temporary files were removed.") from None
    except BaseException:
        kill_tree(process)
        raise
    if process.returncode:
        detail = log_path.read_text(encoding="utf-8", errors="replace")[-500:]
        raise ValueError("WhisperX failed. Check Transcription setup in Axis Diagnostics. " + detail)
    return directory / (source.stem + ".json")


def cleanup_steps(mode, transcript=None):
    steps = []
    if mode in ("silence", "both", "sandwich"):
        steps.append("silence")
    if mode in ("breaths", "both", "sandwich"):
        steps += ["breaths"] if transcript else ["transcribe", "breaths"]
    if mode == "sandwich":
        steps.append("final-silence")
    return steps


OUTPUT_SUFFIXES = ("_SilenceRemoved.wav", "_NoBreaths.wav", "_breaths.csv", "_SilenceBreathsSilence.wav")


def next_output_base(folder, stem):
    """Choose a clean, collision-free output base path: <stem>, then <stem>_2, <stem>_3, ..."""
    candidate = folder / stem
    if not any(Path(str(candidate) + suffix).exists() for suffix in OUTPUT_SUFFIXES):
        return candidate
    for index in range(2, 10000):
        candidate = folder / f"{stem}_{index}"
        if not any(Path(str(candidate) + suffix).exists() for suffix in OUTPUT_SUFFIXES):
            return candidate
    return folder / f"{stem}_{uuid.uuid4().hex[:6]}"


def cleanup(source, mode="both", keep_ms=50, transcript=None, output_dir=None, job_id=None, workspace=None,
            progress_file=None, output_base=None):
    source = Path(source).resolve(strict=True)
    if mode not in MODES or type(keep_ms) is not int or not 0 <= keep_ms <= 5000:
        raise ValueError("Choose a cleanup mode and 0-5000 ms retained silence")
    if transcript and mode in ("both", "sandwich"):
        raise ValueError("This mode transcribes after silence removal; source timings cannot be reused")
    folder = Path(output_dir).resolve() if output_dir else source.parent
    folder.mkdir(parents=True, exist_ok=True)
    # Exclusive creation reserves every output; even concurrent runs cannot overwrite files.
    if output_base:
        base = folder / Path(output_base).name
    elif job_id:
        base = folder / f"{source.stem}_{job_id}"
    else:
        base = next_output_base(folder, source.stem)
    reserved = []
    progress = Progress(progress_file, cleanup_steps(mode, transcript))
    progress.write()

    def reserve(suffix):
        filename = Path(str(base) + suffix)
        with filename.open("xb"):
            pass
        reserved.append(filename)
        return filename

    try:
        with tempfile.TemporaryDirectory(prefix="axis-vo-", dir=workspace or folder) as temporary:
            temporary = Path(temporary)
            current = source
            try:
                info = sf.info(current)
                if info.subtype not in ("PCM_U8", "PCM_16", "PCM_24", "PCM_32", "FLOAT", "DOUBLE"):
                    raise ValueError("Decode compressed audio first")
            except (sf.LibsndfileError, ValueError):
                from pydub import AudioSegment
                current = temporary / "decoded.wav"
                AudioSegment.from_file(source).export(current, format="wav")
                info = sf.info(current)
            before = info.duration
            progress.audio_seconds = before
            progress.write()
            silence_path = None
            if mode in ("silence", "both", "sandwich"):
                silence_path = reserve("_SilenceRemoved.wav")
                remove_silence(current, silence_path, keep_ms)
                current = silence_path
            regions = []
            csv_path = None
            breaths_path = None
            if mode in ("breaths", "both", "sandwich"):
                if not transcript:
                    progress.start("transcribe")
                timing_path = Path(transcript) if transcript else transcribe_words(current, temporary, progress)
                progress.start("breaths")
                words = load_words(timing_path, sf.info(current).duration)
                regions, sr = breath_regions(current, words)
                destination = reserve("_NoBreaths.wav")
                render_breaths(current, destination, regions)
                breaths_path = destination
                current = destination
                csv_path = reserve("_breaths.csv")
                with csv_path.open("w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["start_s", "end_s", "dur_s", "start_sample", "end_sample"])
                    writer.writerows([(round(a / sr, 3), round(b / sr, 3), round((b - a) / sr, 3), a, b)
                                      for a, b in regions])
            if mode == "sandwich":
                progress.start("final-silence")
                destination = reserve("_SilenceBreathsSilence.wav")
                remove_silence(current, destination, keep_ms, words)
                current = destination
            result = {"outputPath": str(current), "silencePath": str(silence_path) if silence_path else None,
                      "breathsPath": str(breaths_path) if breaths_path else None,
                      "regionsPath": str(csv_path) if csv_path else None, "regions": len(regions),
                      "beforeSeconds": before, "afterSeconds": sf.info(current).duration}
            return result
    except BaseException:
        for filename in reserved:
            filename.unlink(missing_ok=True)
        raise


def supervise(command, timeout, cancel_file=None):
    process = managed_process(command)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_file and cancel_file.exists():
                raise ValueError("VO cleanup cancelled. Temporary files and unfinished outputs were removed.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("VO cleanup timed out. Temporary files and unfinished outputs were removed.")
            try:
                stdout, stderr = process.communicate(timeout=min(.25, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise ValueError(stderr.strip()[-1000:] or "VO cleanup failed.")
        return stdout
    except BaseException:
        kill_tree(process)
        raise


def run_job(args):
    source = args.input.resolve(strict=True)
    folder = args.output_dir.resolve() if args.output_dir else source.parent
    folder.mkdir(parents=True, exist_ok=True)
    base_path = next_output_base(folder, source.stem)
    outputs = [Path(str(base_path) + suffix) for suffix in OUTPUT_SUFFIXES]
    if any(p.exists() for p in outputs):
        raise ValueError("Could not reserve unique cleanup outputs. Try again.")
    # The supervisor owns the workspace and output names, so even a terminated
    # worker or WhisperX descendant cannot bypass failure cleanup.
    try:
        with tempfile.TemporaryDirectory(prefix="axis-vo-job-", dir=folder) as workspace:
            command = [sys.executable, str(Path(__file__).resolve()), "--worker", "--input", str(source),
                       "--mode", args.mode, "--keep-ms", str(args.keep_ms), "--output-dir", str(folder),
                       "--output-base", base_path.name, "--workspace", workspace]
            if args.transcript:
                command += ["--transcript", str(args.transcript)]
            if args.progress_file:
                command += ["--progress-file", str(args.progress_file)]
            return supervise(command, args.timeout_seconds, args.cancel_file)
    except BaseException:
        for filename in outputs:
            filename.unlink(missing_ok=True)
        raise


def main():
    if os.name != "nt":
        def stop(_signum, _frame):
            raise KeyboardInterrupt("VO cleanup stopped")
        signal.signal(signal.SIGTERM, stop)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--mode", choices=MODES, default="both")
    parser.add_argument("--keep-ms", type=int, default=50)
    parser.add_argument("--transcript", type=Path, help="Existing source word timings, breaths-only mode")
    parser.add_argument("--output-dir", type=Path, help="Test/artifact override; default is beside source")
    parser.add_argument("--cancel-file", type=Path, help="Stop gracefully when this file exists")
    parser.add_argument("--progress-file", type=Path, help="Keep this JSON file updated with the running step")
    parser.add_argument("--timeout-seconds", type=float, default=JOB_TIMEOUT_SECONDS)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--job-id", help=argparse.SUPPRESS)
    parser.add_argument("--output-base", help=argparse.SUPPRESS)
    parser.add_argument("--workspace", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if not 0 < args.timeout_seconds <= JOB_TIMEOUT_SECONDS:
            raise ValueError("Invalid cleanup deadline")
        if args.worker:
            print(json.dumps(cleanup(args.input, args.mode, args.keep_ms, args.transcript,
                                     args.output_dir, args.job_id, args.workspace, args.progress_file,
                                     args.output_base)))
        else:
            print(run_job(args), end="")
    except FileNotFoundError:
        print("Audio file not found.", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
