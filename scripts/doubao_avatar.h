// Only capture a single verified desktop-independent window, never a display.
#import <ScreenCaptureKit/ScreenCaptureKit.h>

static BOOL windowFrame(id window, CGRect *frame) {
  id pos = ax(window, kAXPositionAttribute), bounds = ax(window, kAXSizeAttribute);
  return pos && bounds && AXValueGetValue((__bridge AXValueRef)pos, kAXValueCGPointType, &frame->origin)
    && AXValueGetValue((__bridge AXValueRef)bounds, kAXValueCGSizeType, &frame->size);
}

static BOOL avatarWindow(pid_t *owner, CGRect *frame) {
  if (!matchingCall()) return NO;
  for (id win in windowsFor(@"com.bot.pc.doubao.browser")) {
    int matches = 0, remaining = 500;
    if (!checkTree((__bridge AXUIElementRef)win, 0, &remaining, &matches) || matches != 1) continue;
    return windowFrame(win, frame) && frame->size.width == 280 && frame->size.height == 370 &&
      hangupControl(win, frame->origin, 0) != nil &&
      AXUIElementGetPid((__bridge AXUIElementRef)win, owner) == kAXErrorSuccess;
  }
  return NO;
}

static SCWindow *selectWindow(void) {
  pid_t pid;
  CGRect frame;
  if (!avatarWindow(&pid, &frame)) return nil;
  dispatch_semaphore_t ready = dispatch_semaphore_create(0);
  __block SCShareableContent *content;
  [SCShareableContent getShareableContentExcludingDesktopWindows:YES onScreenWindowsOnly:YES
      completionHandler:^(SCShareableContent *value, NSError *error) {
        content = value;
        dispatch_semaphore_signal(ready);
      }];
  if (dispatch_semaphore_wait(ready, dispatch_time(DISPATCH_TIME_NOW, 2*NSEC_PER_SEC))) return nil;
  SCWindow *selected = nil;
  for (SCWindow *window in content.windows) {
    if (window.owningApplication.processID != pid || !CGRectEqualToRect(window.frame, frame)) continue;
    if (selected) return nil;
    selected = window;
  }
  return selected;
}

static BOOL sendAvatar(SCWindow *window) {
  SCContentFilter *filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:window];
  SCStreamConfiguration *config = [SCStreamConfiguration new];
  config.showsCursor = NO;
  config.ignoreShadowsSingleWindow = YES;
  config.width = 560;
  config.height = 740;
  dispatch_semaphore_t ready = dispatch_semaphore_create(0);
  __block NSData *jpeg;
  [SCScreenshotManager captureImageWithFilter:filter configuration:config
      completionHandler:^(CGImageRef image, NSError *error) {
        // The 2.43.6 expanded call has controls above y=24 and text below y=220 (points).
        if (image && CGImageGetWidth(image) == 560 && CGImageGetHeight(image) == 740) {
          CGImageRef crop = CGImageCreateWithImageInRect(image, CGRectMake(100, 68, 360, 360));
          if (crop) {
            NSBitmapImageRep *rep = [[NSBitmapImageRep alloc] initWithCGImage:crop];
            jpeg = [rep representationUsingType:NSBitmapImageFileTypeJPEG
                                      properties:@{NSImageCompressionFactor:@0.78}];
            CGImageRelease(crop);
          }
        }
        dispatch_semaphore_signal(ready);
      }];
  if (dispatch_semaphore_wait(ready, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC))) return NO;
  pid_t pid;
  CGRect rect;
  if (!jpeg.length || jpeg.length > 49152 || !avatarWindow(&pid, &rect) ||
      window.owningApplication.processID != pid || !CGRectEqualToRect(rect, window.frame)) return NO;
  uint32_t length = CFSwapInt32HostToBig((uint32_t)jpeg.length);
  return fwrite(&length, sizeof(length), 1, stdout) && fwrite(jpeg.bytes, jpeg.length, 1, stdout)
    && fflush(stdout) == 0;
}

static int streamAvatar(void) {
  if (!CGPreflightScreenCaptureAccess()) return 3;
  NSBundle *app = [NSBundle bundleWithPath:@"/Applications/Doubao.app"];
  if (![[app objectForInfoDictionaryKey:@"CFBundleShortVersionString"] isEqual:@"2.43.6"]) return 6;
  // The standalone helper has no AppKit event loop. Initialize the display
  // connection before SCContentFilter queries the window's displays.
  if (CGMainDisplayID() == kCGNullDirectDisplay) return 4;
  SCWindow *window = selectWindow();
  if (!window) return 4;
  while (YES) {
    @autoreleasepool {
      if (!sendAvatar(window)) return 5;
      usleep(80000);
    }
  }
}
