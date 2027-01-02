// macOS 14.2+. Emit only the active Doubao call helper's mono float PCM.
// Session mode owns the call and temporarily routes input. No global tap.
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#include <sys/file.h>
#import <CoreAudio/CoreAudio.h>
#import <CoreAudio/CATapDescription.h>
#import <CoreAudio/AudioHardwareTapping.h>
#include <libproc.h>
#include <fcntl.h>
#include <stdatomic.h>
#include <unistd.h>

static atomic_bool failed;
static volatile sig_atomic_t stopping;
static void finish(int sig) { stopping = 1; }

static BOOL readValue(AudioObjectID obj, UInt32 key, void *value, UInt32 bytes) {
  AudioObjectPropertyAddress addr = {key, kAudioObjectPropertyScopeGlobal, 0};
  UInt32 size = bytes;
  return !AudioObjectGetPropertyData(obj, &addr, 0, NULL, &size, value) && size == bytes;
}

#include "doubao_input_guard.h"

static NSString *expectedCID;

static id attribute(AXUIElementRef node, CFStringRef key) {
  CFTypeRef value = NULL;
  if (AXUIElementCopyAttributeValue(node, key, &value) != kAXErrorSuccess) return nil;
  return CFBridgingRelease(value);
}

static id ax(id obj, CFStringRef key) {
  return obj ? attribute((__bridge AXUIElementRef)obj, key) : nil;
}

#include "doubao_controls.h"

static BOOL checkTree(AXUIElementRef node, int depth, int *remaining, int *matches) {
  if (depth > 30 || --*remaining < 0) return NO;
  if ([attribute(node, kAXRoleAttribute) isEqual:@"AXWebArea"]) {
    NSURLComponents *url = [NSURLComponents componentsWithString:
        address((__bridge id)node, NO) ?: @""];
    if (![url.scheme isEqual:@"chrome"] || ![url.host isEqual:@"doubao-voice-chat"]) return YES;
    int count = 0;
    for (NSURLQueryItem *item in url.queryItems) {
      if (![item.name isEqual:@"cid"]) continue;
      if (![item.value isEqual:expectedCID]) return NO;
      count++;
    }
    return count == 1 && ++*matches == 1;
  }
  for (id child in attribute(node, kAXChildrenAttribute)) {
    if (!checkTree((__bridge AXUIElementRef)child, depth + 1, remaining, matches)) return NO;
  }
  return YES;
}

static NSArray *windowsFor(NSString *bundle);
static int windowState;

static BOOL matchingWindow(void) {
  windowState = 0;
  NSArray *windows = windowsFor(@"com.bot.pc.doubao.browser");
  if (windows.count) windowState = 1;
  int matches = 0, remaining = 500;
  for (id window in windows) {
    if (!checkTree((__bridge AXUIElementRef)window, 0, &remaining, &matches)) {
      windowState = -1;
      return NO;
    }
  }
  if (matches == 1) windowState = 2;
  return matches == 1;
}

static BOOL matchingCall(void) {
  if (!matchingWindow()) return NO;
  AudioDeviceID input = 0;
  CFStringRef name = NULL;
  if (!readValue(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultInputDevice,
                 &input, sizeof(input)) ||
      !readValue(input, kAudioObjectPropertyName, &name, sizeof(name)) ||
      ![CFBridgingRelease(name) isEqual:@"BlackHole 2ch"]) return NO;
  return YES;
}

static BOOL isCall(AudioObjectID obj) {
  pid_t pid;
  UInt32 active;
  char path[PROC_PIDPATHINFO_MAXSIZE];
  if (!readValue(obj, kAudioProcessPropertyPID, &pid, sizeof(pid)) ||
      !readValue(obj, kAudioProcessPropertyIsRunningInput, &active, sizeof(active)) ||
      !active || proc_pidpath(pid, path, sizeof(path)) <= 0) return NO;
  NSString *exe = [NSString stringWithUTF8String:path];
  return [exe hasPrefix:@"/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/"] &&
         [exe hasSuffix:@"/Doubao Browser Helper.app/Contents/MacOS/Doubao Browser Helper"];
}

