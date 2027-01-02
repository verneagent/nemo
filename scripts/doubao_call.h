// Shared by the macOS capture helper and its hardware-free lifecycle test.
static BOOL probeOnly;
static int runManagedCall(AudioDeviceID target, id button) {
  AudioDeviceID previous = currentInput();
  if (!previous || activeCall()) return failCall("busy");
  if (!checkInputRoutes(target, 0)) return failCall("route");
  BOOL attempted = NO;
  @try {
    if (previous != target && !setInput(target)) return failCall("device");
    if (stopping || currentInput() != target || activeCall()) return failCall("busy");
    if (!checkInputRoutes(target, 0)) return failCall("route");
    if (!clickPhone(button)) return failCall("dial");
    attempted = YES;
    for (int i = 0; i < 32 && !stopping; i++) {
      usleep(250000);
      if (selectCall()) {
        if (probeOnly) return 0;
        return runTap(selectCall);
      }
    }
    reportVerification();
    return failCall("verify");
  } @finally {
    if (attempted) {
      for (int i = 0; i < 10; i++) {
        closeCall();
        usleep(250000);
        if (!activeCall() && i >= 2) break;
      }
    }
    if (previous != target && currentInput() == target) {
      if (activeCall() || !setInput(previous))
        fprintf(stderr, "Microphone not restored. Check Doubao call and system input.\n");
    }
  }
}

static int managedCall(AudioDeviceID target, id button) {
  AudioDeviceID original = currentInput();
  int result = runManagedCall(target, button);
  if (!result && probeOnly) {
    if (activeCall() || currentInput() != original) return failCall("cleanup");
    puts("verified");
  }
  return result;
}
