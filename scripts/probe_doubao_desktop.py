"""Replay local test questions into a Doubao desktop call via BlackHole 2ch.

Requires numpy and sounddevice. Select BlackHole 2ch as the input before
starting a test call. Pass mono 48 kHz PCM16 WAVs in order, e.g. a request
to count and then an interruption. End the call before restoring the mic.
Audio is sent to every client listening on BlackHole. This probe neither
opens a call nor changes system devices. Verify answers in the call and
with doubao --export SESSION. Exported text may include unspoken words.
"""

import argparse
import time
import wave
from pathlib import Path


def stereo_pcm(pcm: bytes) -> bytes:
    """Use opposite polarity on the two channels, as tested on macOS."""
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    left = np.int16(np.tanh(samples / 7000) * 29000)
    return np.column_stack((left, -left)).tobytes()


def read_question(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav:
        if wav.getparams()[:3] != (1, 2, 48000) or not wav.getnframes():
            raise ValueError(f"{path} requires nonempty mono 48 kHz PCM16")
        return stereo_pcm(wav.readframes(wav.getnframes()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("questions", nargs="+", type=Path)
    parser.add_argument("--gap", type=float, default=3.0, help="seconds between questions")
    args = parser.parse_args()
    if not 0 <= args.gap <= 3600:
        parser.error("gap must be between 0 and 3600 seconds")
    import sounddevice as sd

    questions = [read_question(path) for path in args.questions]
    device = "BlackHole 2ch"
    if sd.query_devices(kind="input")["name"] != device:
        parser.error("expected BlackHole 2ch as default input")
    if sd.query_devices(device, "output")["name"] != device:
        parser.error("expected BlackHole 2ch output")
    for index, question in enumerate(questions):
        if index:
            time.sleep(args.gap)
        with sd.RawOutputStream(
            device=device, channels=2, samplerate=48000, dtype="int16"
        ) as output:
            output.write(question)


if __name__ == "__main__":
    main()