static AudioObjectID activeCall(void) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyProcessObjectList,
                                     kAudioObjectPropertyScopeGlobal, 0};
  AudioObjectID ids[1024], found = 0;
  UInt32 size = sizeof(ids);
  if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, ids)) return 0;
  for (int i = 0; i < size / sizeof(*ids); i++) {
    if (!isCall(ids[i])) continue;
    if (found) return UINT32_MAX;
    found = ids[i];
  }
  return found;
}

static AudioDeviceID virtualInput(void);

static AudioObjectID selectCall(void) {
  AudioObjectID found = activeCall();
  if (!found || found == UINT32_MAX) return 0;
  if (expectedCID && (!matchingCall() || !checkInputRoutes(virtualInput(), found))) return 0;
  return found;
}

static OSStatus capture(AudioObjectID dev, const AudioTimeStamp *now,
                        const AudioBufferList *input, const AudioTimeStamp *inTime,
                        AudioBufferList *output, const AudioTimeStamp *outTime, void *ctx) {
  if (atomic_load(&failed)) return noErr;
  if (!input || input->mNumberBuffers != 1 || input->mBuffers[0].mNumberChannels != 1) {
    atomic_store(&failed, true);
    return noErr;
  }
  const AudioBuffer *buf = &input->mBuffers[0];
  if (write(STDOUT_FILENO, buf->mData, buf->mDataByteSize) != buf->mDataByteSize)
    atomic_store(&failed, true);
  return noErr;
}

static CATapDescription *playbackTap(AudioObjectID process) {
  CATapDescription *desc = [[CATapDescription alloc] initMonoMixdownOfProcesses:@[@(process)]];
  desc.privateTap = YES;
  desc.name = @"Nemo Doubao playback";
  // Managed calls send PCM to Nemo. Keep local monitoring for standalone probes.
  if (expectedCID) desc.muteBehavior = CATapMuted;
  return desc;
}

static int runTap(AudioObjectID (*selectSource)(void)) {
  @autoreleasepool {
    AudioObjectID process = selectSource(), tap = 0, device = 0;
    if (!process) {
      fprintf(stderr, "Expected exactly one active Doubao audio helper\n");
      return 2;
    }
    signal(SIGTERM, finish);
    signal(SIGINT, finish);
    signal(SIGPIPE, SIG_IGN);
    CATapDescription *desc = playbackTap(process);
    NSDictionary *config = @{
      @kAudioAggregateDeviceNameKey: desc.name,
      @kAudioAggregateDeviceUIDKey: NSUUID.UUID.UUIDString,
      @kAudioAggregateDeviceIsPrivateKey: @YES,
      @kAudioAggregateDeviceTapAutoStartKey: @YES,
      @kAudioAggregateDeviceTapListKey: @[@{@kAudioSubTapUIDKey: desc.UUID.UUIDString}]
    };
    AudioDeviceIOProcID io = NULL;
    AudioStreamBasicDescription fmt = {0};
    OSStatus err = AudioHardwareCreateProcessTap(desc, &tap);
    if (err) goto cleanup;
    if (!readValue(tap, kAudioTapPropertyFormat, &fmt, sizeof(fmt)) ||
        fmt.mFormatID != kAudioFormatLinearPCM || !(fmt.mFormatFlags & kAudioFormatFlagIsFloat) ||
        fmt.mChannelsPerFrame != 1 || fmt.mBytesPerFrame != 4 || fmt.mBitsPerChannel != 32 ||
        (fmt.mSampleRate != 48000 && fmt.mSampleRate != 44100)) {
      fprintf(stderr, "Unsupported tap format %.0f Hz %u channels\n", fmt.mSampleRate, fmt.mChannelsPerFrame);
      err = -1;
      goto cleanup;
    }
    err = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)config, &device);
    if (err) goto cleanup;
    err = AudioDeviceCreateIOProcID(device, capture, NULL, &io);
    if (err) goto cleanup;
    if (expectedCID && selectSource() != process) { err = -1; goto cleanup; }
    if (fcntl(STDOUT_FILENO, F_SETFL, O_NONBLOCK) < 0 ||
        (expectedCID && dprintf(STDOUT_FILENO, "cid=%s ", expectedCID.UTF8String) < 0) ||
        dprintf(STDOUT_FILENO, "%.0f\n", fmt.mSampleRate) < 0) {
      err = -1;
      goto cleanup;
    }
    err = AudioDeviceStart(device, io);
    if (!err) atomic_store(&privateTapRunning, true);
    if (err) goto cleanup;
    while (!stopping && !atomic_load(&failed)) {
      usleep(250000);
      @autoreleasepool {
        if (selectSource() != process) break;
      }
    }
    atomic_store(&privateTapRunning, false);
    AudioDeviceStop(device, io);
    // End the parent bridge before the AX hangup/retry loop runs.
    if (expectedCID) close(STDOUT_FILENO);
    if (!stopping) err = -1;
  cleanup:
    if (io) AudioDeviceDestroyIOProcID(device, io);
    if (device) AudioHardwareDestroyAggregateDevice(device);
    if (tap) AudioHardwareDestroyProcessTap(tap);
    if (err) fprintf(stderr, "Doubao tap failed or disconnected (%d)\n", err);
    return err ? 1 : 0;
  }
}

