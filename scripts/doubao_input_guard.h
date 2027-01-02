#include <stdatomic.h>
#include <unistd.h>

static atomic_bool privateTapRunning;

// Reject any other active client reading the meeting bus, regardless of its
// executable name. process=0 checks for conflicts before dialing.
static BOOL checkInputRoutes(AudioDeviceID target, AudioObjectID process) {
  if (!target) return NO;
  AudioObjectPropertyAddress list = {kAudioHardwarePropertyProcessObjectList,
                                     kAudioObjectPropertyScopeGlobal, 0};
  AudioObjectPropertyAddress input = {kAudioProcessPropertyDevices,
                                      kAudioObjectPropertyScopeInput, 0};
  AudioObjectID ids[1024];
  UInt32 size = sizeof(ids);
  if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &list, 0, NULL, &size, ids) ||
      size > sizeof(ids) || size % sizeof(*ids)) return NO;
  BOOL verified = !process;
  for (unsigned i = 0; i < size / sizeof(*ids); i++) {
    UInt32 running = 0;
    if (!readValue(ids[i], kAudioProcessPropertyIsRunningInput, &running, sizeof(running))) return NO;
    if (!running) continue;
    AudioDeviceID devices[64];
    UInt32 bytes = sizeof(devices);
    if (AudioObjectGetPropertyData(ids[i], &input, 0, NULL, &bytes, devices) ||
        bytes > sizeof(devices) || bytes % sizeof(*devices)) return NO;
    // A private aggregate tap can mark this helper as recording while
    // Core Audio returns an empty public input list for our own PID.
    if (!bytes) {
      pid_t pid = 0;
      if (process && ids[i] != process && atomic_load(&privateTapRunning) &&
          readValue(ids[i], kAudioProcessPropertyPID, &pid, sizeof(pid)) && pid == getpid()) continue;
      return NO;
    }
    if (ids[i] == process) {
      if (bytes != sizeof(*devices) || devices[0] != target) return NO;
      verified = YES;
    } else {
      for (unsigned j = 0; j < bytes / sizeof(*devices); j++)
        if (devices[j] == target) return NO;
    }
  }
  return verified;
}
