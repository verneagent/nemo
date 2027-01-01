"""PCM conversion shared by the desktop call probe and WebRTC adapter."""


def stereo_pcm(pcm: bytes) -> bytes:
  """Use opposite polarity on the two channels, as tested on macOS."""
  import numpy as np

  samples = np.frombuffer(pcm, dtype="<i2").astype(float)
  left = np.int16(np.tanh(samples / 7000) * 29000)
  return np.column_stack((left, -left)).tobytes()
