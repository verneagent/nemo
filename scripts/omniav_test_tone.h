// Local session test only. Play 1 kHz into the verified virtual bus, never the default output.
extern atomic_uint toneBuffers, totalBuffers, returnBuffers;
extern BOOL measureTone;
static void finishedTone(void *ctx, AudioQueueRef queue, AudioQueueBufferRef buffer) {}

#define readValue readProperty
#include "doubao_input_guard.h"
#undef readValue

static BOOL exclusiveBus(AudioDeviceID target) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyTranslatePIDToProcessObject,
                                     kAudioObjectPropertyScopeGlobal, 0};
  AudioObjectID process = 0;
  UInt32 bytes = sizeof(process);
  pid_t pid = getpid();
  return !AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, sizeof(pid), &pid,
                                     &bytes, &process) && process && checkInputRoutes(target, process);
}

#include "omniav_test_return.h"

static BOOL testTone(AudioDeviceID target, int polarity, void *lib, void *player) {
  // Fourth round deliberately sends the return frequency through the test input.
  BOOL positiveControl = polarity == 2;
  if (!exclusiveBus(target)) return NO;
  AudioStreamBasicDescription fmt = {48000, kAudioFormatLinearPCM,
    kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked, 4, 1, 4, 2, 16, 0};
  AudioQueueRef output = NULL;
  if (AudioQueueNewOutput(&fmt, finishedTone, NULL, NULL, NULL, 0, &output)) return NO;
  @try {
    CFStringRef uid = (__bridge CFStringRef)targetUID;
    if (AudioQueueSetProperty(output, kAudioQueueProperty_CurrentDevice, &uid, sizeof(uid))) return NO;
    AudioQueueBufferRef buf;
    if (AudioQueueAllocateBuffer(output, 24000 * 4, &buf)) return NO;
    int16_t *pcm = buf->mAudioData;
    for (int i = 0; i < 24000; ++i) {
      pcm[2*i] = polarity ? lrint(6000 * sin(2 * M_PI * i / (positiveControl ? 24 : 48))) : 0;
      pcm[2*i+1] = (positiveControl ? 1 : polarity) * pcm[2*i];
    }
    buf->mAudioDataByteSize = 24000 * 4;
    if (AudioQueueEnqueueBuffer(output, buf, 0, NULL)) return NO;
    atomic_store(&returnBuffers, 0);
    atomic_store(&toneBuffers, 0);
    atomic_store(&totalBuffers, 0);
    permittedOutput = output;
    if (!exclusiveBus(target) || AudioQueueStart(output, NULL)) return NO;
    if (duplex && !positiveControl && !testReturn(lib, player, target, polarity)) return NO;
    for (int i = 0; i < (duplex && !positiveControl ? 2 : 7); ++i) {
      usleep(100000);
      if (!exclusiveBus(target)) return NO;
    }
    unsigned hits = atomic_load(&toneBuffers), total = atomic_load(&totalBuffers);
    unsigned returns = atomic_load(&returnBuffers);
    printf("input=%d tone_buffers=%u total=%u return_frequency=%u\n", polarity, hits, total, returns);
    if (positiveControl) return returns >= 5 && !hits;
    if (duplex && returns) return NO;
    return total > 5 && (polarity ? hits >= 5 : hits == 0);
  } @finally {
    permittedOutput = NULL;
    AudioQueueDispose(output, true);
  }
}
