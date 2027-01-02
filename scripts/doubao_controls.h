// Chromium links may expose only AXValue. Never trust a page's text as its address.
static NSString *address(id node, BOOL link) {
  id value = ax(node, kAXURLAttribute);
  if (!value || [value isEqual:@""])
    value = ax(node, link ? kAXValueAttribute : kAXDocumentAttribute);
  if ([value isKindOfClass:NSURL.class]) return [value absoluteString];
  return [value isKindOfClass:NSString.class] ? value : nil;
}

static NSString *label(id obj) {
  NSString *title = ax(obj, kAXTitleAttribute);
  return title.length ? title : ax(obj, kAXDescriptionAttribute);
}

// Only select the known phone control inside the exact conversation's web area.
static id findControl(id node, NSString *url, BOOL inside, id *link, int *budget, int depth) {
  if (depth > 45 || --*budget < 0 || stopping) return nil;
  NSString *role = ax(node, kAXRoleAttribute);
  if ([role isEqual:@"AXLink"]) {
    if ([address(node, YES) isEqual:url]) *link = node;
    return nil;
  }
  if ([role isEqual:@"AXWebArea"]) inside = [address(node, NO) isEqual:url];
  NSArray *children = ax(node, kAXChildrenAttribute);
  if (inside) {
    for (NSUInteger i = 1; i < children.count; i++) {
      id button = children[i];
      if (![ax(button, kAXRoleAttribute) isEqual:@"AXButton"] ||
          ![label(children[i-1]) isEqual:@"分享链接"]) continue;
      NSString *name = label(button);
      if ([name isEqual:@"语音通话"] || (!name.length && i+1 < children.count &&
          [label(children[i+1]) isEqual:@"对话摘要"])) return button;
    }
  }
  for (id child in children) {
    id result = findControl(child, url, inside, link, budget, depth+1);
    if (result) return result;
  }
  return nil;
}

static BOOL phoneHit(id node, id button) {
  for (int i = 0; node && i < 4; i++) {
    if ([node isEqual:button]) return YES;
    if ([ax(node, kAXRoleAttribute) isEqual:@"AXButton"]) return NO;
    node = ax(node, kAXParentAttribute);
  }
  return NO;
}

// A successful AXPress may leave Chromium on the old conversation.
static BOOL selectConversation(id link, NSString *url, int attempt,
                               BOOL (*pressLink)(id), BOOL (*clickLink)(id)) {
  if (![ax(link, kAXRoleAttribute) isEqual:@"AXLink"] || ![address(link, YES) isEqual:url]) return NO;
  return attempt == 1 ? pressLink(link) : clickLink(link);
}
