#!/usr/bin/env python3
"""Standalone whisper transcription worker.

Runs in its own process so CUDA memory is reclaimed by the OS on exit.
Called by transcriber.py via subprocess.
"""

import argparse
import io
import json
import os
import re
import sys
from pathlib import Path

# Run as a script by transcriber.py, so the containing directory is already on
# sys.path; the package form is here for anyone importing the worker directly.
try:
    import loop_detect
except ImportError:  # pragma: no cover
    from . import loop_detect  # type: ignore

# Force UTF-8 on Windows
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


def _register_cuda_dll_dirs() -> None:
    """Preload nvidia-cublas-cu12's DLLs so ctranslate2 can find cuBLAS.

    ctranslate2's own __init__.py only registers its own package directory
    and preloads DLLs bundled there (e.g. cudnn64_9.dll) -- it does NOT
    know about the separate nvidia-cublas-cu12 pip package, so
    cublas64_12.dll is never preloaded. Registering the directory alone
    via os.add_dll_directory is *not* sufficient: ctranslate2's own
    internal load of cublas64_12.dll still fails with "Library
    cublas64_12.dll is not found or cannot be loaded" even with the
    directory registered. What works is preloading the DLLs into the
    process via ctypes.CDLL first -- once already loaded, ctranslate2's
    internal lookup just gets a handle to the loaded module.
    """
    import os
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import importlib.util
        spec = importlib.util.find_spec("nvidia.cublas")
        if spec and spec.submodule_search_locations:
            for loc in spec.submodule_search_locations:
                bin_dir = os.path.join(loc, "bin")
                if os.path.isdir(bin_dir):
                    os.add_dll_directory(bin_dir)
                    for name in ("cublasLt64_12.dll", "cublas64_12.dll"):
                        dll_path = os.path.join(bin_dir, name)
                        if os.path.isfile(dll_path):
                            ctypes.CDLL(dll_path)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--audio", required=True, help="Path to audio file")
    parser.add_argument("--output", required=True, help="Path to write transcript")
    parser.add_argument("--model", default="large-v3", help="Whisper model name")
    parser.add_argument("--language", default=None, help="Language code")
    parser.add_argument("--initial-prompt", default=None, help="Decoder priming prompt")
    parser.add_argument("--corrections-json", default=None, help="Path to vocabulary corrections JSON")
    args = parser.parse_args()

    _register_cuda_dll_dirs()
    from faster_whisper import WhisperModel
    import numpy as np

    # CUDA detection — run a real inference step, not just construction,
    # because cublas64_12.dll is lazy-loaded on first matmul.
    device, compute_type = "cpu", "int8"
    try:
        _test = WhisperModel("tiny", device="cuda", compute_type="float16")
        silence = np.zeros(16000, dtype=np.float32)
        list(_test.transcribe(silence, vad_filter=False)[0])
        del _test
        device, compute_type = "cuda", "float16"
        print(f"[worker] CUDA detected", flush=True)
    except Exception:
        print(f"[worker] Using CPU", flush=True)

    print(f"[worker] Loading {args.model} on {device} ({compute_type})...", flush=True)
    model = WhisperModel(args.model, device=device, compute_type=compute_type)

    kwargs = {}
    if args.language:
        kwargs["language"] = args.language
    if args.initial_prompt:
        kwargs["initial_prompt"] = args.initial_prompt

    # ------------------------------------------------------------------
    # Transcription, with a second attempt when the decoder latches.
    #
    # Pass 1 keeps the historical parameters, so episodes that transcribe
    # cleanly (about 93% of the back catalogue) come out unchanged.  Only a
    # flagged result pays for a retry, and the retry removes the mechanism
    # the latch depends on rather than just rolling the dice again.
    # ------------------------------------------------------------------

    def _run_pass(label, extra):
        segments, info = model.transcribe(str(args.audio), **{**kwargs, **extra})
        parts, n = [], 0
        for segment in segments:
            parts.append(segment.text.strip())
            n += 1
            if n % 50 == 0:
                print(f"[worker] {label}{n} segments...", flush=True)
        return "\n".join(parts), n, info

    print(f"[worker] Transcribing...", flush=True)
    full_text, segment_count, info = _run_pass("", {})
    stats = loop_detect.analyze(full_text)
    print(f"[worker] loop-check {loop_detect.describe(stats)}", flush=True)
    attempts = [dict(params="default", **{k: stats[k] for k in
                                          ("verdict", "max_run", "loop_ratio")})]

    if stats["verdict"] != loop_detect.CLEAN:
        print(f"[worker] Repetition detected — re-transcribing without "
              f"previous-text conditioning", flush=True)
        # condition_on_previous_text is what lets the model echo its own last
        # sentence into the next window.  The n-gram block is set at 6 rather
        # than 3 so it breaks a repeated sentence without penalising the
        # short repeats ("you know, you know") that real speech is full of.
        # The temperature fallback list is left at its default, since that is
        # what recovers a window whose greedy decode fails.
        try:
            r_text, r_count, r_info = _run_pass("retry ", {
                "condition_on_previous_text": False,
                "no_repeat_ngram_size": 6,
                "vad_filter": True,
            })
            r_stats = loop_detect.analyze(r_text)
            print(f"[worker] loop-check retry {loop_detect.describe(r_stats)}",
                  flush=True)
            attempts.append(dict(params="no-condition",
                                 **{k: r_stats[k] for k in
                                    ("verdict", "max_run", "loop_ratio")}))
            if loop_detect.is_better(r_stats, stats):
                full_text, segment_count, info, stats = (
                    r_text, r_count, r_info, r_stats)
                print(f"[worker] Keeping retry result", flush=True)
            else:
                print(f"[worker] Retry no better — keeping first result",
                      flush=True)
        except Exception as e:
            print(f"[worker] Retry failed ({e}) — keeping first result",
                  flush=True)

    # Apply vocabulary corrections if provided
    corrections_count = 0
    if args.corrections_json and Path(args.corrections_json).exists():
        try:
            corrections = json.loads(Path(args.corrections_json).read_text(encoding="utf-8"))
            for wrong in sorted(corrections, key=len, reverse=True):
                right = corrections[wrong]
                pattern = re.compile(r"\b" + re.escape(wrong) + r"\b", re.IGNORECASE)
                def _sub(match, replacement=right):
                    found = match.group(0)
                    if found[:1].isupper() and replacement[:1].islower():
                        return replacement[:1].upper() + replacement[1:]
                    return replacement
                full_text, n = pattern.subn(_sub, full_text)
                corrections_count += n
        except Exception as e:
            print(f"[worker] Correction error: {e}", flush=True)

    # WRITE TRANSCRIPT BEFORE ANY CLEANUP
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(full_text, encoding="utf-8")

    # Write metadata as JSON to stdout for parent to parse
    meta = {
        "language": info.language if hasattr(info, "language") else (args.language or "unknown"),
        "duration": info.duration if hasattr(info, "duration") else 0,
        "segments_count": segment_count,
        "vocabulary_corrections": corrections_count,
        "transcript_size_kb": output_path.stat().st_size / 1024,
        # Carried to the parent so it can refuse to summarize a transcript
        # that is still looping after the retry, and to the sidecar so the
        # verdict stays auditable long after the audio is purged.
        "loop_verdict": stats["verdict"],
        "loop_max_run": stats["max_run"],
        "loop_ratio": stats["loop_ratio"],
        "loop_redundant_words": stats["redundant_words"],
        "loop_offenders": stats["offenders"],
        "loop_attempts": attempts,
    }
    print(f"\n__META__{json.dumps(meta)}__META__", flush=True)
    print(f"[worker] Done: {output_path.name} ({meta['transcript_size_kb']:.1f} KB, {segment_count} segments)", flush=True)

    # Leave without ever running ctranslate2's destructor.
    #
    # Every run used to exit 0xC0000409 (3221226505, STATUS_STACK_BUFFER_OVERRUN)
    # because that destructor ran against a CUDA context the interpreter had
    # already begun dismantling. The parent tolerated it as a "teardown crash",
    # which meant a *real* crash was indistinguishable from the normal path.
    #
    # Freeing the model explicitly (del + gc.collect) does not help: measured
    # on two real episodes, it still exits 3221226505, because it runs the very
    # destructor that crashes -- just earlier and synchronously. The fix is to
    # not run it at all. os._exit skips interpreter shutdown and every
    # destructor with it, so the model is still alive at exit and the OS
    # reclaims both host and device memory, which is what it did anyway.
    #
    # `model` is deliberately left referenced. stdout/stderr must be flushed by
    # hand, because os._exit does not.
    assert model is not None  # keep the reference alive to exit
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