static AudioDeviceID currentInput(void) {
  AudioDeviceID device = 0;
  return readValue(kAudioObjectSystemObject, kAudioHardwarePropertyDefaultInputDevice,
                   &device, sizeof(device)) ? device : 0;
}

static AudioDeviceID virtualInput(void) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal, 0};
  AudioDeviceID devices[256];
  UInt32 size = sizeof(devices);
  if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, devices)) return 0;
  for (int i = 0; i < size / sizeof(*devices); i++) {
    CFStringRef name = NULL;
    if (readValue(devices[i], kAudioObjectPropertyName, &name, sizeof(name)) &&
        [CFBridgingRelease(name) isEqual:@"BlackHole 2ch"]) return devices[i];
  }
  return 0;
}

static BOOL setInput(AudioDeviceID device) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyDefaultInputDevice,
                                     kAudioObjectPropertyScopeGlobal, 0};
  if (AudioObjectSetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, sizeof(device), &device))
    return NO;
  for (int i = 0; i < 20; i++) {
    usleep(50000);
    if (currentInput() == device) return YES;
  }
  return NO;
}

static NSArray *windowsFor(NSString *bundle) {
  NSArray *apps = [NSRunningApplication runningApplicationsWithBundleIdentifier:bundle];
  if (apps.count != 1) return nil;
  NSRunningApplication *app = apps.firstObject;
  AXUIElementRef root = AXUIElementCreateApplication(app.processIdentifier);
  AXUIElementSetMessagingTimeout(root, 0.25);
  AXUIElementSetAttributeValue(root, CFSTR("AXManualAccessibility"), kCFBooleanTrue);
  NSArray *windows = attribute(root, kAXWindowsAttribute);
  CFRelease(root);
  return windows;
}

static BOOL press(id obj) {
  return obj && AXUIElementPerformAction((__bridge AXUIElementRef)obj, kAXPressAction) == kAXErrorSuccess;
}

static BOOL clickLink(id link);

static id phoneButton(void) {
  NSString *url = [@"chrome://doubao-chat/chat/" stringByAppendingString:expectedCID];
  int attempts = 0;
  double retry = 0;
  BOOL sawWindow = NO, sawLink = NO;
  double deadline = NSProcessInfo.processInfo.systemUptime + 10;
  while (!stopping && NSProcessInfo.processInfo.systemUptime < deadline) {
    @autoreleasepool {
      id link = nil;
      int budget = 3000;
      NSArray *windows = windowsFor(@"com.bot.pc.doubao");
      if (windows.count) sawWindow = YES;
      for (id win in windows) {
        id phone = findControl(win, url, NO, &link, &budget, 0);
        if (phone) return phone;
      }
      if (link) sawLink = YES;
      double now = NSProcessInfo.processInfo.systemUptime;
      if (link && !stopping && attempts < 4 && now >= retry) {
        attempts++;
        retry = now + 2;
        if (!selectConversation(link, url, attempts, press, clickLink))
          fprintf(stderr, "Doubao conversation selection failed attempt=%d\n", attempts);
      }
    }
    usleep(250000);
  }
  fprintf(stderr, "Doubao lookup failed window=%d link=%d attempts=%d\n", sawWindow, sawLink, attempts);
  return nil;
}

