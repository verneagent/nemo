// Local startup diagnostics for the single OmniAV build pinned by the caller.
// Keep callbacks native through SDK teardown. Never print raw library logs.
#include <atomic>
#include <cstring>
#include <string>

namespace {
std::atomic<unsigned> flags{0}, stages{0};
struct Logger {
  void (*write)(int, const char *, const char *);
};
void observe(int, const char *, const char *message) {
  if (!message) return;
  if (std::strstr(message, "startSession")) stages |= 1;
  if (std::strstr(message, "onSessionStarted")) stages |= 2;
  if (std::strstr(message, "playback_render")) stages |= 4;
  if (std::strstr(message, "mmt_app_id is required")) flags |= 1;
  if (std::strstr(message, "appInfo is nullptr")) flags |= 2;
  if (std::strstr(message, "createTransport with config")) flags |= 4;
  if (std::strstr(message, "obtain transport, create failed")) flags |= 8;
}
}

extern "C" void install_logger(void (*install)(Logger *, void (*)(Logger *))) {
  // This build deletes the wrapper after invoking its cleanup callback.
  install(new Logger{observe}, [](Logger *) {});
}

extern "C" unsigned session_stages() { return stages.load(); }
extern "C" unsigned startup_flags() { return flags.load(); }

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
template<unsigned bit> void sample(std::string *out) {
  requested |= bit;
  if (enabled & bit) *out = "offline-test";
}
}

extern "C" void install_fixture(void (*install)(Host *, void (*)(Host *)), unsigned mask) {
  auto host = new Host{};
  enabled = mask;
  host->app = sample<1>;
  host->name = sample<2>;
  host->channel = sample<4>;
  host->version = sample<8>;
  host->device = sample<16>;
  host->os = sample<32>;
  host->model = sample<64>;
  install(host, [](Host *) {});
}

extern "C" unsigned requested_fields() { return requested.load(); }
