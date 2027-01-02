// Only for the pinned local SDK. Feed marked PCM directly to the session's
// player, without calling player.start or opening a physical output.
typedef struct {
  void *data;
  int size;
  uint8_t reserved[44];
} TestFrame;

enum { FrameCount = 40, Samples = 240 };
static TestFrame packets[FrameCount];
static int16_t samples[FrameCount][Samples];
static atomic_uint callbacks, mismatches, overlap;
extern atomic_uint rejectedStarts;
extern _Atomic(AudioQueueRef) permittedOutput;
static BOOL duplex;

static void onPlayback(void *context, const TestFrame *frame) {
  unsigned i = atomic_fetch_add(&callbacks, 1);
  if (i >= FrameCount || !frame || !frame->data || frame->size != sizeof(samples[0]) ||
      memcmp(frame->data, samples[i], sizeof(samples[i]))) atomic_fetch_add(&mismatches, 1);
  if (atomic_load(&toneBuffers) && atomic_load(&toneBuffers) < 20) atomic_fetch_add(&overlap, 1);
}

static BOOL testReturn(void *lib, void *player, AudioDeviceID target, int polarity) {
  void *(*create)(void *, void (*)(void *, const TestFrame *), void *, void *, void *,
                  void *, void *, void *, const char *) = dlsym(lib, "omni_av_audio_player_observer_create_v2");
  void (*destroy)(void *) = dlsym(lib, "omni_av_audio_player_observer_destroy");
  int (*add)(void *, void *) = dlsym(lib, "omni_av_audio_player_add_observer");
  int (*remove)(void *, void *) = dlsym(lib, "omni_av_audio_player_remove_observer");
  int (*play)(void *, TestFrame *) = dlsym(lib, "omni_av_audio_player_play_frame");
  if (!create || !destroy || !add || !remove || !play) return NO;
  atomic_store(&callbacks, 0);
  atomic_store(&mismatches, 0);
  atomic_store(&overlap, 0);
  for (int i = 0; i < FrameCount; i++) {
    for (int j = 0; j < Samples; j++)
      samples[i][j] = lrint((3000 + 20*i) * sin(2*M_PI*j/12)); // 2 kHz at 24 kHz
    packets[i] = (TestFrame){samples[i], sizeof(samples[i]), {0}};
  }
  void *observer = create(NULL, onPlayback, NULL, NULL, NULL, NULL, NULL, NULL, "nemo-local");
  if (!observer) return NO;
  if (add(player, observer)) { destroy(observer); return NO; }
  BOOL ok = YES;
  for (int i = 0; i < FrameCount; i++) {
    if ((i % 5 == 0 && !exclusiveBus(target)) || play(player, &packets[i])) {
      ok = NO;
      break;
    }
    usleep(10000);
  }
  usleep(150000);
  if (remove(player, observer)) ok = NO;
  destroy(observer);
  printf("callbacks=%u mismatches=%u during_tone=%u denied_starts=%u\n",
         atomic_load(&callbacks), atomic_load(&mismatches), atomic_load(&overlap), atomic_load(&rejectedStarts));
  return ok && atomic_load(&callbacks) == FrameCount && !atomic_load(&mismatches) &&
         (!polarity || atomic_load(&overlap)) && !atomic_load(&rejectedStarts);
}