// Chromium may acknowledge AXPress without activating its pointer handler.
// Require the system hit test to resolve to this exact button or its icon.
typedef enum { Dial, Hangup, Navigate } Action;
static BOOL clickControl(id button, Action action) {
  BOOL ending = action == Hangup;
  if (!button || [ax(button, kAXEnabledAttribute) isEqual:@NO]) return NO;
  CGPoint point;
  CGSize size;
  id pos = ax(button, kAXPositionAttribute), bounds = ax(button, kAXSizeAttribute);
  if (!pos || !bounds ||
      !AXValueGetValue((__bridge AXValueRef)pos, kAXValueCGPointType, &point) ||
      !AXValueGetValue((__bridge AXValueRef)bounds, kAXValueCGSizeType, &size) ||
      size.width <= 0 || size.height <= 0 || size.width > (action == Navigate ? 600 : 100) || size.height > 100) return NO;
  point.x += size.width / 2;
  point.y += size.height / 2;
  if (!CGPreflightPostEventAccess()) return NO;
  for (int pass = 0; pass < 2; pass++) {
    NSString *front = NSWorkspace.sharedWorkspace.frontmostApplication.bundleIdentifier;
    if (!ending && ![front isEqual:@"com.bot.pc.doubao"] && ![front isEqual:@"com.bot.pc.doubao.browser"]) return NO;
    AXUIElementRef system = AXUIElementCreateSystemWide(), hit = NULL;
    AXError err = AXUIElementCopyElementAtPosition(system, point.x, point.y, &hit);
    CFRelease(system);
    id node = CFBridgingRelease(hit);
    if (err != kAXErrorSuccess || !phoneHit(node, button) || (!ending && stopping)) return NO;
    if (!pass) {
      CGEventRef move = CGEventCreateMouseEvent(NULL, kCGEventMouseMoved, point, kCGMouseButtonLeft);
      if (!move) return NO;
      CGEventPost(kCGHIDEventTap, move);
      CFRelease(move);
      usleep(120000);
    }
  }
  if (action == Navigate && (activeCall() || stopping ||
      ![address(button, YES) isEqual:[@"chrome://doubao-chat/chat/" stringByAppendingString:expectedCID]])) return NO;
  if (action == Dial && (currentInput() != virtualInput() || activeCall() || stopping)) return NO;
  if (ending && !matchingWindow()) return NO;
  CGEventRef down = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseDown, point, kCGMouseButtonLeft);
  CGEventRef up = CGEventCreateMouseEvent(NULL, kCGEventLeftMouseUp, point, kCGMouseButtonLeft);
  BOOL ok = down && up;
  if (ok) {
    CGEventSetIntegerValueField(down, kCGMouseEventClickState, 1);
    CGEventSetIntegerValueField(up, kCGMouseEventClickState, 1);
    CGEventPost(kCGHIDEventTap, down);
    usleep(50000);
    CGEventPost(kCGHIDEventTap, up);
  }
  if (down) CFRelease(down);
  if (up) CFRelease(up);
  return ok;
}

static BOOL clickLink(id link) { return clickControl(link, Navigate); }
static BOOL clickPhone(id button) { return clickControl(button, Dial); }

