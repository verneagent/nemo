// Exercise the actual ownership and cleanup logic without a real call or microphone.
#import <Foundation/Foundation.h>
typedef unsigned AudioDeviceID;
static unsigned input, active, calls, closes;
static BOOL stopping, dial, stuck, userChanged;
static BOOL allowRoute(unsigned target, unsigned process) { return YES; }
static BOOL larkFollowsDefault(unsigned target, unsigned process) { return input != target; }
static BOOL (*checkInputRoutes)(unsigned, unsigned) = larkFollowsDefault;
static unsigned currentInput(void) { return input; }
static unsigned activeCall(void) { return active; }
static unsigned selectCall(void) { return active; }
static BOOL setInput(unsigned device) { input = device; return YES; }
static void closeCall(void) { closes++; if (!stuck) active = 0; }
static BOOL timedOut, tapped;
static void reportVerification(void) { timedOut = YES; }
static BOOL acknowledgedOnly(id button) { calls++; return YES; }
static BOOL pointerClick(id button) { calls++; active = dial; return dial; }
static BOOL (*clickPhone)(id) = pointerClick;
static int failCall(const char *cause) { return 2; }
static int runTap(unsigned (*source)(void)) {
  tapped = YES;
  assert(source() && input == 2);
  if (userChanged) input = 3;
  return 0;
}
#define usleep(x) ((void)0)
#include "../scripts/doubao_call.h"

int main(int argc, char **argv) {
  input = 1;
  if (argc == 2 && !strcmp(argv[1], "--route")) {
    dial = YES;
    assert(managedCall(2, nil) == 2 && !calls && !tapped && input == 1);
    return 0;
  }
  checkInputRoutes = allowRoute;
  if (argc == 2 && !strcmp(argv[1], "--no-guard")) {
    dial = YES;
    assert(managedCall(2, nil) == 0 && calls && tapped && input == 1);
    return 0;
  }
  if (argc == 2 && !strcmp(argv[1], "--stuck")) {
    probeOnly = dial = stuck = YES;
    assert(managedCall(2, nil) == 2 && active && input == 2 && !tapped);
    return 0;
  }
  if (argc == 2) {
    clickPhone = acknowledgedOnly;
    dial = YES;
    assert(managedCall(2, nil) == 2 && timedOut && input == 1 && calls == 1);
    return 0;
  }
  active = 1;
  assert(managedCall(2, nil) == 2 && !calls && !closes && input == 1);
  active = 0;
  assert(managedCall(2, nil) == 2 && calls == 1 && !closes && input == 1);
  dial = YES;
  probeOnly = YES;
  assert(managedCall(2, nil) == 0 && !tapped && !active && input == 1);
  probeOnly = NO;
  assert(managedCall(2, nil) == 0 && !active && input == 1);
  assert(tapped);
  userChanged = YES;
  assert(managedCall(2, nil) == 0 && !active && input == 3);
  userChanged = NO;
  stuck = YES;
  assert(managedCall(2, nil) == 0 && active && input == 2);
}
