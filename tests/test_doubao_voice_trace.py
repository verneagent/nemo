from scripts.probe_doubao_voice_trace import MARKERS, collect, timeline


def trace(pid):
  return [b"[%d:2:0102/1458%02d.123:INFO] OMNIAV " % (pid, sec) + b" ".join(MARKERS[key])
          for sec, key in [(19, "record"), (20, "mmt"), (26, "render"), (43, "stop")]]


def check(lines):
  return timeline(collect(lines, b"0102/145810", b"0102/145855",
                          {1: b"0102/145816", 2: b"0102/145816"}))


def test_unique_call():
  assert check(trace(1)) == (1, b"0102/145819", b"0102/145826", b"0102/145843")
  assert check(trace(1) + trace(2)) is None
  assert check(trace(3)) is None


def test_mixed_or_partial_call():
  rows = trace(1)
  assert check(rows[:2] + trace(2)[2:]) is None
  assert check(rows[:1] + rows[2:]) is None
  assert check([line.replace(b"145826", b"145844") for line in rows]) is None
  assert check([line.replace(b"145819", b"145815") for line in rows]) is None


def startup_sample():
  return [
    b"[1:2:0102/145816.123000:INFO] OMNIAV mmt_link_service.cpp startSession",
    b"[1:2:0102/145816.129000:INFO] OMNIAV mmt_link_service.cpp onMoQConnectionStateChanged connected",
    b"[1:2:0102/145819.010000:INFO] OMNIAV mmt_link_service.cpp onSessionStarted",
    *trace(1)[::3],
  ]


def startup(lines):
  from scripts.probe_doubao_voice_trace import startup_times
  return startup_times(collect(lines, b"0102/145810", b"0102/145855", {1: b"0102/145816"}, startup=True))


def test_silent_call_requires_session_confirmation():
  lines = startup_sample()
  assert startup(lines) == {"request": 0, "connected": 6, "ack": 2887, "record": 3000, "stop": 27000}
  assert startup(lines + [trace(1)[2]])["render"] == 10000
  assert startup(lines[:2] + lines[3:]) is None


def test_reject_wrong_order_disconnected_and_unrelated_process():
  for src, dst in [(b"connected", b"disconnected"), (b"19.010000", b"19.990000"),
                   (b"1:2:0102/145819.010", b"2:2:0102/145819.010")]:
    assert startup([line.replace(src, dst) for line in startup_sample()]) is None
