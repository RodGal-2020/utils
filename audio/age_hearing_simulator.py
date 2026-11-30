#!/usr/bin/env python3
"""
age_hearing_simulator.py
========================

Simulate how an audio file sounds to listeners of different ages.

With age, the ear progressively loses sensitivity, mostly at high
frequencies (age-related hearing loss, "presbycusis"). This script applies,
for each age profile, a frequency-dependent attenuation curve based on
approximate median hearing-threshold shifts (in the spirit of ISO 7029),
plus a roll-off above the highest frequency typically audible at that age.

Usage
-----
    # Process one file inside a folder
    python age_hearing_simulator.py music/ -f song.wav

    # Process a file by path
    python age_hearing_simulator.py music/song.mp3

    # Process every audio file in a folder
    python age_hearing_simulator.py music/

    # Choose output folder and specific ages
    python age_hearing_simulator.py music/ -f song.wav -o results/ --ages 10 30 50 70 90

Output files are named  <original>_age<NN>.<ext>  in the output folder
(default: ./output/).

Dependencies
------------
    numpy, scipy                     (required)
    soundfile                        (optional: wav/flac/ogg read & write)
    ffmpeg on PATH                   (optional: mp3/m4a/aac/... read & write)
Plain .wav works with only numpy + scipy.

Note: this is an approximate, educational simulation of *median* hearing
for each age. Real hearing varies a lot between individuals, and hearing
loss also affects things a filter cannot reproduce (loudness recruitment,
reduced clarity in noise, tinnitus...).
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from scipy import signal
from scipy.io import wavfile

AUDIO_EXTENSIONS = {".wav", ".flac", ".ogg", ".mp3", ".m4a", ".aac", ".opus", ".aiff", ".aif", ".wma"}

# ---------------------------------------------------------------------------
# Hearing model
# ---------------------------------------------------------------------------

# Audiometric frequencies (Hz)
REF_FREQS = np.array([125, 250, 500, 1000, 2000, 3000, 4000, 6000, 8000], dtype=float)

# Approximate median hearing threshold shift (dB) vs. a young adult,
# averaged across sexes (values in the spirit of ISO 7029).
# Rows: age in years -> shift at each REF_FREQS entry.
THRESHOLD_TABLE = {
    20: [0, 0, 0, 0, 0, 0, 0, 0, 0],
    30: [0, 0, 0, 1, 2, 3, 4, 5, 6],
    40: [1, 1, 1, 2, 4, 7, 9, 11, 13],
    50: [2, 2, 3, 4, 8, 13, 17, 21, 25],
    60: [3, 4, 5, 7, 13, 21, 27, 32, 38],
    70: [5, 6, 8, 11, 20, 30, 38, 45, 52],
    80: [7, 9, 12, 16, 28, 40, 50, 58, 66],
    90: [10, 12, 16, 22, 36, 50, 60, 68, 75],
}

# Approximate upper limit of audible frequency (Hz) by age.
UPPER_LIMIT_TABLE = {
    5: 20000, 15: 19000, 20: 18000, 30: 16000, 40: 14500,
    50: 12500, 60: 10500, 70: 8500, 80: 7000, 90: 6000,
}

DEFAULT_AGES = [10, 20, 30, 40, 50, 60, 70, 80]

MAX_ATTENUATION_DB = 80.0   # floor for the gain curve
ROLLOFF_DB_PER_OCT = 48.0   # slope above the upper audible limit
EXTRA_SLOPE_ABOVE_8K = 12.0  # dB per octave of additional loss above 8 kHz (scaled by age)


def _interp_by_age(table: dict, age: float):
    ages = np.array(sorted(table))
    values = np.array([table[a] for a in ages], dtype=float)
    age = float(np.clip(age, ages[0], ages[-1]))
    if values.ndim == 1:
        return float(np.interp(age, ages, values))
    return np.array([np.interp(age, ages, values[:, i]) for i in range(values.shape[1])])


def attenuation_curve_db(age: float, freqs: np.ndarray) -> np.ndarray:
    """Attenuation in dB (positive = quieter) for a listener of `age` at `freqs` (Hz)."""
    freqs = np.maximum(np.asarray(freqs, dtype=float), 1.0)
    shifts = _interp_by_age(THRESHOLD_TABLE, age)
    log_f = np.log2(freqs)
    log_ref = np.log2(REF_FREQS)

    att = np.interp(log_f, log_ref, shifts)  # flat extrapolation at both ends

    # Above 8 kHz: losses keep increasing, more steeply for older people.
    age_factor = np.clip((age - 20) / 40.0, 0, 2)
    above = log_f > log_ref[-1]
    att[above] += (log_f[above] - log_ref[-1]) * EXTRA_SLOPE_ABOVE_8K * age_factor

    # Steep roll-off above the upper audible frequency limit.
    limit = _interp_by_age(UPPER_LIMIT_TABLE, age)
    over = freqs > limit
    att[over] += (np.log2(freqs[over]) - np.log2(limit)) * ROLLOFF_DB_PER_OCT

    return np.clip(att, 0.0, MAX_ATTENUATION_DB)


def design_filter(age: float, sr: int, numtaps: int | None = None) -> np.ndarray:
    """Linear-phase FIR filter reproducing the attenuation curve for `age`."""
    if numtaps is None:
        # ~90 ms of filter gives good resolution down to low frequencies
        numtaps = int(sr * 0.09) | 1  # odd length -> type I FIR
    nyq = sr / 2.0
    freqs = np.concatenate([[0.0], np.geomspace(20.0, nyq * 0.999, 256), [nyq]])
    gains = 10 ** (-attenuation_curve_db(age, freqs) / 20.0)
    return signal.firwin2(numtaps, freqs, gains, fs=sr, window="hann")


def simulate_age(audio: np.ndarray, sr: int, age: float) -> np.ndarray:
    """Apply the age filter to audio of shape (n_samples, n_channels)."""
    taps = design_filter(age, sr)
    delay = (len(taps) - 1) // 2
    out = np.empty_like(audio)
    for ch in range(audio.shape[1]):
        y = signal.oaconvolve(audio[:, ch], taps, mode="full")
        out[:, ch] = y[delay:delay + audio.shape[0]]  # compensate filter delay
    return out


# ---------------------------------------------------------------------------
# Audio I/O
# ---------------------------------------------------------------------------

try:
    import soundfile as sf  # type: ignore
except ImportError:  # pragma: no cover
    sf = None

SOUNDFILE_EXTS = {".wav", ".flac", ".ogg", ".aiff", ".aif"}


def _to_float(data: np.ndarray) -> np.ndarray:
    if np.issubdtype(data.dtype, np.floating):
        return data.astype(np.float64)
    if data.dtype == np.uint8:
        return (data.astype(np.float64) - 128) / 128.0
    return data.astype(np.float64) / float(np.iinfo(data.dtype).max)


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("This format needs ffmpeg on PATH (or convert the file to .wav first).")
    return exe


def read_audio(path: Path) -> tuple[np.ndarray, int]:
    ext = path.suffix.lower()
    if sf is not None and ext in SOUNDFILE_EXTS:
        data, sr = sf.read(str(path), dtype="float64", always_2d=True)
        return data, sr
    if ext == ".wav":
        sr, data = wavfile.read(str(path))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "in.wav"
            subprocess.run([_ffmpeg(), "-v", "error", "-y", "-i", str(path),
                            "-c:a", "pcm_f32le", str(wav)], check=True)
            sr, data = wavfile.read(str(wav))
    data = _to_float(data)
    if data.ndim == 1:
        data = data[:, None]
    return data, sr


def write_audio(path: Path, data: np.ndarray, sr: int) -> None:
    ext = path.suffix.lower()
    pcm16 = (np.clip(data, -1.0, 1.0) * 32767).astype(np.int16)
    if sf is not None and ext in SOUNDFILE_EXTS:
        sf.write(str(path), data, sr)
    elif ext == ".wav":
        wavfile.write(str(path), sr, pcm16)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "out.wav"
            wavfile.write(str(wav), sr, pcm16)
            subprocess.run([_ffmpeg(), "-v", "error", "-y", "-i", str(wav), str(path)], check=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def collect_inputs(input_path: Path, filename: str | None) -> list[Path]:
    if filename:
        candidate = input_path / filename if input_path.is_dir() else Path(filename)
        if not candidate.is_file():
            sys.exit(f"Error: file not found: {candidate}")
        return [candidate]
    if input_path.is_file():
        return [input_path]
    if input_path.is_dir():
        files = sorted(p for p in input_path.iterdir()
                       if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS)
        if not files:
            sys.exit(f"Error: no audio files found in {input_path}")
        return files
    sys.exit(f"Error: {input_path} does not exist")


def process_file(path: Path, out_dir: Path, ages: list[float], out_format: str | None,
                 keep_level: bool) -> None:
    audio, sr = read_audio(path)
    peak_in = np.max(np.abs(audio)) or 1.0
    ext = f".{out_format.lstrip('.')}" if out_format else path.suffix.lower()
    print(f"{path.name}  ({sr} Hz, {audio.shape[1]} ch, {audio.shape[0] / sr:.1f} s)")

    for age in ages:
        out = simulate_age(audio, sr, age)
        peak_out = np.max(np.abs(out)) or 1.0
        if keep_level:
            # Do not make the result louder than the original: only prevent clipping.
            if peak_out > 0.999:
                out *= 0.999 / peak_out
        else:
            # Normalise peak to the original, so only the timbre changes.
            out *= min(peak_in, 0.999) / peak_out
        out_path = out_dir / f"{path.stem}_age{int(round(age)):02d}{ext}"
        write_audio(out_path, out, sr)
        limit = _interp_by_age(UPPER_LIMIT_TABLE, age)
        print(f"  age {age:>4g}: hears up to ~{limit / 1000:.1f} kHz -> {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Simulate how an audio file sounds to people of different ages.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  %(prog)s music/ -f song.wav\n"
               "  %(prog)s music/song.mp3 --ages 15 45 75\n"
               "  %(prog)s music/ -o results/",
    )
    parser.add_argument("input", type=Path,
                        help="Input folder (or direct path to an audio file).")
    parser.add_argument("-f", "--file", dest="filename",
                        help="Name of the audio file inside the input folder. "
                             "If omitted and input is a folder, all audio files are processed.")
    parser.add_argument("-o", "--output", type=Path, default=Path("output"),
                        help="Output folder (default: output/).")
    parser.add_argument("--ages", type=float, nargs="+", default=DEFAULT_AGES,
                        help=f"Listener ages to simulate (default: {' '.join(map(str, DEFAULT_AGES))}).")
    parser.add_argument("--format", dest="out_format",
                        help="Output format/extension, e.g. wav, flac, mp3 (default: same as input).")
    parser.add_argument("--keep-level", action="store_true",
                        help="Keep the attenuated (quieter) level instead of re-normalising "
                             "the peak, so the loss of loudness is audible too.")
    parser.add_argument("--plot", action="store_true",
                        help="Save a PNG with the attenuation curves (requires matplotlib).")
    args = parser.parse_args()

    files = collect_inputs(args.input, args.filename)
    args.output.mkdir(parents=True, exist_ok=True)

    for path in files:
        try:
            process_file(path, args.output, args.ages, args.out_format, args.keep_level)
        except Exception as exc:  # keep going with the other files
            print(f"  ! failed to process {path.name}: {exc}", file=sys.stderr)

    if args.plot:
        save_plot(args.output / "hearing_curves.png", args.ages)


def save_plot(path: Path, ages: list[float]) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not installed; skipping plot.", file=sys.stderr)
        return
    f = np.geomspace(20, 22050, 500)
    fig, ax = plt.subplots(figsize=(8, 4.5))
    for age in ages:
        ax.semilogx(f, -attenuation_curve_db(age, f), label=f"{age:g} years")
    ax.set_xlabel("Frequency (Hz)")
    ax.set_ylabel("Gain (dB)")
    ax.set_title("Simulated hearing by age")
    ax.set_ylim(-MAX_ATTENUATION_DB - 5, 5)
    ax.grid(True, which="both", alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    print(f"Curves saved to {path}")


if __name__ == "__main__":
    main()
