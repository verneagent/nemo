// Standalone offline test host only. No desktop session or account.
#import "doubao_probe_routes.h"
#import <CommonCrypto/CommonDigest.h>
#include <dlfcn.h>

extern NSString *targetUID;
extern atomic_uint bound, started, queueRequests;
extern BOOL control, denyStarts;
#include "omniav_test_tone.h"
#include "omniav_test_pipe.h"

// ABI restricted to the pinned build. --startup-bindings requests offline
// startup only and forbids queue starts. Compare underlying objects, not wrappers.
static BOOL sameObject(void *a, void *b) {
  if (!a || !b) return NO;
  void *left, *right;
  memcpy(&left, a, sizeof(left));
  memcpy(&right, b, sizeof(right));
  return left && left == right;
}

static atomic_int statusCode;
static void onStatus(void *context, int code, void *description) {
  if (code) atomic_store(&statusCode, code);
}

static BOOL testSession(void *lib, void *engine, void *external, AudioDeviceID target, BOOL bind, BOOL bindPlayer, int polarity) {
  void *(*enginePlayer)(void *) = dlsym(lib, "omni_av_pc_audio_engine_get_player");
  int (*attachPlayer)(void *, void *) = dlsym(lib, "omni_media_session_register_audio_player");
  void *(*getPlayer)(void *) = dlsym(lib, "omni_media_session_get_audio_player");
  void (*releasePlayer)(void *) = dlsym(lib, "omni_av_audio_player_destroy");
  if (!enginePlayer || !attachPlayer || !getPlayer || !releasePlayer) return NO;
  void *(*createSDK)(const char *) = dlsym(lib, "omni_av_sdk_create");
  void (*destroySDK)(void *) = dlsym(lib, "omni_av_sdk_destroy");
  void *(*media)(void *) = dlsym(lib, "omni_av_sdk_get_media_service");
  void (*fromString)(void **, const char *) = dlsym(lib, "CharList_from_c");
  void (*freeString)(void *, int) = dlsym(lib, "CharList_free");
  void *(*create)(void *, void *) = dlsym(lib, "omni_media_service_create_session");
  void (*removeSession)(void *, void *) = dlsym(lib, "omni_media_service_remove_session");
  int (*state)(void *) = dlsym(lib, "omni_media_session_state");
  int (*attach)(void *, void *) = dlsym(lib, "omni_media_session_register_audio_recorder");
  void *(*get)(void *) = dlsym(lib, "omni_media_session_get_audio_recorder");
  void (*release)(void *) = dlsym(lib, "omni_av_audio_recorder_destroy");
  int (*start)(void *) = dlsym(lib, "omni_av_audio_recorder_start");
  int (*stop)(void *) = dlsym(lib, "omni_av_audio_recorder_stop");
  if (!createSDK || !destroySDK || !media || !fromString || !freeString || !create ||
      !removeSession || !state || !attach || !get || !release || !start || !stop) return NO;
  void *sdk = createSDK("nemo-offline");
  if (!sdk) return NO;
  void *service = media(sdk), *config = NULL, *session = NULL, *recorder = NULL;
  void *player = NULL, *current = NULL;
  @try {
    if (!service) return NO;
    fromString(&config, "{\"session_type\":2,\"biz_id\":\"voice_call\",\"stream_app\":\"doubao\","
                "\"audio_config\":{\"type\":4,\"codec_type\":1,"
                "\"record_format\":{\"sample_rate\":16000,\"channel\":1,\"bit\":16,\"per_frame_ms\":20},"
                "\"play_format\":{\"sample_rate\":24000,\"channel\":1,\"bit\":16,\"per_frame_ms\":10}}}");
    if (!config) return NO;
    session = create(service, config);
    if (!session || state(session) != 0) return NO;
    player = enginePlayer(engine);
    if (!player || (bindPlayer && attachPlayer(session, player))) return NO;
    if (bind && attach(session, external)) return NO;
    for (int i = 0; i < 50; i++) {
      if (current) releasePlayer(current);
      if (recorder) release(recorder);
      current = getPlayer(session);
      recorder = get(session);
      if (sameObject(current, player) == bindPlayer && sameObject(recorder, external) == bind) break;
      usleep(10000);
    }
    BOOL attached = sameObject(recorder, external);
    printf("registered=%d same_recorder=%d same_player=%d session_state=%d\n",
           bind, attached, sameObject(current, player), state(session));
    if (sameObject(current, player) != bindPlayer || attached != bind || state(session)) return NO;
    if (testPipe >= 0) return testPipeExchange(lib, session, current) && !state(session);
    if (denyStarts) {
      int (*configure)(void *, void *) = dlsym(lib, "omni_media_session_set_start_config");
      int (*begin)(void *) = dlsym(lib, "omni_media_session_start");
      int (*end)(void *, void *) = dlsym(lib, "omni_media_session_stop");
      void *(*observer)(void *, void (*)(void *, int, void *), void *, void *, void *, const char *) =
        dlsym(lib, "omni_media_session_observer_create");
      int (*add)(void *, void *) = dlsym(lib, "omni_media_session_add_observer");
      int (*remove)(void *, void *) = dlsym(lib, "omni_media_session_remove_observer");
      void (*destroy)(void *) = dlsym(lib, "omni_media_session_observer_destroy");
      if (!configure || !begin || !end || !observer || !add || !remove || !destroy) return NO;
      void *args = NULL;
      fromString(&args, "{}");
      if (!args) return NO;
      atomic_store(&statusCode, 0);
      void *listener = observer(NULL, onStatus, NULL, NULL, NULL, "offline-binding");
      BOOL subscribed = listener && !add(session, listener);
      BOOL requested = NO;
      @try {
        if (!subscribed || configure(session, args)) return NO;
        unsigned baseline = atomic_load(&bound);
        if (begin(session)) return NO;
        requested = YES;
        for (int n = 0; n < 150 && !atomic_load(&statusCode); ++n) usleep(20000);
        // Session failure and media teardown may run after the first callback.
        usleep(500000);
        void *afterRec = get(session), *afterPlayer = getPlayer(session);
        BOOL keptRec = sameObject(afterRec, external), keptPlayer = sameObject(afterPlayer, player);
        unsigned added = atomic_load(&bound) - baseline;
        printf("offline status=%d kept_rec=%d kept_player=%d new_inputs=%u starts=%u rejected=%u\n",
               atomic_load(&statusCode), keptRec, keptPlayer, added, atomic_load(&started), atomic_load(&rejectedStarts));
        if (afterRec) release(afterRec);
        if (afterPlayer) releasePlayer(afterPlayer);
        return atomic_load(&statusCode) == 3 && !atomic_load(&started) && !state(session) &&
               !atomic_load(&rejectedStarts) && keptRec == bind && keptPlayer == bindPlayer && !added;
      } @finally {
        if (requested) { end(session, args); usleep(300000); }
        if (subscribed) remove(session, listener);
        if (listener) destroy(listener);
        freeString(args, 1);
      }
    }
    if (!bind) return YES;
    if (start(recorder)) return NO;
    usleep(350000);
    BOOL ok = routes(target, YES) && (!measureTone || testTone(target, polarity, lib, current));
    return stop(recorder) == 0 && ok && state(session) == 0;
  } @finally {
    if (recorder) release(recorder);
    if (current) releasePlayer(current);
    if (session) removeSession(service, session);
    // Allow asynchronous removal to settle before releasing the SDK.
    // This is a test grace period, not an acknowledgement from the library.
    if (session && testPipe >= 0) usleep(250000);
    if (player) releasePlayer(player);
    if (config) freeString(config, 1);
    destroySDK(sdk);
  }
}

