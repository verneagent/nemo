#pragma once
// Inspect routes without changing the system default or launching any application.
#import <Foundation/Foundation.h>
#import <AudioToolbox/AudioToolbox.h>
#import <CoreAudio/CoreAudio.h>
#include <libproc.h>
#include <stdatomic.h>
#include <unistd.h>

static BOOL readProperty(AudioObjectID id, UInt32 key, void *value, UInt32 size) {
  AudioObjectPropertyAddress addr = {key, kAudioObjectPropertyScopeGlobal, 0};
  UInt32 bytes = size;
  return !AudioObjectGetPropertyData(id, &addr, 0, NULL, &bytes, value) && bytes == size;
}

static NSString *deviceString(AudioObjectID device, UInt32 key) {
  CFStringRef value = NULL;
  if (!readProperty(device, key, &value, sizeof(value))) return nil;
  return CFBridgingRelease(value);
}

static AudioDeviceID defaultInput(void) {
  AudioDeviceID input = 0;
  readProperty(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultInputDevice, &input, sizeof(input));
  return input;
}

static AudioDeviceID blackhole(void) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal, 0};
  AudioDeviceID devices[256], found = 0;
  UInt32 size = sizeof(devices);
  if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, devices)) return 0;
  for (unsigned i = 0; i < size / sizeof(*devices); ++i) {
    if ([deviceString(devices[i], kAudioObjectPropertyName) isEqual:@"BlackHole 2ch"]) {
      if (found) return 0;
      found = devices[i];
    }
  }
  return found;
}

static BOOL routes(AudioDeviceID expected, BOOL activeOnly) {
  BOOL matched = NO;
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyProcessObjectList, kAudioObjectPropertyScopeGlobal, 0};
  AudioObjectID processes[1024];
  UInt32 size = sizeof(processes);
  OSStatus status = AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, processes);
  if (status) {
    fprintf(stderr, "Cannot query audio processes: %d\n", status);
    return NO;
  }
  for (unsigned i = 0; i < size / sizeof(*processes); ++i) {
    AudioObjectID obj = processes[i];
    pid_t pid;
    char path[PROC_PIDPATHINFO_MAXSIZE];
    if (!readProperty(obj, kAudioProcessPropertyPID, &pid, sizeof(pid)) ||
        proc_pidpath(pid, path, sizeof(path)) <= 0) continue;
    NSString *exe = [NSString stringWithUTF8String:path];
    if (pid != getpid() && ![exe hasPrefix:@"/Applications/Doubao.app/"] &&
        ![exe hasPrefix:@"/Applications/Lark.app/"] &&
        ![exe hasPrefix:@"/Applications/LarkSuite.app/"]) continue;
    AudioObjectPropertyAddress input = {kAudioProcessPropertyDevices, kAudioObjectPropertyScopeInput, 0};
    AudioDeviceID devices[64];
    UInt32 bytes = sizeof(devices), running;
    Boolean writable;
    if (!readProperty(obj, kAudioProcessPropertyIsRunningInput, &running, sizeof(running)) ||
        AudioObjectIsPropertySettable(obj, &input, &writable) ||
        AudioObjectGetPropertyData(obj, &input, 0, NULL, &bytes, devices)) {
      fprintf(stderr, "Input route unavailable for pid=%d\n", pid);
      continue;
    }
    if (activeOnly && !running) continue;
    if (pid == getpid() && running && bytes == sizeof(*devices) && devices[0] == expected)
      matched = YES;
    printf("%s pid=%d active=%u writable=%d", exe.lastPathComponent.UTF8String, pid, running, writable);
    for (unsigned j = 0; j < bytes / sizeof(*devices); ++j)
      printf(" device=%s", (deviceString(devices[j], kAudioObjectPropertyName) ?: @"unknown").UTF8String);
    puts("");
  }
  return matched;
}
