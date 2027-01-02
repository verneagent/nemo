#import <Foundation/Foundation.h>
#import <CoreAudio/CoreAudio.h>

static AudioDeviceID inputs[3][2] = {{0}, {12}, {34}};
static UInt32 counts[3] = {0, 1, 1};
static pid_t reader;
static BOOL readValue(AudioObjectID obj, UInt32 key, void *out, UInt32 bytes) {
  if (key == kAudioProcessPropertyPID) {
    *(pid_t *)out = reader;
    return reader != 0;
  }
  assert(key == kAudioProcessPropertyIsRunningInput && bytes == sizeof(UInt32));
  *(UInt32 *)out = counts[obj] != 0 || obj == 2;
  return YES;
}
static OSStatus getData(AudioObjectID obj, const AudioObjectPropertyAddress *addr,
                        UInt32 n, const void *qualifier, UInt32 *size, void *out) {
  if (addr->mSelector == kAudioHardwarePropertyProcessObjectList) {
    AudioObjectID ids[] = {1, 2};
    *size = sizeof(ids);
    memcpy(out, ids, *size);
    return 0;
  }
  assert(addr->mSelector == kAudioProcessPropertyDevices &&
         addr->mScope == kAudioObjectPropertyScopeInput);
  if (counts[obj] > 2) return -1;
  *size = counts[obj] * sizeof(AudioDeviceID);
  memcpy(out, inputs[obj], *size);
  return 0;
}
#define AudioObjectGetPropertyData getData
#include "../scripts/doubao_input_guard.h"

int main(int argc, char **argv) {
  counts[2] = 0;
  reader = getpid();
  assert(!checkInputRoutes(12, 1));
  BOOL control = argc == 2 && !strcmp(argv[1], "control");
  atomic_store(&privateTapRunning, !control);
  assert(checkInputRoutes(12, 1) == !control);
  reader = getpid() + 1;
  assert(!checkInputRoutes(12, 1));
  reader = 0;
  assert(!checkInputRoutes(12, 1));
  reader = getpid();
  counts[2] = 1;
  assert(checkInputRoutes(12, 1));
  assert(!checkInputRoutes(12, 0));
  assert(!checkInputRoutes(12, 2));
  assert(!checkInputRoutes(12, 3));
  counts[1] = 2;
  inputs[1][1] = 34;
  assert(!checkInputRoutes(12, 1));
  counts[1] = 1;
  counts[2] = 2;
  inputs[2][1] = 12;
  assert(!checkInputRoutes(12, 1));
  counts[2] = 3;
  assert(!checkInputRoutes(12, 1));
  counts[1] = 0;
  counts[2] = 1;
  assert(checkInputRoutes(12, 0));
  assert(!checkInputRoutes(12, 1));
}