int main(int argc, char **argv) {
 @autoreleasepool {
  control = argc == 2 && !strcmp(argv[1], "--control");
  duplex = argc == 2 && !strcmp(argv[1], "--duplex");
  measureTone = duplex || (argc == 2 && !strcmp(argv[1], "--tone"));
  expectSilence = argc == 2 && !strcmp(argv[1], "--webrtc-control");
  if (expectSilence || (argc == 2 && !strcmp(argv[1], "--webrtc"))) {
    testPipe = dup(STDOUT_FILENO);
    if (testPipe < 0 || dup2(STDERR_FILENO, STDOUT_FILENO) < 0) return 64;
  }
  denyStarts = testPipe >= 0 || (argc == 2 && !strcmp(argv[1], "--startup-bindings"));
  BOOL session = denyStarts || (argc == 2 && !strcmp(argv[1], "--session"));
  BOOL skip = argc == 2 && !strcmp(argv[1], "--no-register");
  if (argc != 1 && !control && !measureTone && !session && !skip) return 64;
  setbuf(stdout, NULL);
  NSString *path = @"/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/Frameworks/Doubao Browser Framework.framework/Versions/Current/Libraries/libomni_av_c.dylib";
  NSData *data = [NSData dataWithContentsOfFile:path];
  if (!data || data.length > UINT32_MAX) return 1;
  unsigned char digest[CC_SHA256_DIGEST_LENGTH];
  CC_SHA256(data.bytes, (CC_LONG)data.length, digest);
  NSMutableString *hex = [NSMutableString string];
  for (unsigned i = 0; i < sizeof(digest); i++) [hex appendFormat:@"%02x", digest[i]];
  if (![hex isEqual:@"2ca6c754ae711b7b5de34fae9903038caf6340aba1eadd87432ffa2feb5ce01e"]) {
    fprintf(stderr, "Unsupported OmniAV build\n");
    return 1;
  }
  AudioDeviceID original = defaultInput(), target = 0;
  if (!original) return 2;
  if (testPipe < 0) {
    target = blackhole();
    if (!target || target == original) return 2;
    UInt32 busy = 1;
    if ((denyStarts || measureTone) && (!readProperty(target, kAudioDevicePropertyDeviceIsRunningSomewhere,
                                      &busy, sizeof(busy)) || busy || !checkInputRoutes(target, 0))) return 2;
    targetUID = deviceString(target, kAudioDevicePropertyDeviceUID);
    if (!targetUID.length) return 2;
  }
  void *lib = dlopen(path.fileSystemRepresentation, RTLD_NOW | RTLD_LOCAL);
  if (!lib) { fprintf(stderr, "%s\n", dlerror()); return 3; }
  void *(*create)(const char *) = dlsym(lib, "omni_av_pc_audio_engine_create_from_json");
  int (*initialize)(void *) = dlsym(lib, "omni_av_pc_audio_engine_initialize");
  void (*destroy)(void *) = dlsym(lib, "omni_av_pc_audio_engine_destroy");
  void *(*getRecorder)(void *) = dlsym(lib, "omni_av_pc_audio_engine_get_recorder");
  int (*start)(void *) = dlsym(lib, "omni_av_audio_recorder_start");
  int (*stop)(void *) = dlsym(lib, "omni_av_audio_recorder_stop");
  void (*release)(void *) = dlsym(lib, "omni_av_audio_recorder_destroy");
  if (!create || !initialize || !destroy || !getRecorder || !start || !stop || !release) return 3;
  printf("original=%s\n", deviceString(original, kAudioObjectPropertyName).UTF8String);
  const int polarities[] = {0, -1, 1, 2};
  for (int i = 1; i <= ((skip || testPipe >= 0) ? 1 : duplex ? 4 : 3); i++) {
    unsigned before = atomic_load(&bound), previous = atomic_load(&started);
    void *engine = create("{}");
    if (!engine) return 4;
    BOOL ok = NO;
    void *recorder = NULL;
    @try {
      // Pipe mode uses the engine objects without opening device queues.
      if (testPipe < 0 && initialize(engine)) return 4;
      if ((testPipe < 0 && atomic_load(&bound) <= before) || defaultInput() != original) {
        fprintf(stderr, "No verified input after initialization\n");
        return 5;
      }
      recorder = getRecorder(engine);
      if (!recorder) return 6;
      if (session || skip || measureTone) {
        BOOL registerRecorder = !skip && !(denyStarts && i == 3);
        BOOL registerPlayer = !(denyStarts && i == 2);
        ok = testSession(lib, engine, recorder, target, registerRecorder, registerPlayer, polarities[i-1]);
        ok = ok && ((skip || denyStarts) ? atomic_load(&started) == previous : atomic_load(&started) > previous);
      } else {
        if (start(recorder)) return 6;
        usleep(350000);
        ok = routes(target, YES) && atomic_load(&started) > previous && defaultInput() == original;
        if (stop(recorder)) ok = NO;
      }
    } @finally {
      if (recorder) release(recorder);
      destroy(engine);
    }
    if (testPipe >= 0) {
      printf("queue_requests=%u rejected_starts=%u\n", atomic_load(&queueRequests), atomic_load(&rejectedStarts));
      ok = ok && !atomic_load(&queueRequests) && !atomic_load(&rejectedStarts);
    }
    printf("round=%d bound=%u started=%u verified=%d default_unchanged=%d\n",
           i, atomic_load(&bound), atomic_load(&started), ok, defaultInput() == original);
    if (!ok || defaultInput() != original) return 7;
  }
  return 0;
 }
}
