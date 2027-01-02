#import "doubao_probe_routes.h"

// Discard all samples. Only test that the private queue delivers buffers.
static atomic_uint buffers;
static void discard(void *ctx, AudioQueueRef queue, AudioQueueBufferRef buffer,
                    const AudioTimeStamp *time, UInt32 count, const AudioStreamPacketDescription *packets) {
  if (buffer->mAudioDataByteSize) atomic_fetch_add(&buffers, 1);
}

static int testQueue(AudioDeviceID original, BOOL mono) {
  AudioDeviceID target = blackhole();
  if (!target || !original || target == original) {
    fprintf(stderr, "Need a unique BlackHole 2ch and a distinct default input\n");
    return 2;
  }
  NSString *uid = deviceString(target, kAudioDevicePropertyDeviceUID);
  if (!uid.length) return 2;
  UInt32 rate = mono ? 16000 : 48000, channels = mono ? 1 : 2;
  UInt32 frameBytes = channels * sizeof(int16_t);
  AudioStreamBasicDescription fmt = {rate, kAudioFormatLinearPCM,
    kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
    frameBytes, 1, frameBytes, channels, 16, 0};
  printf("PCM16 rate=%u channels=%u frame_ms=20\n", rate, channels);
  AudioQueueRef queue = NULL;
  OSStatus err = AudioQueueNewInput(&fmt, discard, NULL, NULL, NULL, 0, &queue);
  if (err) {
    fprintf(stderr, "AudioQueueNewInput: %d\n", err);
    return 3;
  }
  int result = 4;
  @try {
    CFStringRef selected = (__bridge CFStringRef)uid;
    err = AudioQueueSetProperty(queue, kAudioQueueProperty_CurrentDevice, &selected, sizeof(selected));
    if (err) return result;
    CFStringRef actual = NULL;
    UInt32 size = sizeof(actual);
    err = AudioQueueGetProperty(queue, kAudioQueueProperty_CurrentDevice, &actual, &size);
    if (err || ![CFBridgingRelease(actual) isEqual:uid] || defaultInput() != original) return result;
    for (int i = 0; i < 20; ++i) {
      AudioQueueBufferRef buffer;
      err = AudioQueueAllocateBuffer(queue, rate / 50 * frameBytes, &buffer);
      if (err) return result;
      err = AudioQueueEnqueueBuffer(queue, buffer, 0, NULL);
      if (err) return result;
    }
    err = AudioQueueStart(queue, NULL);
    if (err) return result;
    usleep(200000);
    BOOL matched = routes(target, NO);
    unsigned received = atomic_load(&buffers);
    printf("BlackHole queue buffers=%u route_verified=%d\n", received, matched);
    if (matched && received && defaultInput() == original) result = 0;
  } @finally {
    AudioQueueDispose(queue, true);
    if (err) fprintf(stderr, "Queue error %d\n", err);
  }
  return result;
}

int main(int argc, char **argv) {
  @autoreleasepool {
    AudioDeviceID original = defaultInput();
    if (!original) return 1;
    printf("Default input: %s\n", (deviceString(original, kAudioObjectPropertyName) ?: @"unknown").UTF8String);
    if (argc == 1) { routes(0, NO); return 0; }
    if (argc == 2 && !strcmp(argv[1], "--watch")) {
      for (;;) {
        @autoreleasepool {
          printf("%s default=%s\n", NSDate.date.description.UTF8String,
                 (deviceString(defaultInput(), kAudioObjectPropertyName) ?: @"unknown").UTF8String);
          routes(0, YES);
          fflush(stdout);
        }
        sleep(1);
      }
    }
    BOOL mono = argc == 2 && !strcmp(argv[1], "--queue-mono");
    if (!mono && (argc != 2 || strcmp(argv[1], "--queue"))) {
      fprintf(stderr, "Usage: %s [--queue|--queue-mono|--watch]\n", argv[0]);
      return 2;
    }
    int result = testQueue(original, mono);
    BOOL stable = defaultInput() == original;
    printf("Default input unchanged: %s\n", stable ? "yes" : "no");
    return stable ? result : 5;
  }
}
