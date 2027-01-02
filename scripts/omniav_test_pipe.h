// Offline fixture only. Return a local 2 kHz marker when a 1 kHz packet arrives.
// The SDK session is never started. This cannot serve as a live voice backend.
static BOOL expectSilence;
static int testPipe = -1;
enum { MaxPackets = 250 };
static int16_t upstream[MaxPackets][320], downstream[2*MaxPackets][240];
static TestFrame sent[MaxPackets], replies[2*MaxPackets];
static atomic_uint delivered, errors;

static void pipePlayback(void *ctx, const TestFrame *frame) {
  unsigned index = atomic_fetch_add(&delivered, 1);
  if (index >= 2*MaxPackets || !frame || frame->size != 480 || !frame->data ||
      memcmp(frame->data, downstream[index], 480)) {
    atomic_fetch_add(&errors, 1);
    return;
  }
  // Synthetic cut at 720 ms, 200 ms of stale audio, then a new reply and one late packet.
  struct { uint32_t turn; float pcm[240]; } packet;
  if (index == 72) {
    memset(&packet, 0, sizeof(packet));
    packet.turn = 0x80000001u;
    if (write(testPipe, &packet, sizeof(packet)) != sizeof(packet)) atomic_fetch_add(&errors, 1);
  }
  packet.turn = (index < 92 || index == 100 || index == 101) ? 1 : 2;
  for (int i=0; i<240; ++i) packet.pcm[i] = ((int16_t *)frame->data)[i] / 32768.f;
  if (write(testPipe, &packet, sizeof(packet)) != sizeof(packet)) atomic_fetch_add(&errors, 1);
}

static BOOL testPipeExchange(void *lib, void *session, void *player) {
  void *(*create)(void *, void (*)(void *, const TestFrame *), void *, void *, void *,
                  void *, void *, void *, const char *) = dlsym(lib, "omni_av_audio_player_observer_create_v2");
  void (*destroy)(void *) = dlsym(lib, "omni_av_audio_player_observer_destroy");
  int (*add)(void *, void *) = dlsym(lib, "omni_av_audio_player_add_observer");
  int (*remove)(void *, void *) = dlsym(lib, "omni_av_audio_player_remove_observer");
  int (*play)(void *, TestFrame *) = dlsym(lib, "omni_av_audio_player_play_frame");
  int (*sendFrame)(void *, TestFrame *) = dlsym(lib, "omni_media_session_send_audio_frame");
  if (!create || !destroy || !add || !remove || !play || !sendFrame) return NO;
  void *observer = create(NULL, pipePlayback, NULL, NULL, NULL, NULL, NULL, NULL, "local-test");
  if (!observer) return NO;
  if (add(player, observer)) { destroy(observer); return NO; }
  unsigned count = 0, hits = 0, controls = 0;
  @try {
    if (write(testPipe, "ready\n", 6) != 6) return NO;
    while (count < MaxPackets) {
      size_t bytes = fread(upstream[count], 1, 640, stdin);
      if (!bytes && feof(stdin)) break;
      if (bytes != 640) return NO;
      sent[count] = (TestFrame){upstream[count], 640, {0}};
      if (sendFrame(session, &sent[count])) return NO;
      double a = 0, b = 0, c = 0, d = 0;
      for (int j=0; j<320; j++) {
        c += upstream[count][j] * cos(2*M_PI*j/32);
        d += upstream[count][j] * sin(2*M_PI*j/32);
        a += upstream[count][j] * cos(2*M_PI*j/16);
        b += upstream[count][j] * sin(2*M_PI*j/16);
      }
      BOOL hit = hypot(a,b) > 500*320;
      controls += hypot(c,d) > 500*320;
      hits += hit;
      for (int k=0; k<2; k++) {
        unsigned index = 2*count+k;
        for (int j=0; j<240; j++)
          downstream[index][j] = hit ? lrint(6000*sin(2*M_PI*j/12)) : 0;
        replies[index] = (TestFrame){downstream[index], 480, {0}};
        if (play(player, &replies[index])) return NO;
      }
      count++;
    }
    for (int i=0; i<50 && atomic_load(&delivered)<2*count; i++) usleep(10000);
    printf("WebRTC sent=%u tone=%u control=%u callbacks=%u errors=%u\n", count, hits, controls,
           atomic_load(&delivered), atomic_load(&errors));
    return count >= 40 && count < MaxPackets && controls > 10 &&
           (expectSilence ? hits == 0 && controls > count/2 : hits > 10 && hits + 10 < count) &&
           atomic_load(&delivered) == 2*count && !atomic_load(&errors) && !atomic_load(&rejectedStarts);
  } @finally {
    remove(player, observer);
    destroy(observer);
  }
}
