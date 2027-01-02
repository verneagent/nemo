// Local startup diagnostics for the single OmniAV build pinned by the caller.
// Keep callbacks native through SDK teardown. Never print raw library logs.
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace {
std::atomic<unsigned> flags{0}, stages{0}, phases{0};
int echo;
struct Logger {
  void (*write)(int, const char *, const char *);
};
void observe(int, const char *, const char *message) {
  if (!message) return;
  // Startup debugging: echo library log lines about the start path and
  // failures to stderr when the host enables it.
  if (echo && (std::strstr(message, "tart") || std::strstr(message, "ink") ||
               std::strstr(message, "ipeline") || std::strstr(message, "ecord") ||
               std::strstr(message, "layer") || std::strstr(message, "rror") ||
               std::strstr(message, "ail")))
    std::fprintf(stderr, "[alog] %s\n", message);
  if (std::strstr(message, "startSession")) stages |= 1;
  if (std::strstr(message, "onSessionStarted")) stages |= 2;
  if (std::strstr(message, "playback_render")) stages |= 4;
  if (std::strstr(message, "mmt_app_id is required")) flags |= 1;
  if (std::strstr(message, "appInfo is nullptr")) flags |= 2;
  if (std::strstr(message, "createTransport with config")) flags |= 4;
  if (std::strstr(message, "obtain transport, create failed")) flags |= 8;
  // Startup path markers mirroring the real saman log, so a stalled replay
  // reports which stage never fired. Substring overlap is intentional.
  if (std::strstr(message, "_start]")) phases |= 1;
  if (std::strstr(message, "startRecord")) phases |= 2;
  if (std::strstr(message, "_createTransport")) phases |= 4;
  if (std::strstr(message, "obtainTransport")) phases |= 8;
  if (std::strstr(message, "_startLink")) phases |= 16;
  if (std::strstr(message, "_buildPipelines")) phases |= 32;
  if (std::strstr(message, "_startSession")) phases |= 64;
  if (std::strstr(message, "makeStartSessionMessage")) phases |= 128;
  if (std::strstr(message, "onConnectionStateChanged")) phases |= 256;
  if (std::strstr(message, "_handleConnected")) phases |= 512;
}
}

extern "C" void install_logger(void (*install)(Logger *, void (*)(Logger *))) {
  // This build deletes the wrapper after invoking its cleanup callback.
  install(new Logger{observe}, [](Logger *) {});
}

extern "C" unsigned session_stages() { return stages.load(); }
extern "C" unsigned startup_flags() { return flags.load(); }
extern "C" unsigned session_phases() { return phases.load(); }
extern "C" void set_echo(int on) { echo = on; }

// Standalone, network-denied host fixture. Only supply synthetic strings;
// no account, policy, environment or clock callbacks.
namespace {
using Getter = void (*)(std::string *);
struct Host {
  Getter app, name, channel, version;
  void (*reserved1[2])();
  Getter device, os, model;
  void (*reserved2[7])();
};
std::atomic<unsigned> requested{0};
unsigned enabled;
// OMNIAV_APPINFO_<FIELD> overrides the synthetic string, so the networked
// replay host can feed the real device identity without a second fixture.
// Slot 0 (app) is IAppInfoInjection::getAppId: normalizeMmtInitConfig parses
// it as a base-10 int into the connect config's aid, so it must carry the
// numeric quic app id, not the app name.
// Captureless lambdas rather than a template: Apple clang rejects a string
// literal as an explicit argument for a `const char *` NTTP on every standard.
void fill(unsigned bit, const char *env, std::string *out) {
  requested |= bit;
  if (!(enabled & bit)) return;
  const char *value = std::getenv(env);
  *out = value && *value ? value : "offline-test";
}
}

extern "C" void install_fixture(void (*install)(Host *, void (*)(Host *)), unsigned mask) {
  auto host = new Host{};
  enabled = mask;
  host->app = [](std::string *out) { fill(1, "OMNIAV_APPINFO_APP", out); };
  host->name = [](std::string *out) { fill(2, "OMNIAV_APPINFO_NAME", out); };
  host->channel = [](std::string *out) { fill(4, "OMNIAV_APPINFO_CHANNEL", out); };
  host->version = [](std::string *out) { fill(8, "OMNIAV_APPINFO_VERSION", out); };
  host->device = [](std::string *out) { fill(16, "OMNIAV_APPINFO_DEVICE", out); };
  host->os = [](std::string *out) { fill(32, "OMNIAV_APPINFO_OS", out); };
  host->model = [](std::string *out) { fill(64, "OMNIAV_APPINFO_MODEL", out); };
  install(host, [](Host *) {});
}

extern "C" unsigned requested_fields() { return requested.load(); }

// Settings injection: the real app hands the AV SDK one JSON document —
// its config service's "flow_av_sdk_mechanism_config" — through
// ISettingsInjection (main.js: settings:{flow_av_sdk_mechanism_config:t}).
// The native wrapper calls five typed getters through a struct of function
// pointers (disassembly: ldr [impl]; br), and the string getter receives
// (key, fallback, std::string* out). The host answers only that getter, with
// the document from OMNIAV_MECHANISM_CONFIG; every other key falls back.
namespace {
struct Settings {
  int (*get_int)(const char *, int);
  long long (*get_ll)(const char *, long long);
  double (*get_double)(const char *, double);
  bool (*get_bool)(const char *, bool);
  void (*get_string)(const char *, const char *, std::string *);
};
}  // namespace

extern "C" void install_settings(void (*install)(Settings *, void (*)(Settings *))) {
  auto settings = new Settings{};
  settings->get_int = [](const char *, int fallback) { return fallback; };
  settings->get_ll = [](const char *, long long fallback) { return fallback; };
  settings->get_double = [](const char *, double fallback) { return fallback; };
  settings->get_bool = [](const char *, bool fallback) { return fallback; };
  settings->get_string = [](const char *key, const char *fallback, std::string *out) {
    if (std::strcmp(key, "flow_av_sdk_mechanism_config") != 0) {
      *out = fallback;
      return;
    }
    const char *value = std::getenv("OMNIAV_MECHANISM_CONFIG");
    *out = value && *value ? value : fallback;
    if (echo) std::fprintf(stderr, "[settings] %s -> %zu bytes\n", key, out->size());
  };
  install(settings, [](Settings *) {});
}
