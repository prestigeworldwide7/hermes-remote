// Fixture-only readback of AppKit policy. Enumerates this application's windows,
// not the WindowServer, other applications, display contents or input.
#import <AppKit/AppKit.h>
#include <node_api.h>
napi_value hiddenClickThroughCount(napi_env env,napi_callback_info info) {
  unsigned count = 0;
  for (NSWindow *window in [NSApp windows]) {
    if (![window isVisible] && [window ignoresMouseEvents]) ++count;
  }
  napi_value result;
  napi_create_uint32(env, count, &result);
  return result;
}
