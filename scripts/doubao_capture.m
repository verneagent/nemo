// macOS 14.2+. Emit only the active Doubao call helper's mono float PCM.
// No global tap, default-device changes, recording files or audio playback.
#import <Foundation/Foundation.h>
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

static AudioObjectID selectCall(void) {
  AudioObjectPropertyAddress addr = {kAudioHardwarePropertyProcessObjectList,
                                     kAudioObjectPropertyScopeGlobal, 0};
  AudioObjectID ids[1024], found = 0;
  UInt32 size = sizeof(ids);
  if (AudioObjectGetPropertyData(kAudioObjectSystemObject, &addr, 0, NULL, &size, ids)) return 0;
  for (int i = 0; i < size / sizeof(*ids); i++) {
    if (!isCall(ids[i])) continue;
    if (found) return 0;
    found = ids[i];
  }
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
    CATapDescription *desc = [[CATapDescription alloc] initMonoMixdownOfProcesses:@[@(process)]];
    desc.privateTap = YES;
    desc.name = @"Nemo Doubao playback";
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
    if (fcntl(STDOUT_FILENO, F_SETFL, O_NONBLOCK) < 0 ||
        dprintf(STDOUT_FILENO, "%.0f\n", fmt.mSampleRate) < 0) {
      err = -1;
      goto cleanup;
    }
    err = AudioDeviceStart(device, io);
    if (err) goto cleanup;
    while (!stopping && !atomic_load(&failed)) {
      usleep(250000);
      @autoreleasepool {
        if (selectSource() != process) break;
      }
    }
    AudioDeviceStop(device, io);
    if (!stopping) err = -1;
  cleanup:
    if (io) AudioDeviceDestroyIOProcID(device, io);
    if (device) AudioHardwareDestroyAggregateDevice(device);
    if (tap) AudioHardwareDestroyProcessTap(tap);
    if (err) fprintf(stderr, "Doubao tap failed or disconnected (%d)\n", err);
    return err ? 1 : 0;
  }
}

int main(void) {
  return runTap(selectCall);
}
