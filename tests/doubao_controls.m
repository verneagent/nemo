#import <Foundation/Foundation.h>
#import <ApplicationServices/ApplicationServices.h>

static BOOL stopping;
static BOOL legacy;
static id ax(id node, CFStringRef key) {
  if (legacy && CFEqual(key, kAXValueAttribute)) return nil;
  return node[(__bridge NSString *)key];
}
#include "../scripts/doubao_controls.h"

static BOOL switched;
static BOOL acknowledge(id link) { return YES; }
static BOOL pointer(id link) { switched = YES; return YES; }

int main(int argc, char **argv) {
  @autoreleasepool {
    legacy = argc > 1;
    NSString *url = @"chrome://doubao-chat/chat/123";
    id target = @{@"AXRole": @"AXLink", @"AXValue": url};
    id other = @{@"AXRole": @"AXLink", @"AXURL": @"chrome://doubao-chat/chat/1234", @"AXValue": url};
    if (argc > 1 && strcmp(argv[1], "--hide-ax-value")) {
      legacy = NO;
      BOOL control = !strcmp(argv[1], "--press-only");
      assert(!selectConversation(other, url, 2, acknowledge, pointer));
      assert(selectConversation(target, url, 1, acknowledge, pointer) && !switched);
      assert(selectConversation(target, url, 2, acknowledge, control ? acknowledge : pointer));
      return switched ? 0 : 3;
    }
    id phone = @{@"AXRole": @"AXButton"};
    assert(phoneHit(phone, phone));
    assert(phoneHit(@{@"AXRole": @"AXImage", @"AXParent": phone}, phone));
    assert(!phoneHit(@{@"AXRole": @"AXButton", @"AXTitle": @"分享链接"}, phone));
    assert(!phoneHit(nil, phone));
    id toolbar = @{@"AXChildren": @[@{@"AXDescription": @"分享链接"}, phone, @{@"AXTitle": @"对话摘要"}]};
    NSMutableDictionary *page = [@{@"AXRole": @"AXWebArea", @"AXURL": @"chrome://doubao-chat/chat/456",
                                   @"AXChildren": @[target, other, toolbar]} mutableCopy];
    int budget = 100;
    id link = nil;
    assert(!findControl(page, url, NO, &link, &budget, 0));
    if (legacy) return link ? 1 : 0;
    assert(link == target);
    page[@"AXURL"] = [NSURL URLWithString:url];
    assert(findControl(page, url, NO, &link, &budget, 0) == phone);
    [page removeObjectForKey:@"AXURL"];
    page[@"AXValue"] = url;
    assert(!findControl(page, url, NO, &link, &budget, 0));
    page[@"AXDocument"] = url;
    assert(findControl(page, url, NO, &link, &budget, 0) == phone);
  }
}