static id hangupControl(id node, CGPoint origin, int depth) {
  if (depth > 30) return nil;
  if ([ax(node,kAXRoleAttribute) isEqual:@"AXGroup"]) {
    id pos = ax(node,kAXPositionAttribute), bounds = ax(node,kAXSizeAttribute);
    CGPoint point;
    CGSize size;
    if (pos && bounds && AXValueGetValue((__bridge AXValueRef)pos,kAXValueCGPointType,&point) &&
        AXValueGetValue((__bridge AXValueRef)bounds,kAXValueCGSizeType,&size) &&
        size.width == 40 && size.height == 40 &&
        fabs(point.x-origin.x-208) < 2 && fabs(point.y-origin.y-320) < 2) return node;
  }
  for (id child in ax(node,kAXChildrenAttribute)) {
    id match = hangupControl(child, origin, depth+1);
    if (match) return match;
  }
  return nil;
}

static void reportVerification(void) {
  BOOL matched = matchingCall();
  NSLog(@"Doubao verification failed: windowState=%d matched=%d audio=%u routed=%d",
        windowState, matched, activeCall(), currentInput() == virtualInput());
}

static void closeCall(void) {
  for (id window in windowsFor(@"com.bot.pc.doubao.browser")) {
    int matches = 0, remaining = 500;
    if (!checkTree((__bridge AXUIElementRef)window, 0, &remaining, &matches) || matches != 1) continue;
    CGPoint origin;
    id pos = ax(window, kAXPositionAttribute);
    if (pos && AXValueGetValue((__bridge AXValueRef)pos, kAXValueCGPointType, &origin) &&
        clickControl(hangupControl(window, origin, 0), Hangup)) return;
    if (!press(ax(window, kAXCloseButtonAttribute)))
      AXUIElementPerformAction((__bridge AXUIElementRef)window, CFSTR("AXClose"));
    return;
  }
}

static int failCall(const char *reason) {
  dprintf(STDOUT_FILENO, "error=%s\n", reason);
  return 2;
}

#include "doubao_call.h"

static int automaticCall(BOOL locate) {
  signal(SIGTERM, finish);
  signal(SIGINT, finish);
  signal(SIGPIPE, SIG_IGN);
  if (!AXIsProcessTrusted()) return failCall("accessibility");
  AudioDeviceID target = virtualInput();
  if (!target) return failCall("device");
  if (activeCall()) return failCall("busy");
  [NSWorkspace.sharedWorkspace openURL:[NSURL fileURLWithPath:@"/Applications/Doubao.app"]];
  id button = phoneButton();
  if (!button || stopping) return failCall("conversation");
  if (locate) { puts("located"); return 0; }
  return managedCall(target, button);
}

#include "doubao_avatar.h"

int main(int argc, char **argv) {
  @autoreleasepool {
    if (argc == 2 && !strcmp(argv[1], "--check")) {
      fprintf(stderr, "BlackHole input available for exclusive capture: %d\n", checkInputRoutes(virtualInput(), 0));
      printf("accessibility=%d blackhole=%d active=%d screen=%d\n", AXIsProcessTrusted(), !!virtualInput(), !!activeCall(), CGPreflightScreenCaptureAccess());
      return 0;
    }
    BOOL avatar = argc == 3 && !strcmp(argv[1], "--avatar");
    BOOL locate = argc == 3 && !strcmp(argv[1], "--locate");
    if (locate || avatar || (argc == 3 && !strcmp(argv[1], "--probe"))) {
      probeOnly = YES;
      argc--;
      argv++;
    }
    if (argc > 2) return 2;
    if (argc == 2) {
      expectedCID = [NSString stringWithUTF8String:argv[1]];
      if (!expectedCID.length || [expectedCID rangeOfCharacterFromSet:
          [[NSCharacterSet decimalDigitCharacterSet] invertedSet]].location != NSNotFound) return 2;
    }
    if (avatar) return streamAvatar();
    NSString *path = [NSTemporaryDirectory() stringByAppendingPathComponent:@"nemo-doubao-capture.lock"];
    int fd = open(path.fileSystemRepresentation, O_RDWR | O_CREAT | O_NOFOLLOW, 0600);
    if (fd < 0 || flock(fd, LOCK_EX | LOCK_NB)) return failCall("busy");
    return expectedCID ? automaticCall(locate) : runTap(selectCall);
  }
}
