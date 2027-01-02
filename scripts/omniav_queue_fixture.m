#import <Foundation/Foundation.h>
#import <AudioToolbox/AudioToolbox.h>
#include <stdatomic.h>

NSString *targetUID;
atomic_uint bound, queueRequests;
BOOL control, measureTone, denyStarts;
atomic_uint toneBuffers, totalBuffers, returnBuffers;
// One input queue at a time in this fixture. Forward each buffer unchanged.
static AudioQueueInputCallback forwardInput;
static _Atomic(AudioQueueRef) inputQueue;
// Goertzel detection on mono 16 kHz buffers, retaining no samples.
static BOOL hasTone(const int16_t *pcm, unsigned n, double coeff) {
  double a = 0, b = 0;
  for (unsigned i = 0; i < n; i++) {
    double next = pcm[i] + coeff * a - b;
    b = a;
    a = next;
  }
  return a*a + b*b - coeff*a*b > 250.0 * 250 * n * n;
}

static void observeTone(void *ctx, AudioQueueRef q, AudioQueueBufferRef buf,
                        const AudioTimeStamp *ts, UInt32 count, const AudioStreamPacketDescription *packets) {
  const int16_t *pcm = buf->mAudioData;
  unsigned n = buf->mAudioDataByteSize / sizeof(*pcm);
  if (n >= 32) {
    atomic_fetch_add(&totalBuffers, 1);
    if (hasTone(pcm, n, 2*cos(2*M_PI/16))) atomic_fetch_add(&toneBuffers, 1);
    if (hasTone(pcm, n, 2*cos(2*M_PI/8))) atomic_fetch_add(&returnBuffers, 1);
  }
  forwardInput(ctx, q, buf, ts, count, packets);
}
static BOOL matches(AudioQueueRef queue) {
  CFStringRef actual = NULL;
  UInt32 size = sizeof(actual);
  OSStatus err = AudioQueueGetProperty(queue, kAudioQueueProperty_CurrentDevice, &actual, &size);
  return !err && [CFBridgingRelease(actual) isEqual:targetUID];
}

// Link this adapter into the test executable itself. Only queues created in
// this process can reach it. Reject the queue if the device cannot be pinned.
static OSStatus newInput(const AudioStreamBasicDescription *fmt, AudioQueueInputCallback cb,
                         void *ctx, CFRunLoopRef loop, CFStringRef mode, UInt32 flags,
                         AudioQueueRef *out) {
  atomic_fetch_add(&queueRequests, 1);
  if (!targetUID) return paramErr;
  if (measureTone) {
    if (!cb || fmt->mFormatID != kAudioFormatLinearPCM || fmt->mSampleRate != 16000 ||
        fmt->mChannelsPerFrame != 1 || fmt->mBytesPerFrame != 2 || fmt->mBitsPerChannel != 16 ||
        !(fmt->mFormatFlags & kAudioFormatFlagIsSignedInteger)) return paramErr;
    forwardInput = cb;
    cb = observeTone;
  }
  OSStatus err = AudioQueueNewInput(fmt, cb, ctx, loop, mode, flags, out);
  if (err) return err;
  inputQueue = *out;
  if (control) {
    printf("control: unbound queue matches BlackHole=%d\n", matches(*out));
    return noErr;
  }
  CFStringRef uid = (__bridge CFStringRef)targetUID;
  err = AudioQueueSetProperty(*out, kAudioQueueProperty_CurrentDevice, &uid, sizeof(uid));
  if (err || !matches(*out)) {
    AudioQueueDispose(*out, true);
    *out = NULL;
    return err ?: paramErr;
  }
  atomic_fetch_add(&bound, 1);
  printf("bound input rate=%.0f channels=%u\n", fmt->mSampleRate, fmt->mChannelsPerFrame);
  return noErr;
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { __typeof__(&AudioQueueNewInput) adapter, original; } queueAdapter =
  {newInput, AudioQueueNewInput};

// The optional output queue must also target BlackHole. Reject any unverified queue.
atomic_uint started, rejectedStarts;
_Atomic(AudioQueueRef) permittedOutput;
static OSStatus startVerified(AudioQueueRef queue, const AudioTimeStamp *time) {
  if (denyStarts || control || !targetUID || (queue != inputQueue && queue != permittedOutput) || !matches(queue)) {
    atomic_fetch_add(&rejectedStarts, 1);
    return paramErr;
  }
  OSStatus err = AudioQueueStart(queue, time);
  if (!err && queue == inputQueue) atomic_fetch_add(&started, 1);
  return err;
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { __typeof__(&AudioQueueStart) adapter, original; } startAdapter =
  {startVerified, AudioQueueStart};

// The pipe-only host never assigns a device UID. Reject even queue creation.
static OSStatus newOutput(const AudioStreamBasicDescription *fmt, AudioQueueOutputCallback cb,
                          void *ctx, CFRunLoopRef loop, CFStringRef mode, UInt32 flags,
                          AudioQueueRef *out) {
  atomic_fetch_add(&queueRequests, 1);
  if (!targetUID) return paramErr;
  return AudioQueueNewOutput(fmt, cb, ctx, loop, mode, flags, out);
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { __typeof__(&AudioQueueNewOutput) adapter, original; } outputAdapter =
  {newOutput, AudioQueueNewOutput};
