#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#import <math.h>

static const NSTimeInterval presentationRetryInterval = 0.15;
static const NSUInteger presentationMaxAttempts = 28;
static const NSTimeInterval presentationReadyTimeout = 4.05;

typedef NS_ENUM(NSInteger, OptionHelperPresentationDecision) {
    OptionHelperPresentationDecisionRetry,
    OptionHelperPresentationDecisionReady,
    OptionHelperPresentationDecisionFailed,
};

static OptionHelperPresentationDecision OptionHelperPresentationDecisionForAttempt(
    BOOL contentHealthy,
    BOOL snapshotReady,
    NSUInteger attempt,
    BOOL withinDeadline
) {
    if (contentHealthy && snapshotReady) return OptionHelperPresentationDecisionReady;
    if (withinDeadline && attempt + 1 < presentationMaxAttempts) {
        return OptionHelperPresentationDecisionRetry;
    }
    // WKWebView can refuse snapshots for an otherwise healthy, visible page
    // when the signed App runs from a read-only DMG.  The DOM gate above
    // already requires a visible, non-empty workspace with real geometry, so
    // a terminal snapshot failure must not cover the usable Desk with a
    // recovery overlay.
    return contentHealthy
        ? OptionHelperPresentationDecisionReady
        : OptionHelperPresentationDecisionFailed;
}

// All native settings entries present the existing web card in the main workspace.
static NSString *OptionHelperSettingsPresentationScript(NSURL *url) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:@[url.fragment ?: @""] options:0 error:nil];
    NSString *arguments = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    return [NSString stringWithFormat:@"void import('/app/frontend/shared/app.js').then(module => module.openWorkspaceSettings(...%@));", arguments];
}

@interface OptionHelperWindow : NSWindow
@property(nonatomic) BOOL isReportPreview;
@end

@implementation OptionHelperWindow

- (BOOL)performKeyEquivalent:(NSEvent *)event {
    NSEventModifierFlags modifiers = event.modifierFlags & NSEventModifierFlagDeviceIndependentFlagsMask;
    if (modifiers == NSEventModifierFlagCommand) {
        NSString *key = event.charactersIgnoringModifiers.lowercaseString;
        if ([key isEqualToString:@"w"] && self.isReportPreview && self.isKeyWindow && !self.attachedSheet) {
            [self performClose:nil];
            return YES;
        }
        SEL action = nil;
        if ([key isEqualToString:@"x"]) action = @selector(cut:);
        else if ([key isEqualToString:@"c"]) action = @selector(copy:);
        else if ([key isEqualToString:@"v"]) action = @selector(paste:);
        else if ([key isEqualToString:@"a"]) action = @selector(selectAll:);
        if (action != nil && [NSApp sendAction:action to:nil from:self]) return YES;
    }
    return [super performKeyEquivalent:event];
}

@end

@interface OptionHelperReportDownloadDelegate : NSObject <NSURLSessionTaskDelegate>
@property(nonatomic, copy) BOOL (^allowsURL)(NSURL *url);
@end

@implementation OptionHelperReportDownloadDelegate

- (void)URLSession:(NSURLSession *)session
              task:(NSURLSessionTask *)task
willPerformHTTPRedirection:(NSHTTPURLResponse *)response
        newRequest:(NSURLRequest *)request
 completionHandler:(void (^)(NSURLRequest * _Nullable))completionHandler {
    completionHandler(self.allowsURL != nil && self.allowsURL(request.URL) ? request : nil);
}

@end

@interface OptionHelperTitlebarDragView : NSView
@end

@implementation OptionHelperTitlebarDragView

- (BOOL)mouseDownCanMoveWindow {
    return YES;
}

- (BOOL)acceptsFirstMouse:(NSEvent *)event {
    return YES;
}

- (void)mouseDown:(NSEvent *)event {
    [self.window performWindowDragWithEvent:event];
}

@end

// One pending WebKit reply owns one sheet and completes at most once.
@interface OptionHelperNativeDialog : NSObject
@property(nonatomic, weak) WKWebView *sourceView;
@property(nonatomic, strong) NSWindow *sheetWindow;
@property(nonatomic, copy) void (^completion)(BOOL accepted);
@property(nonatomic) BOOL finished;
- (void)finish:(BOOL)accepted;
- (void)cancel;
@end

@implementation OptionHelperNativeDialog
- (void)finish:(BOOL)accepted {
    if (self.finished) return;
    self.finished = YES;
    void (^completion)(BOOL) = self.completion;
    self.completion = nil;
    if (completion != nil) completion(accepted);
}
- (void)cancel {
    if (self.finished) return;
    [self finish:NO];
    if (self.sheetWindow.sheetParent != nil) {
        [self.sheetWindow.sheetParent endSheet:self.sheetWindow returnCode:NSModalResponseCancel];
    }
}
@end

typedef NS_ENUM(NSInteger, OptionHelperNativeDownloadKind) {
    OptionHelperNativeDownloadNone, OptionHelperNativeDownloadAttachment,
    OptionHelperNativeDownloadData, OptionHelperNativeDownloadPayoff, OptionHelperNativeDownloadBlob,
};

// A download owns its picker reply and temporary file until completion or cancellation.
@interface OptionHelperNativeDownload : NSObject
@property(nonatomic, weak) WKWebView *sourceView;
@property(nonatomic, strong) WKDownload *download;
@property(nonatomic, strong) NSURL *sourceURL;
@property(nonatomic, strong) NSURL *requestURL;
@property(nonatomic) OptionHelperNativeDownloadKind kind;
@property(nonatomic, strong) OptionHelperNativeDialog *destinationDialog;
@property(nonatomic, strong) NSURL *destinationURL;
@property(nonatomic, strong) NSURL *stagingURL;
@property(nonatomic) BOOL finished;
@end
@implementation OptionHelperNativeDownload @end

@interface OptionHelperAppDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate>
@property(nonatomic, strong) NSTask *backend;
@property(nonatomic, strong) NSPipe *startupPipe;
@property(nonatomic, strong) NSWindow *window;
@property(nonatomic, strong) WKWebView *webView;
@property(nonatomic) BOOL hasPresentedMainWindow;
@property(nonatomic, strong) NSMutableDictionary<NSUUID *, OptionHelperNativeDialog *> *nativeDialogs;
@property(nonatomic, strong) NSMapTable<WKDownload *, OptionHelperNativeDownload *> *nativeDownloads;
@property(nonatomic, strong) OptionHelperWindow *reportPreviewWindow;
@property(nonatomic, strong) WKWebView *reportPreviewWebView;
@property(nonatomic) BOOL reportWindowIsEditor;
@property(nonatomic, strong) NSWindow *settingsWindow;
@property(nonatomic, strong) WKWebView *settingsWebView;
@property(nonatomic, strong) NSView *settingsRecoveryView;
@property(nonatomic, strong) NSTextField *settingsRecoveryDetail;
@property(nonatomic) NSUInteger settingsNavigationGeneration;
@property(nonatomic, strong) NSURL *appOrigin;
@property(nonatomic, strong) NSURL *lastSafeURL;
@property(nonatomic) BOOL navigationFailureVisible;
@property(nonatomic, strong) NSView *navigationRecoveryView;
@property(nonatomic, strong) NSTextField *navigationRecoveryDetail;
@property(nonatomic) NSUInteger navigationGeneration;
@property(nonatomic, strong) OptionHelperTitlebarDragView *titlebarDragView;
@property(nonatomic, strong) NSButton *railToggle;
@property(nonatomic, strong) NSButton *taskSearch;
@property(nonatomic, strong) NSButton *reportToggle;
@property(nonatomic) BOOL loadedURL;
@property(nonatomic, strong) NSMutableData *startupOutput;
@property(nonatomic, copy) NSString *themePreference;
@property(nonatomic, strong) NSVisualEffectView *sidebarMaterialView;
@property(nonatomic) NSInteger activeOperationCount;
@property(nonatomic, copy) NSString *activeOperationState;
@property(nonatomic) BOOL closeAfterInterrupt;
@property(nonatomic) CGFloat uiScale;
@property(nonatomic, strong) NSURL *uiPreferencesURL;
@property(nonatomic, strong) NSMenuItem *zoomInMenuItem;
@property(nonatomic, strong) NSMenuItem *zoomOutMenuItem;
- (WKWebView *)prepareWebView;
@end

@implementation OptionHelperAppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    [self installMainMenu];
    self.startupOutput = [NSMutableData data];
    self.themePreference = @"light";
    self.uiScale = 1.0;
    [NSApp addObserver:self
            forKeyPath:@"effectiveAppearance"
               options:NSKeyValueObservingOptionNew
               context:NULL];
    [self startBackend];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    [self cancelNativeDialogsForWebView:nil];
    [self cancelNativeDownloadsForWebView:nil];
    [self cancelNavigationWatchdog];
    [self cancelSettingsNavigationWatchdog];
    [self.webView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperTheme"];
    [self.webView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperRuntime"];
    [self.webView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperSession"];
    [self.webView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperUIScale"];
    [self.settingsWebView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperTheme"];
    [self.settingsWebView.configuration.userContentController removeScriptMessageHandlerForName:@"optionhelperUIScale"];
    [NSApp removeObserver:self forKeyPath:@"effectiveAppearance"];
    if (self.backend.running) {
        [self.backend terminate];
    }
    [self.reportPreviewWindow orderOut:nil];
    [self.settingsWindow orderOut:nil];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    // Only the main window may terminate the task host, via windowWillClose:.
    return NO;
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    if (!flag && self.hasPresentedMainWindow && self.window != nil) {
        [self.window makeKeyAndOrderFront:nil];
        [NSApp activateIgnoringOtherApps:YES];
    }
    return YES;
}

- (void)startBackend {
    NSURL *resources = [[NSBundle mainBundle] resourceURL];
    if (resources == nil) {
        [self showFailure:@"找不到内置资源目录"];
        return;
    }
    NSString *backendPath = [[[[resources URLByAppendingPathComponent:@"backend" isDirectory:YES]
                                      URLByAppendingPathComponent:@"OptionHelperBackend" isDirectory:YES]
                                      URLByAppendingPathComponent:@"OptionHelperBackend" isDirectory:NO] path];
    if (![[NSFileManager defaultManager] isExecutableFileAtPath:backendPath]) {
        [self showFailure:@"找不到内置应用服务"];
        return;
    }
    NSString *requestedDataDirectory = [[[NSProcessInfo processInfo] environment] objectForKey:@"OPTIONHELPER_APP_DATA_DIR"];
    NSURL *support = nil;
    if (requestedDataDirectory.length > 0) {
        support = [NSURL fileURLWithPath:requestedDataDirectory isDirectory:YES];
    } else {
        NSArray<NSURL *> *supportDirectories = [[NSFileManager defaultManager]
            URLsForDirectory:NSApplicationSupportDirectory inDomains:NSUserDomainMask];
        NSURL *applicationSupport = supportDirectories.firstObject;
        support = [[applicationSupport URLByAppendingPathComponent:@"OptionHelper" isDirectory:YES]
            URLByAppendingPathComponent:@"local-state" isDirectory:YES];
    }
    NSError *directoryError = nil;
    if (![[NSFileManager defaultManager] createDirectoryAtURL:support
                                   withIntermediateDirectories:YES
                                                    attributes:nil
                                                         error:&directoryError]) {
        [self showFailure:@"无法创建本地数据目录"];
        return;
    }
    self.uiPreferencesURL = [support URLByAppendingPathComponent:@"ui-preferences.json" isDirectory:NO];
    self.uiScale = [self loadUIScale];
    [self updateScaleMenuAvailability];

    self.backend = [[NSTask alloc] init];
    self.backend.executableURL = [NSURL fileURLWithPath:backendPath];
    self.backend.currentDirectoryURL = [NSURL fileURLWithPath:[backendPath stringByDeletingLastPathComponent]];
    NSMutableArray<NSString *> *arguments = [@[@"--host", @"127.0.0.1", @"--port", @"0", @"--data-dir", support.path,
                                               @"--resource-dir", resources.path] mutableCopy];
    NSString *verificationFixture = [[[NSProcessInfo processInfo] environment] objectForKey:@"OPTIONHELPER_VERIFICATION_FIXTURE"];
    if ([verificationFixture isEqualToString:@"1"]) {
        [arguments addObject:@"--verification-fixture"];
    }
    self.backend.arguments = arguments.copy;
    self.startupPipe = [[NSPipe alloc] init];
    self.backend.standardOutput = self.startupPipe;
    self.backend.standardError = self.startupPipe;
    [[NSNotificationCenter defaultCenter] addObserver:self
                                             selector:@selector(readBackendOutput:)
                                                 name:NSFileHandleReadCompletionNotification
                                               object:self.startupPipe.fileHandleForReading];
    [self.startupPipe.fileHandleForReading readInBackgroundAndNotify];
    __weak typeof(self) weakSelf = self;
    self.backend.terminationHandler = ^(NSTask *task) {
        dispatch_async(dispatch_get_main_queue(), ^{
            if (weakSelf != nil && !weakSelf.loadedURL) {
                [weakSelf showFailure:@"应用服务未能启动"];
            }
        });
    };
    NSError *launchError = nil;
    if (![self.backend launchAndReturnError:&launchError]) {
        [self showFailure:@"无法启动内置应用服务"];
    } else {
        // Prewarm WebKit while the application window is still hidden.
        WKWebView *webView = [self prepareWebView];
        [webView loadHTMLString:@"" baseURL:nil];
    }
}

- (void)presentMainWindowIfNeeded {
    if (self.hasPresentedMainWindow || self.window == nil) return;
    self.hasPresentedMainWindow = YES;
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)readBackendOutput:(NSNotification *)note {
    NSData *data = note.userInfo[NSFileHandleNotificationDataItem];
    if (data.length == 0) {
        return;
    }
    if (!self.loadedURL) {
        [self.startupOutput appendData:data];
        [self consumeBackendOutput];
    }
    [self.startupPipe.fileHandleForReading readInBackgroundAndNotify];
}

- (void)consumeBackendOutput {
    if (self.loadedURL) return;
    NSData *lineEnd = [@"\n" dataUsingEncoding:NSUTF8StringEncoding];
    NSString *marker = @"OPTIONHELPER_URL=";
    while (self.startupOutput.length > 0) {
        NSRange newline = [self.startupOutput rangeOfData:lineEnd options:0
                                                  range:NSMakeRange(0, self.startupOutput.length)];
        if (newline.location == NSNotFound) return;
        NSData *bytes = [self.startupOutput subdataWithRange:NSMakeRange(0, newline.location)];
        [self.startupOutput replaceBytesInRange:NSMakeRange(0, NSMaxRange(newline)) withBytes:NULL length:0];
        NSString *line = [[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
        if (![line hasPrefix:marker]) continue;
        NSString *address = [[line substringFromIndex:marker.length]
            stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        NSURL *url = [NSURL URLWithString:address];
        if (url == nil || ![url.scheme isEqualToString:@"http"] || ![url.host isEqualToString:@"127.0.0.1"] ||
            url.port == nil || url.user != nil || url.password != nil) {
            [self showFailure:@"应用服务返回了无效地址"];
            return;
        }
        self.loadedURL = YES;
        [self.startupOutput setLength:0];
        [self showWebView:url];
        return;
    }
}

- (void)showWebView:(NSURL *)url {
    NSURLComponents *components = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO];
    if (components == nil) {
        [self showFailure:@"应用服务返回了无效启动地址"];
        return;
    }
    NSMutableArray<NSURLQueryItem *> *queryItems = [NSMutableArray array];
    for (NSURLQueryItem *item in components.queryItems ?: @[]) {
        if (![item.name isEqualToString:@"app_startup"]) {
            [queryItems addObject:item];
        }
    }
    // A fresh native launch must play once even if WebKit restores an old
    // sessionStorage page.  The login page removes this token after use.
    [queryItems addObject:[NSURLQueryItem queryItemWithName:@"app_startup" value:[NSUUID UUID].UUIDString]];
    components.queryItems = queryItems;
    NSURL *startupURL = components.URL;
    if (startupURL == nil) {
        [self showFailure:@"应用服务返回了无效启动地址"];
        return;
    }
    NSURLComponents *originComponents = [[NSURLComponents alloc] init];
    originComponents.scheme = url.scheme;
    originComponents.host = url.host;
    originComponents.port = url.port;
    self.appOrigin = originComponents.URL;
    WKWebView *webView = [self prepareWebView];
    webView.navigationDelegate = self;
    webView.UIDelegate = self;
    self.lastSafeURL = startupURL;
    [webView loadRequest:[NSURLRequest requestWithURL:startupURL]];
}

- (WKWebView *)prepareWebView {
    if (self.webView != nil) return self.webView;
    WKWebViewConfiguration *configuration = [[WKWebViewConfiguration alloc] init];
    // Show the splash before the login page's module graph is evaluated.  The
    // login module owns the timer and always removes this class again.
    NSString *startupSource = [NSString stringWithFormat:@"document.documentElement.dataset.nativeShell='macos';document.documentElement.dataset.nativeMaterial='system';document.documentElement.dataset.uiScale='%.4f';document.documentElement.style.setProperty('--native-titlebar-height','%.4fpx');document.documentElement.style.setProperty('--native-titlebar-collapsed-leading-safe-area','%.4fpx');if(location.pathname==='/'){document.documentElement.classList.add('login-boot');}", self.uiScale, 36.0 / self.uiScale, 166.0 / self.uiScale];
    WKUserScript *startupScript = [[WKUserScript alloc] initWithSource:startupSource
                                                         injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                                                      forMainFrameOnly:YES];
    WKUserScript *runtimeStatusScript = [[WKUserScript alloc] initWithSource:@"(()=>{if(location.protocol!=='http:'||location.hostname!=='127.0.0.1')return;const post=(state,count)=>window.webkit?.messageHandlers?.optionhelperRuntime?.postMessage({type:'active_operations',state,...(Number.isFinite(count)?{count}: {})});let inFlight=false;const refresh=()=>{if(inFlight)return;inFlight=true;return fetch('/api/runtime/active-operations').then((response)=>{if(!response.ok)throw new Error('runtime_status_unavailable');return response.json();}).then((value)=>{const count=value?.active_count;if(!Number.isInteger(count)||count<0)throw new Error('runtime_status_invalid');post('ready',count);}).catch(()=>post('recovering')).finally(()=>{inFlight=false;});};addEventListener('pageshow',refresh);setInterval(refresh,1400);refresh();})();"
                                                              injectionTime:WKUserScriptInjectionTimeAtDocumentEnd
                                                           forMainFrameOnly:YES];
    [configuration.userContentController addUserScript:startupScript];
    [configuration.userContentController addUserScript:runtimeStatusScript];
    [configuration.userContentController addScriptMessageHandler:self name:@"optionhelperTheme"];
    [configuration.userContentController addScriptMessageHandler:self name:@"optionhelperRuntime"];
    [configuration.userContentController addScriptMessageHandler:self name:@"optionhelperSession"];
    [configuration.userContentController addScriptMessageHandler:self name:@"optionhelperUIScale"];
    WKWebView *webView = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:configuration];
    webView.allowsMagnification = NO;
    webView.pageZoom = self.uiScale;
    webView.underPageBackgroundColor = NSColor.clearColor;
    // underPageBackgroundColor only controls the overscroll area. WebKit's
    // page backing must also be transparent for the native sidebar to show.
    // This macOS WebKit SPI is guarded; unsupported versions keep the safe
    // opaque fallback rather than raising an undefined-key exception.
    if ([webView respondsToSelector:NSSelectorFromString(@"_setDrawsBackground:")]) {
        [webView setValue:@NO forKey:@"drawsBackground"];
    }
    webView.wantsLayer = YES;
    webView.layer.backgroundColor = NSColor.clearColor.CGColor;

    NSVisualEffectView *materialView = [[NSVisualEffectView alloc] initWithFrame:NSZeroRect];
    // Use one native material recipe with theme-specific appearance.
    self.sidebarMaterialView = materialView;
    [self applySidebarMaterial:@"light"];
    materialView.blendingMode = NSVisualEffectBlendingModeBehindWindow;
    // Keep the frosted surface when focus moves to another window. AppKit
    // still honors the system Reduce Transparency setting.
    materialView.state = NSVisualEffectStateActive;
    materialView.emphasized = NO;

    NSView *contentView = [[NSView alloc] initWithFrame:NSZeroRect];
    contentView.wantsLayer = YES;
    contentView.layer.backgroundColor = NSColor.clearColor.CGColor;
    materialView.translatesAutoresizingMaskIntoConstraints = NO;
    webView.translatesAutoresizingMaskIntoConstraints = NO;
    [contentView addSubview:materialView];
    [contentView addSubview:webView];
    [NSLayoutConstraint activateConstraints:@[
        [materialView.leadingAnchor constraintEqualToAnchor:contentView.leadingAnchor],
        [materialView.trailingAnchor constraintEqualToAnchor:contentView.trailingAnchor],
        [materialView.topAnchor constraintEqualToAnchor:contentView.topAnchor],
        [materialView.bottomAnchor constraintEqualToAnchor:contentView.bottomAnchor],
        [webView.leadingAnchor constraintEqualToAnchor:contentView.leadingAnchor],
        [webView.trailingAnchor constraintEqualToAnchor:contentView.trailingAnchor],
        [webView.topAnchor constraintEqualToAnchor:contentView.topAnchor],
        [webView.bottomAnchor constraintEqualToAnchor:contentView.bottomAnchor],
    ]];
    self.window = [[OptionHelperWindow alloc] initWithContentRect:NSMakeRect(0, 0, 1320, 860)
                                               styleMask:(NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable | NSWindowStyleMaskFullSizeContentView)
                                                 backing:NSBackingStoreBuffered
                                                   defer:NO];
    self.window.title = @"OptionHelper";
    self.window.titleVisibility = NSWindowTitleHidden;
    self.window.titlebarAppearsTransparent = YES;
    self.window.titlebarSeparatorStyle = NSTitlebarSeparatorStyleNone;
    self.window.movableByWindowBackground = YES;
    self.window.backgroundColor = NSColor.clearColor;
    self.window.opaque = NO;
    self.window.delegate = self;
    self.window.contentView = contentView;
    [self.window makeFirstResponder:webView];
    [self.window center];
    self.webView = webView;
    self.activeOperationState = @"recovering";
    [self ensureTitlebarControlsForWindow:self.window];
    dispatch_async(dispatch_get_main_queue(), ^{
        [self ensureTitlebarControlsForWindow:self.window];
        [self syncWorkspaceTitlebarControlsForURL:self.webView.URL];
    });
    return webView;
}

- (void)ensureTitlebarControlsForWindow:(NSWindow *)window {
    NSButton *closeButton = [window standardWindowButton:NSWindowCloseButton];
    NSView *titlebar = closeButton.superview;
    if (closeButton == nil || titlebar == nil) return;

    if (self.titlebarDragView != nil && self.titlebarDragView.superview != titlebar) {
        [self.titlebarDragView removeFromSuperview];
        self.titlebarDragView = nil;
    }
    if (self.railToggle != nil && self.railToggle.superview != titlebar) {
        [self.railToggle removeFromSuperview];
        self.railToggle = nil;
    }
    if (self.reportToggle != nil && self.reportToggle.superview != titlebar) {
        [self.reportToggle removeFromSuperview];
        self.reportToggle = nil;
    }

    if (self.titlebarDragView == nil) [self installTitlebarDragViewForWindow:window];
    if (self.railToggle == nil) [self installRailToggleForWindow:window];
    if (self.reportToggle == nil) [self installReportToggleForWindow:window];
    if (self.taskSearch == nil || self.taskSearch.superview != titlebar) {
        [self.taskSearch removeFromSuperview];
        NSButton *button = [[NSButton alloc] initWithFrame:NSZeroRect];
        button.image = [NSImage imageWithSystemSymbolName:@"magnifyingglass" accessibilityDescription:@"搜索任务"];
        button.contentTintColor = NSColor.secondaryLabelColor;
        button.bezelStyle = NSBezelStyleInline;
        button.bordered = NO;
        button.target = self;
        button.action = @selector(searchTasks:);
        button.toolTip = @"搜索任务";
        [button setAccessibilityLabel:@"搜索任务"];
        [titlebar addSubview:button];
        self.taskSearch = button;
    }
    [self layoutTitlebarControls];
}

- (void)installTitlebarDragViewForWindow:(NSWindow *)window {
    NSButton *closeButton = [window standardWindowButton:NSWindowCloseButton];
    NSView *titlebar = closeButton.superview;
    if (closeButton == nil || titlebar == nil) return;
    OptionHelperTitlebarDragView *dragView = [[OptionHelperTitlebarDragView alloc] initWithFrame:NSZeroRect];
    [titlebar addSubview:dragView];
    self.titlebarDragView = dragView;
    [self layoutTitlebarControls];
}

- (void)installRailToggleForWindow:(NSWindow *)window {
    NSButton *closeButton = [window standardWindowButton:NSWindowCloseButton];
    NSView *titlebar = closeButton.superview;
    if (closeButton == nil || titlebar == nil) return;
    NSSize size = NSMakeSize(26, 24);
    NSRect frame = NSMakeRect(NSMaxX(closeButton.frame) + 60, NSMidY(closeButton.frame) - size.height / 2, size.width, size.height);
    NSButton *button = [[NSButton alloc] initWithFrame:frame];
    button.image = [NSImage imageWithSystemSymbolName:@"sidebar.left" accessibilityDescription:@"收起或展开任务栏"];
    button.contentTintColor = NSColor.secondaryLabelColor;
    button.bezelStyle = NSBezelStyleInline;
    button.bordered = NO;
    button.target = self;
    button.action = @selector(toggleRail:);
    button.toolTip = @"收起或展开任务栏";
    button.hidden = YES;
    [titlebar addSubview:button];
    self.railToggle = button;
    [self layoutTitlebarControls];
}

- (void)installReportToggleForWindow:(NSWindow *)window {
    NSButton *closeButton = [window standardWindowButton:NSWindowCloseButton];
    NSView *titlebar = closeButton.superview;
    if (closeButton == nil || titlebar == nil) return;
    NSButton *button = [[NSButton alloc] initWithFrame:NSZeroRect];
    button.image = [NSImage imageWithSystemSymbolName:@"sidebar.right" accessibilityDescription:@"打开或收起报告库"];
    button.contentTintColor = NSColor.secondaryLabelColor;
    button.bezelStyle = NSBezelStyleInline;
    button.bordered = NO;
    button.target = self;
    button.action = @selector(toggleReport:);
    button.toolTip = @"打开或收起报告库";
    button.hidden = YES;
    [titlebar addSubview:button];
    self.reportToggle = button;
    [self layoutTitlebarControls];
}

- (void)layoutTitlebarControls {
    NSButton *closeButton = [self.window standardWindowButton:NSWindowCloseButton];
    NSView *titlebar = closeButton.superview;
    if (closeButton == nil || titlebar == nil) return;
    NSSize size = NSMakeSize(26, 24);
    self.railToggle.frame = NSMakeRect(NSMaxX(closeButton.frame) + 60, NSMidY(closeButton.frame) - size.height / 2, size.width, size.height);
    self.reportToggle.frame = NSMakeRect(NSMaxX(titlebar.bounds) - size.width - 14, NSMidY(closeButton.frame) - size.height / 2, size.width, size.height);
    self.taskSearch.frame = NSMakeRect(NSMaxX(self.railToggle.frame) + 8, NSMidY(closeButton.frame) - size.height / 2, size.width, size.height);
    CGFloat dragLeading = NSMaxX(self.taskSearch.frame) + 8;
    CGFloat dragTrailing = (self.reportToggle != nil ? NSMinX(self.reportToggle.frame) : NSMaxX(titlebar.bounds) - 40) - 8;
    self.titlebarDragView.frame = NSMakeRect(dragLeading, 0, MAX(0, dragTrailing - dragLeading), NSHeight(titlebar.bounds));
}

- (void)toggleRail:(id)sender {
    [self.webView evaluateJavaScript:@"window.dispatchEvent(new Event('optionhelper:toggle-task-rail'))" completionHandler:nil];
}

- (void)searchTasks:(id)sender {
    [self.webView evaluateJavaScript:@"window.dispatchEvent(new Event('optionhelper:search-tasks'))" completionHandler:nil];
}

- (void)toggleReport:(id)sender {
    [self.webView evaluateJavaScript:@"document.querySelector('[data-report-toggle]')?.click()" completionHandler:nil];
}

- (void)syncWorkspaceTitlebarControlsForURL:(NSURL *)url {
    NSString *route = [[url.path stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"/"]] lowercaseString];
    BOOL showsWorkspaceControls = [route isEqualToString:@"optchat"] || [route isEqualToString:@"optdesk"];
    NSString *reportLabel = [route isEqualToString:@"optchat"] ? @"打开或收起任务与交付" : @"打开或收起报告库";
    self.railToggle.hidden = !showsWorkspaceControls;
    self.taskSearch.hidden = !showsWorkspaceControls;
    self.reportToggle.hidden = !showsWorkspaceControls;
    self.reportToggle.toolTip = reportLabel;
    [self.reportToggle setAccessibilityLabel:reportLabel];
    self.reportToggle.image = [NSImage imageWithSystemSymbolName:@"sidebar.right" accessibilityDescription:reportLabel];
    [self layoutTitlebarControls];
}

- (BOOL)isSafeAppURL:(NSURL *)url {
    if (url == nil || self.appOrigin == nil) return NO;
    BOOL samePort = (url.port == nil && self.appOrigin.port == nil) || [url.port isEqualToNumber:self.appOrigin.port];
    BOOL sameOrigin = [url.scheme isEqualToString:self.appOrigin.scheme]
        && [url.host isEqualToString:self.appOrigin.host]
        && samePort;
    return sameOrigin && [@[@"/", @"/optchat", @"/optdesk", @"/settings"] containsObject:url.path];
}

- (NSView *)ensureNavigationRecoveryView {
    if (self.navigationRecoveryView != nil) return self.navigationRecoveryView;
    NSView *contentView = self.window.contentView;
    if (contentView == nil) return nil;

    NSView *overlay = [[NSView alloc] initWithFrame:NSZeroRect];
    overlay.translatesAutoresizingMaskIntoConstraints = NO;
    overlay.wantsLayer = YES;
    overlay.layer.backgroundColor = NSColor.windowBackgroundColor.CGColor;
    overlay.accessibilityLabel = @"OptionHelper页面恢复";

    NSTextField *title = [NSTextField labelWithString:@"页面暂时无法显示"];
    title.font = [NSFont systemFontOfSize:24 weight:NSFontWeightSemibold];
    NSTextField *detail = [NSTextField wrappingLabelWithString:@""];
    detail.font = [NSFont systemFontOfSize:14];
    detail.textColor = NSColor.secondaryLabelColor;
    detail.maximumNumberOfLines = 0;
    self.navigationRecoveryDetail = detail;

    NSButton *retry = [NSButton buttonWithTitle:@"重新打开上一个页面" target:self action:@selector(recoverLastSafePage:)];
    retry.bezelStyle = NSBezelStyleRounded;
    retry.keyEquivalent = @"\r";
    NSButton *workspace = [NSButton buttonWithTitle:@"返回工作台" target:self action:@selector(recoverWorkspace:)];
    workspace.bezelStyle = NSBezelStyleRounded;

    NSStackView *actions = [NSStackView stackViewWithViews:@[retry, workspace]];
    actions.orientation = NSUserInterfaceLayoutOrientationHorizontal;
    actions.alignment = NSLayoutAttributeCenterY;
    actions.spacing = 10;
    NSStackView *panel = [NSStackView stackViewWithViews:@[title, detail, actions]];
    panel.translatesAutoresizingMaskIntoConstraints = NO;
    panel.orientation = NSUserInterfaceLayoutOrientationVertical;
    panel.alignment = NSLayoutAttributeLeading;
    panel.spacing = 14;
    [overlay addSubview:panel];
    [contentView addSubview:overlay positioned:NSWindowAbove relativeTo:self.webView];
    [NSLayoutConstraint activateConstraints:@[
        [overlay.leadingAnchor constraintEqualToAnchor:contentView.leadingAnchor],
        [overlay.trailingAnchor constraintEqualToAnchor:contentView.trailingAnchor],
        [overlay.topAnchor constraintEqualToAnchor:contentView.topAnchor],
        [overlay.bottomAnchor constraintEqualToAnchor:contentView.bottomAnchor],
        [panel.centerXAnchor constraintEqualToAnchor:overlay.centerXAnchor],
        [panel.centerYAnchor constraintEqualToAnchor:overlay.centerYAnchor],
        [panel.widthAnchor constraintLessThanOrEqualToConstant:520],
        [panel.leadingAnchor constraintGreaterThanOrEqualToAnchor:overlay.leadingAnchor constant:24],
        [panel.trailingAnchor constraintLessThanOrEqualToAnchor:overlay.trailingAnchor constant:-24],
    ]];
    overlay.hidden = YES;
    self.navigationRecoveryView = overlay;
    return overlay;
}

- (void)beginNavigationWatchdog {
    self.navigationGeneration += 1;
    NSUInteger generation = self.navigationGeneration;
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (self == nil || generation != self.navigationGeneration) return;
        [self showNavigationFailure:@"页面载入没有完成。后台任务不会因此取消，可重新打开上一个页面。"];
    });
}

- (void)cancelNavigationWatchdog {
    self.navigationGeneration += 1;
}

- (void)hideNavigationFailure {
    self.navigationRecoveryView.hidden = YES;
    self.navigationFailureVisible = NO;
}

- (void)showNavigationFailure:(NSString *)detail {
    if (self.webView == nil || self.appOrigin == nil) return;
    NSView *recoveryView = [self ensureNavigationRecoveryView];
    if (recoveryView == nil) return;
    self.navigationFailureVisible = YES;
    self.navigationRecoveryDetail.stringValue = detail ?: @"页面暂时无法显示。";
    recoveryView.hidden = NO;
    [self syncWorkspaceTitlebarControlsForURL:nil];
    [self.window makeFirstResponder:recoveryView];
    [self presentMainWindowIfNeeded];
}

- (void)loadRecoveryURL:(NSURL *)url {
    if (![self isSafeAppURL:url]) return;
    self.navigationRecoveryDetail.stringValue = @"正在重新打开页面…";
    [self beginNavigationWatchdog];
    [self.webView loadRequest:[NSURLRequest requestWithURL:url]];
}

- (void)recoverLastSafePage:(id)sender {
    [self loadRecoveryURL:self.lastSafeURL ?: self.appOrigin];
}

- (void)recoverWorkspace:(id)sender {
    [self loadRecoveryURL:[self.appOrigin URLByAppendingPathComponent:@"optchat"]];
}

- (NSString *)visibleRootHealthScript {
    return @"(()=>{const path=location.pathname;const selector=path==='/settings'?'.setup-card':(['/optchat','/optdesk'].includes(path)?'[data-workspace-shell]':(path==='/'?'body.login-page':'main'));const root=document.querySelector(selector);if(!root)return {ready:false,selector,reason:'missing'};const style=getComputedStyle(root);const rect=root.getBoundingClientRect();const geometry=root.getClientRects().length>0&&rect.width>80&&rect.height>80&&rect.bottom>0&&rect.right>0&&rect.top<innerHeight&&rect.left<innerWidth;const painted=style.display!=='none'&&style.visibility!=='hidden'&&style.visibility!=='collapse'&&Number(style.opacity)>0.01;const staged=root.dataset.initializing==='true'&&geometry;const visible=geometry&&(painted||staged);return {ready:['interactive','complete'].includes(document.readyState),textLength:((root.innerText||root.textContent)||'').trim().length,width:rect.width,height:rect.height,visible,staged,selector};})()";
}

- (void)scheduleMainPresentationRetryForGeneration:(NSUInteger)generation
                                           attempt:(NSUInteger)attempt
                                          deadline:(NSTimeInterval)deadline {
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(presentationRetryInterval * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (self == nil || generation != self.navigationGeneration) return;
        [self verifyMainPresentationForGeneration:generation attempt:attempt deadline:deadline];
    });
}

- (void)failMainPresentationForGeneration:(NSUInteger)generation message:(NSString *)message {
    if (generation != self.navigationGeneration) return;
    [self cancelNavigationWatchdog];
    [self showNavigationFailure:message];
}

- (void)completeMainPresentationForWebView:(WKWebView *)webView generation:(NSUInteger)generation {
    if (generation != self.navigationGeneration || webView != self.webView) return;
    [self cancelNavigationWatchdog];
    if ([self isSafeAppURL:webView.URL]) self.lastSafeURL = webView.URL;
    [self hideNavigationFailure];
    [self.window makeFirstResponder:webView];
}

- (void)verifyMainPresentationForGeneration:(NSUInteger)generation
                                     attempt:(NSUInteger)attempt
                                    deadline:(NSTimeInterval)deadline {
    WKWebView *mainView = self.webView;
    if (mainView == nil || generation != self.navigationGeneration) return;
    __weak typeof(self) weakSelf = self;
    [mainView evaluateJavaScript:[self visibleRootHealthScript] completionHandler:^(id result, NSError *error) {
        __strong typeof(weakSelf) self = weakSelf;
        if (self == nil || generation != self.navigationGeneration || mainView != self.webView) return;
        NSDictionary *health = [result isKindOfClass:NSDictionary.class] ? result : nil;
        BOOL healthy = error == nil && [health[@"ready"] boolValue] && [health[@"visible"] boolValue]
            && [health[@"textLength"] integerValue] > 0 && [health[@"width"] doubleValue] > 80 && [health[@"height"] doubleValue] > 80;
        if (!healthy) {
            BOOL withinDeadline = NSProcessInfo.processInfo.systemUptime < deadline;
            OptionHelperPresentationDecision decision = OptionHelperPresentationDecisionForAttempt(NO, NO, attempt, withinDeadline);
            if (decision == OptionHelperPresentationDecisionRetry) {
                [self scheduleMainPresentationRetryForGeneration:generation attempt:attempt + 1 deadline:deadline];
            } else {
                [self failMainPresentationForGeneration:generation
                                                 message:@"页面内容没有正确呈现。后台任务不会因此取消，可重新打开上一个页面。"];
            }
            return;
        }
        // A watchdog recovery overlay is above WKWebView.  Remove it after
        // the DOM health gate passes so the snapshot does not fail simply
        // because the healthy page is still occluded.  The final failure path
        // restores the native recovery surface when a snapshot truly fails.
        self.navigationRecoveryView.hidden = YES;
        [self presentMainWindowIfNeeded];
        WKSnapshotConfiguration *snapshotConfiguration = [[WKSnapshotConfiguration alloc] init];
        snapshotConfiguration.rect = mainView.bounds;
        snapshotConfiguration.snapshotWidth = @480;
        [mainView takeSnapshotWithConfiguration:snapshotConfiguration completionHandler:^(NSImage *snapshot, NSError *snapshotError) {
            if (generation != self.navigationGeneration || mainView != self.webView) return;
            BOOL snapshotReady = snapshotError == nil && snapshot != nil && snapshot.size.width > 1 && snapshot.size.height > 1;
            BOOL withinDeadline = NSProcessInfo.processInfo.systemUptime < deadline;
            OptionHelperPresentationDecision decision = OptionHelperPresentationDecisionForAttempt(YES, snapshotReady, attempt, withinDeadline);
            if (decision == OptionHelperPresentationDecisionReady) {
                [self completeMainPresentationForWebView:mainView generation:generation];
            } else if (decision == OptionHelperPresentationDecisionRetry) {
                [self scheduleMainPresentationRetryForGeneration:generation attempt:attempt + 1 deadline:deadline];
            } else {
                [self failMainPresentationForGeneration:generation
                                                 message:@"页面没有生成可见画面。后台任务不会因此取消，可重新打开上一个页面。"];
            }
        }];
    }];
}

- (NSView *)ensureSettingsRecoveryViewForContentView:(NSView *)contentView relativeTo:(WKWebView *)webView {
    if (self.settingsRecoveryView != nil) return self.settingsRecoveryView;
    NSView *overlay = [[NSView alloc] initWithFrame:NSZeroRect];
    overlay.translatesAutoresizingMaskIntoConstraints = NO;
    overlay.wantsLayer = YES;
    overlay.layer.backgroundColor = NSColor.windowBackgroundColor.CGColor;
    overlay.accessibilityLabel = @"OptionHelper设置中心状态";

    NSTextField *title = [NSTextField labelWithString:@"正在打开设置中心"];
    title.font = [NSFont systemFontOfSize:20 weight:NSFontWeightSemibold];
    NSTextField *detail = [NSTextField wrappingLabelWithString:@"正在确认设置页面已完整呈现。"];
    detail.font = [NSFont systemFontOfSize:14];
    detail.textColor = NSColor.secondaryLabelColor;
    detail.maximumNumberOfLines = 0;
    self.settingsRecoveryDetail = detail;
    NSButton *retry = [NSButton buttonWithTitle:@"重新打开设置中心" target:self action:@selector(retrySettingsCenter:)];
    retry.bezelStyle = NSBezelStyleRounded;
    NSButton *close = [NSButton buttonWithTitle:@"返回工作台" target:self action:@selector(closeSettingsCenter:)];
    close.bezelStyle = NSBezelStyleRounded;
    NSStackView *actions = [NSStackView stackViewWithViews:@[retry, close]];
    actions.orientation = NSUserInterfaceLayoutOrientationHorizontal;
    actions.alignment = NSLayoutAttributeCenterY;
    actions.spacing = 10;
    NSStackView *panel = [NSStackView stackViewWithViews:@[title, detail, actions]];
    panel.translatesAutoresizingMaskIntoConstraints = NO;
    panel.orientation = NSUserInterfaceLayoutOrientationVertical;
    panel.alignment = NSLayoutAttributeLeading;
    panel.spacing = 14;
    [overlay addSubview:panel];
    [contentView addSubview:overlay positioned:NSWindowAbove relativeTo:webView];
    [NSLayoutConstraint activateConstraints:@[
        [overlay.leadingAnchor constraintEqualToAnchor:contentView.leadingAnchor],
        [overlay.trailingAnchor constraintEqualToAnchor:contentView.trailingAnchor],
        [overlay.topAnchor constraintEqualToAnchor:contentView.topAnchor],
        [overlay.bottomAnchor constraintEqualToAnchor:contentView.bottomAnchor],
        [panel.centerXAnchor constraintEqualToAnchor:overlay.centerXAnchor],
        [panel.centerYAnchor constraintEqualToAnchor:overlay.centerYAnchor],
        [panel.widthAnchor constraintLessThanOrEqualToConstant:520],
        [panel.leadingAnchor constraintGreaterThanOrEqualToAnchor:overlay.leadingAnchor constant:24],
        [panel.trailingAnchor constraintLessThanOrEqualToAnchor:overlay.trailingAnchor constant:-24],
    ]];
    self.settingsRecoveryView = overlay;
    return overlay;
}

- (void)beginSettingsNavigationWatchdog {
    self.settingsNavigationGeneration += 1;
    NSUInteger generation = self.settingsNavigationGeneration;
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        __strong typeof(weakSelf) self = weakSelf;
        if (self == nil || generation != self.settingsNavigationGeneration) return;
        [self showSettingsFailure:@"设置页面载入没有完成。工作台和后台任务仍保持原状。"];
    });
}

- (void)cancelSettingsNavigationWatchdog {
    self.settingsNavigationGeneration += 1;
}

- (void)showSettingsFailure:(NSString *)detail {
    self.settingsRecoveryDetail.stringValue = detail ?: @"设置页面暂时无法显示。";
    self.settingsRecoveryView.hidden = NO;
    [self.settingsWindow makeFirstResponder:self.settingsRecoveryView];
}

- (void)hideSettingsFailure {
    self.settingsRecoveryView.hidden = YES;
    [self.settingsWindow makeFirstResponder:self.settingsWebView];
}

- (void)showSettingsCenter:(NSURLRequest *)request {
    NSURL *url = request.URL;
    if (![self isSafeAppURL:url] || ![url.path isEqualToString:@"/settings"] || self.webView == nil) return;
    [self.webView evaluateJavaScript:OptionHelperSettingsPresentationScript(url) completionHandler:nil];
}

- (void)retrySettingsCenter:(id)sender {
    NSURL *url = [self isSafeAppURL:self.settingsWebView.URL] && [self.settingsWebView.URL.path isEqualToString:@"/settings"]
        ? self.settingsWebView.URL
        : [self.appOrigin URLByAppendingPathComponent:@"settings"];
    [self showSettingsCenter:[NSURLRequest requestWithURL:url]];
}

- (void)closeSettingsCenter:(id)sender {
    [self cancelSettingsNavigationWatchdog];
    [self.settingsWindow orderOut:nil];
    [self.window makeKeyAndOrderFront:nil];
    [self.window makeFirstResponder:self.webView];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)verifySettingsPresentationForGeneration:(NSUInteger)generation {
    WKWebView *settingsView = self.settingsWebView;
    if (settingsView == nil) return;
    __weak typeof(self) weakSelf = self;
    [settingsView evaluateJavaScript:[self visibleRootHealthScript] completionHandler:^(id result, NSError *error) {
        __strong typeof(weakSelf) self = weakSelf;
        if (self == nil || generation != self.settingsNavigationGeneration || settingsView != self.settingsWebView) return;
        NSDictionary *health = [result isKindOfClass:NSDictionary.class] ? result : nil;
        BOOL healthy = error == nil && [health[@"ready"] boolValue] && [health[@"visible"] boolValue]
            && [health[@"textLength"] integerValue] > 0 && [health[@"width"] doubleValue] > 80 && [health[@"height"] doubleValue] > 80;
        if (!healthy) {
            [self cancelSettingsNavigationWatchdog];
            [self showSettingsFailure:@"设置页面结构已载入，但可见内容没有正确呈现。"];
            return;
        }
        WKSnapshotConfiguration *snapshotConfiguration = [[WKSnapshotConfiguration alloc] init];
        snapshotConfiguration.rect = settingsView.bounds;
        snapshotConfiguration.snapshotWidth = @480;
        [settingsView takeSnapshotWithConfiguration:snapshotConfiguration completionHandler:^(NSImage *snapshot, NSError *snapshotError) {
            if (generation != self.settingsNavigationGeneration || settingsView != self.settingsWebView) return;
            [self cancelSettingsNavigationWatchdog];
            if (snapshotError != nil || snapshot == nil || snapshot.size.width <= 1 || snapshot.size.height <= 1) {
                [self showSettingsFailure:@"设置页面没有生成可见画面。工作台仍保持原状，可重试或返回。"];
                return;
            }
            [self hideSettingsFailure];
        }];
    }];
}

- (BOOL)isCancelledNavigationError:(NSError *)error {
    return [error.domain isEqualToString:NSURLErrorDomain] && error.code == NSURLErrorCancelled;
}

- (void)webView:(WKWebView *)webView didStartProvisionalNavigation:(WKNavigation *)navigation {
    [self cancelNativeDialogsForWebView:webView];
    [self cancelNativeDownloadsForWebView:webView];
    if (webView == self.settingsWebView) {
        [self beginSettingsNavigationWatchdog];
        return;
    }
    if (webView != self.webView) return;
    [self beginNavigationWatchdog];
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    if (webView == self.settingsWebView) {
        [self verifySettingsPresentationForGeneration:self.settingsNavigationGeneration];
        return;
    }
    if (webView != self.webView) return;
    [self syncUIScaleToPage];
    [self ensureTitlebarControlsForWindow:self.window];
    [self syncWorkspaceTitlebarControlsForURL:webView.URL];
    [self cancelNavigationWatchdog];
    NSUInteger navigationToken = self.navigationGeneration;
    NSTimeInterval deadline = NSProcessInfo.processInfo.systemUptime + presentationReadyTimeout;
    [self verifyMainPresentationForGeneration:navigationToken attempt:0 deadline:deadline];
}

- (void)webView:(WKWebView *)webView didCommitNavigation:(WKNavigation *)navigation {
    if (webView != self.webView) return;
    [self syncUIScaleToPage];
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (webView == self.settingsWebView && ![self isCancelledNavigationError:error]) {
        [self cancelSettingsNavigationWatchdog];
        [self showSettingsFailure:@"设置页面载入失败。工作台和后台任务仍保持原状。"];
        return;
    }
    if (webView != self.webView || [self isCancelledNavigationError:error]) return;
    [self cancelNavigationWatchdog];
    [self showNavigationFailure:@"页面载入失败。后台任务不会因此取消，可重新打开上一个页面。"];
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (webView == self.settingsWebView && ![self isCancelledNavigationError:error]) {
        [self cancelSettingsNavigationWatchdog];
        [self showSettingsFailure:@"设置页面连接未能建立。请确认应用服务仍在运行后重试。"];
        return;
    }
    if (webView != self.webView || [self isCancelledNavigationError:error]) return;
    [self cancelNavigationWatchdog];
    [self showNavigationFailure:@"页面连接未能建立。请确认应用服务仍在运行后重试。"];
}

- (void)webViewWebContentProcessDidTerminate:(WKWebView *)webView {
    [self cancelNativeDialogsForWebView:webView];
    [self cancelNativeDownloadsForWebView:webView];
    if (webView == self.settingsWebView) {
        [self cancelSettingsNavigationWatchdog];
        [self showSettingsFailure:@"设置页面进程已结束。工作台和后台任务仍保持原状。"];
        return;
    }
    if (webView != self.webView) return;
    [self cancelNavigationWatchdog];
    [self showNavigationFailure:@"页面进程已结束。任务和后台计算仍由应用服务保存。"];
}

- (BOOL)isPayoffImageDownloadURL:(NSURL *)url {
    if (url == nil || self.appOrigin == nil) return NO;
    BOOL sameOrigin = [url.scheme isEqualToString:self.appOrigin.scheme]
        && [url.host isEqualToString:self.appOrigin.host]
        && [url.port isEqualToNumber:self.appOrigin.port];
    NSRegularExpression *route = [NSRegularExpression regularExpressionWithPattern:@"^/api/tasks/[A-Za-z0-9._:-]{1,160}/payoff-images/[A-Za-z0-9._:-]{1,160}\\.svg$" options:0 error:nil];
    return sameOrigin && [self isReportDownloadURL:url]
        && [route numberOfMatchesInString:url.path options:0 range:NSMakeRange(0, url.path.length)] == 1;
}

- (BOOL)isAllowedReportArtifactURL:(NSURL *)url {
    if (url == nil || self.appOrigin == nil) return NO;
    BOOL sameOrigin = [url.scheme isEqualToString:self.appOrigin.scheme]
        && [url.host isEqualToString:self.appOrigin.host]
        && ((url.port == nil && self.appOrigin.port == nil) || [url.port isEqualToNumber:self.appOrigin.port]);
    if (!sameOrigin || ![url.path hasPrefix:@"/api/reports/"] || ([url.path rangeOfString:@"/artifacts/"].location == NSNotFound && [url.path rangeOfString:@"/document-artifacts/"].location == NSNotFound)) return NO;
    NSArray<NSURLQueryItem *> *queryItems = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO].queryItems;
    for (NSURLQueryItem *item in queryItems ?: @[]) {
        if (![item.name isEqualToString:@"download"] || ![item.value isEqualToString:@"1"]) return NO;
    }
    return YES;
}

- (BOOL)isAllowedReportEditorURL:(NSURL *)url {
    if (url == nil || self.appOrigin == nil) return NO;
    if (![url.scheme isEqualToString:self.appOrigin.scheme] || ![url.host isEqualToString:self.appOrigin.host]
        || !((url.port == nil && self.appOrigin.port == nil) || [url.port isEqualToNumber:self.appOrigin.port])
        || url.query.length > 0) return NO;
    NSRegularExpression *route = [NSRegularExpression regularExpressionWithPattern:@"^/reports/[A-Za-z0-9][A-Za-z0-9_-]{0,127}/edit$" options:0 error:nil];
    return [route numberOfMatchesInString:url.path options:0 range:NSMakeRange(0, url.path.length)] == 1;
}

- (BOOL)isReportDownloadURL:(NSURL *)url {
    if (url == nil) return NO;
    for (NSURLQueryItem *item in [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO].queryItems ?: @[]) {
        if ([item.name isEqualToString:@"download"] && [item.value isEqualToString:@"1"]) return YES;
    }
    return NO;
}

- (void)showReportDownloadFailure:(NSString *)detail {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleWarning;
    alert.messageText = @"报告下载未完成";
    alert.informativeText = detail.length > 0 ? detail : @"未收到报告文件。";
    if (self.window != nil) [alert beginSheetModalForWindow:self.window completionHandler:nil];
    else [alert runModal];
}

- (OptionHelperNativeDownloadKind)nativeDownloadKindForURL:(NSURL *)url {
    if ([url.scheme.lowercaseString isEqualToString:@"blob"]) {
        NSURL *origin = [NSURL URLWithString:[url.absoluteString substringFromIndex:5]];
        return [self nativeDialogURLIsSameOrigin:origin] ? OptionHelperNativeDownloadBlob : OptionHelperNativeDownloadNone;
    }
    if (![self nativeDialogURLIsSameOrigin:url]) return OptionHelperNativeDownloadNone;
    NSString *encoded = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO].percentEncodedPath.lowercaseString;
    for (NSString *escape in @[@"%2e", @"%2f", @"%5c", @"%25"]) {
        if ([encoded containsString:escape]) return OptionHelperNativeDownloadNone;
    }
    for (NSString *part in url.path.pathComponents) {
        if ([part isEqualToString:@"."] || [part isEqualToString:@".."]) return OptionHelperNativeDownloadNone;
    }
    if (url.fragment.length > 0) return OptionHelperNativeDownloadNone;
    NSString *identifier = @"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}";
    NSString *attachment = [NSString stringWithFormat:@"^/api/tasks/%@/attachments/%@$", identifier, identifier];
    NSString *asset = [NSString stringWithFormat:@"^/api/assets/%@/download$", identifier];
    if (url.query.length == 0) {
        if ([url.path rangeOfString:attachment options:NSRegularExpressionSearch].location != NSNotFound) return OptionHelperNativeDownloadAttachment;
        if ([url.path rangeOfString:asset options:NSRegularExpressionSearch].location != NSNotFound) return OptionHelperNativeDownloadData;
    }
    NSArray<NSURLQueryItem *> *items = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:NO].queryItems;
    if ([self isPayoffImageDownloadURL:url] && items.count == 1) return OptionHelperNativeDownloadPayoff;
    return OptionHelperNativeDownloadNone;
}

- (NSString *)nativeDownloadFilename:(NSString *)suggestedFilename kind:(OptionHelperNativeDownloadKind)kind {
    NSString *candidate = [suggestedFilename stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    NSMutableCharacterSet *forbidden = [NSCharacterSet.controlCharacterSet mutableCopy];
    [forbidden addCharactersInString:@"/\\:%\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"];
    if (candidate.length == 0 || candidate.length > 160 || [candidate hasPrefix:@"."]
        || [candidate rangeOfCharacterFromSet:forbidden].location != NSNotFound) return nil;
    NSString *extension = candidate.pathExtension.lowercaseString;
    NSSet<NSString *> *allowed = nil;
    switch (kind) {
        case OptionHelperNativeDownloadAttachment:
            allowed = [NSSet setWithArray:@[@"pdf", @"docx", @"xlsx", @"xls", @"pptx", @"rtf", @"odt", @"ods", @"odp",
                @"txt", @"md", @"markdown", @"csv", @"tsv", @"json", @"jsonl", @"xml", @"yaml", @"yml", @"log", @"eml",
                @"html", @"htm", @"png", @"jpg", @"jpeg", @"webp", @"gif", @"bmp", @"tif", @"tiff",
                @"mov", @"mp4", @"m4v", @"webm", @"py", @"js", @"ts", @"jsx", @"tsx", @"sql", @"r", @"css", @"toml", @"ini", @"srt", @"vtt"]];
            break;
        case OptionHelperNativeDownloadData: allowed = [NSSet setWithArray:@[@"csv", @"json"]]; break;
        case OptionHelperNativeDownloadPayoff: allowed = [NSSet setWithObject:@"svg"]; break;
        case OptionHelperNativeDownloadBlob: allowed = [NSSet setWithArray:@[@"csv", @"json", @"svg"]]; break;
        default: return nil;
    }
    return [allowed containsObject:extension] ? candidate : nil;
}

- (BOOL)isTrustedNativeDownloadSource:(WKWebView *)source {
    return source == self.webView && [self isSafeAppURL:source.URL]
        && [self nativeDialogURLIsSameOrigin:source.URL] && [self nativeDialogWindowForWebView:source] != nil;
}

- (BOOL)nativeDownload:(OptionHelperNativeDownload *)item matchesURL:(NSURL *)url {
    return item != nil && !item.finished && [self isTrustedNativeDownloadSource:item.sourceView]
        && [item.sourceView.URL isEqual:item.sourceURL] && [url isEqual:item.requestURL]
        && [self nativeDownloadKindForURL:url] == item.kind;
}

- (void)finishNativeDownload:(OptionHelperNativeDownload *)item cancel:(BOOL)cancel {
    if (item == nil || item.finished) return;
    item.finished = YES;
    [self.nativeDownloads removeObjectForKey:item.download];
    [item.destinationDialog cancel];
    item.destinationDialog = nil;
    if (cancel) [item.download cancel:nil];
    if (item.stagingURL != nil) [NSFileManager.defaultManager removeItemAtURL:item.stagingURL error:nil];
}

- (void)cancelNativeDownloadsForWebView:(WKWebView *)source {
    for (OptionHelperNativeDownload *item in self.nativeDownloads.objectEnumerator.allObjects) {
        if (source == nil || item.sourceView == source) [self finishNativeDownload:item cancel:YES];
    }
}

- (void)registerNativeDownload:(WKDownload *)download webView:(WKWebView *)source requestURL:(NSURL *)url {
    OptionHelperNativeDownloadKind kind = [self nativeDownloadKindForURL:url];
    if ([self.nativeDownloads objectForKey:download] != nil) return;
    if (![self isTrustedNativeDownloadSource:source] || kind == OptionHelperNativeDownloadNone) {
        [download cancel:nil];
        return;
    }
    OptionHelperNativeDownload *item = [OptionHelperNativeDownload new];
    item.sourceView = source; item.sourceURL = source.URL; item.requestURL = url; item.kind = kind; item.download = download;
    if (self.nativeDownloads == nil) self.nativeDownloads = [NSMapTable strongToStrongObjectsMapTable];
    [self.nativeDownloads setObject:item forKey:download];
    download.delegate = self;
}

- (void)showDataAssetDownloadFailure:(NSString *)detail {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleWarning;
    alert.messageText = @"下载未完成";
    alert.informativeText = detail.length > 0 ? detail : @"未收到数据文件。";
    if (self.window != nil) [alert beginSheetModalForWindow:self.window completionHandler:nil];
    else [alert runModal];
}

- (NSString *)reportDownloadFilename:(NSURL *)url {
    NSString *raw = url.lastPathComponent.stringByRemovingPercentEncoding ?: url.lastPathComponent;
    NSString *lower = raw.lowercaseString;
    NSString *suffix = @"";
    for (NSString *extension in @[@".pdf", @".html", @".docx"]) {
        if ([lower hasSuffix:extension]) { suffix = extension; break; }
    }
    if (url.fragment.length > 0) {
        NSURLComponents *fragmentComponents = [NSURLComponents componentsWithString:
            [@"https://optionhelper.invalid/?" stringByAppendingString:url.fragment]];
        NSString *publicName = nil;
        for (NSURLQueryItem *item in fragmentComponents.queryItems ?: @[]) {
            if ([item.name isEqualToString:@"display_name"]) {
                publicName = item.value;
                break;
            }
        }
        if (publicName.length > 0 && publicName.length <= 160) {
            NSString *cleaned = [[publicName componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet]
                componentsJoinedByString:@" "];
            cleaned = [[[cleaned stringByReplacingOccurrencesOfString:@"/" withString:@"-"]
                stringByReplacingOccurrencesOfString:@"\\" withString:@"-"]
                stringByReplacingOccurrencesOfString:@":" withString:@"-"];
            cleaned = [cleaned stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            if (cleaned.length > 0) {
                return suffix.length == 0 || [cleaned.lowercaseString hasSuffix:suffix]
                    ? cleaned
                    : [cleaned stringByAppendingString:suffix];
            }
        }
    }
    if ([lower containsString:@"multicard"]) return [@"多结构研究简报" stringByAppendingString:suffix];
    if ([lower containsString:@"multireport"]) return [@"多结构完整研究报告" stringByAppendingString:suffix];
    return raw;
}

- (BOOL)cookie:(NSHTTPCookie *)cookie appliesToURL:(NSURL *)url {
    NSString *host = url.host.lowercaseString;
    NSString *domain = cookie.domain.lowercaseString;
    if (host.length == 0 || domain.length == 0) return NO;
    BOOL domainMatches = NO;
    if ([domain hasPrefix:@"."]) {
        NSString *suffix = [domain substringFromIndex:1];
        domainMatches = [host isEqualToString:suffix] || [host hasSuffix:[@"." stringByAppendingString:suffix]];
    } else {
        domainMatches = [host isEqualToString:domain];
    }
    NSString *path = cookie.path.length > 0 ? cookie.path : @"/";
    BOOL pathMatches = [url.path isEqualToString:path]
        || ([url.path hasPrefix:path]
            && ([path hasSuffix:@"/"] || (url.path.length > path.length && [url.path characterAtIndex:path.length] == '/')));
    BOOL schemeAllowsCookie = !cookie.secure || [url.scheme.lowercaseString isEqualToString:@"https"];
    return domainMatches && pathMatches && schemeAllowsCookie;
}

- (void)downloadReportArtifact:(NSURLRequest *)request {
    if (request.URL == nil || self.webView == nil || self.window == nil) return;
    NSSavePanel *panel = [NSSavePanel savePanel];
    panel.canCreateDirectories = YES;
    panel.nameFieldStringValue = [self reportDownloadFilename:request.URL];
    __weak typeof(self) weakSelf = self;
    [panel beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
        if (response != NSModalResponseOK || panel.URL == nil) return;
        NSURL *destination = panel.URL;
        OptionHelperAppDelegate *strongSelf = weakSelf;
        if (strongSelf == nil) return;
        [strongSelf.webView.configuration.websiteDataStore.httpCookieStore getAllCookies:^(NSArray<NSHTTPCookie *> *cookies) {
            NSMutableURLRequest *authorized = [request mutableCopy];
            NSURLComponents *requestComponents = [NSURLComponents componentsWithURL:request.URL resolvingAgainstBaseURL:NO];
            requestComponents.fragment = nil;
            if (requestComponents.URL != nil) authorized.URL = requestComponents.URL;
            NSMutableArray<NSHTTPCookie *> *applicableCookies = [NSMutableArray array];
            for (NSHTTPCookie *cookie in cookies) {
                if ([strongSelf cookie:cookie appliesToURL:authorized.URL]) [applicableCookies addObject:cookie];
            }
            NSDictionary<NSString *, NSString *> *headers = [NSHTTPCookie requestHeaderFieldsWithCookies:applicableCookies];
            [headers enumerateKeysAndObjectsUsingBlock:^(NSString *name, NSString *value, BOOL *stop) {
                [authorized setValue:value forHTTPHeaderField:name];
            }];
            NSURLSessionConfiguration *sessionConfiguration = [NSURLSessionConfiguration ephemeralSessionConfiguration];
            sessionConfiguration.HTTPShouldSetCookies = NO;
            OptionHelperReportDownloadDelegate *sessionDelegate = [[OptionHelperReportDownloadDelegate alloc] init];
            sessionDelegate.allowsURL = ^BOOL(NSURL *redirectedURL) {
                OptionHelperAppDelegate *current = weakSelf;
                return current != nil && [current isAllowedReportArtifactURL:redirectedURL];
            };
            NSURLSession *session = [NSURLSession sessionWithConfiguration:sessionConfiguration delegate:sessionDelegate delegateQueue:nil];
            NSURLSessionDownloadTask *task = [session downloadTaskWithRequest:authorized
                completionHandler:^(NSURL *temporaryURL, NSURLResponse *response, NSError *error) {
                    [session finishTasksAndInvalidate];
                    NSHTTPURLResponse *httpResponse = [response isKindOfClass:NSHTTPURLResponse.class]
                        ? (NSHTTPURLResponse *)response
                        : nil;
                    NSString *mimeType = response.MIMEType.lowercaseString ?: @"";
                    NSSet<NSString *> *allowedMIMETypes = [NSSet setWithArray:
                        @[@"text/html", @"application/xhtml+xml", @"application/pdf",
                          @"application/vnd.openxmlformats-officedocument.wordprocessingml.document"]];
                    NSNumber *fileSize = nil;
                    if (temporaryURL != nil) [temporaryURL getResourceValue:&fileSize forKey:NSURLFileSizeKey error:nil];
                    NSString *validationError = error.localizedDescription;
                    if (validationError == nil && httpResponse == nil) {
                        validationError = @"报告服务未返回HTTP响应。";
                    } else if (validationError == nil && ![strongSelf isAllowedReportArtifactURL:httpResponse.URL]) {
                        validationError = @"报告服务跳转到了不受信任的位置。";
                    } else if (validationError == nil && (httpResponse.statusCode < 200 || httpResponse.statusCode >= 300)) {
                        validationError = [NSString stringWithFormat:@"报告服务返回HTTP %ld。", (long)httpResponse.statusCode];
                    } else if (validationError == nil && ![allowedMIMETypes containsObject:mimeType]) {
                        validationError = @"报告服务返回了不受支持的文件类型。";
                    } else if (validationError == nil && (temporaryURL == nil || fileSize.unsignedLongLongValue == 0)) {
                        validationError = @"报告文件为空。";
                    }
                    NSString *saveError = validationError;
                    if (saveError == nil && temporaryURL != nil) {
                        // Consume the temporary file before URLSession removes it.
                        NSError *fileError = nil;
                        NSData *contents = [NSData dataWithContentsOfURL:temporaryURL options:NSDataReadingMappedIfSafe error:&fileError];
                        if (contents != nil) {
                            [contents writeToURL:destination options:NSDataWritingAtomic error:&fileError];
                        }
                        saveError = fileError.localizedDescription;
                    }
                    if (saveError != nil) {
                        dispatch_async(dispatch_get_main_queue(), ^{
                            [weakSelf showReportDownloadFailure:saveError];
                        });
                    }
                }];
            [task resume];
        }];
    }];
}

- (void)showReportPreview:(NSURLRequest *)request configuration:(WKWebViewConfiguration *)configuration {
    // Reuse the window geometry, but never expose a previous document while
    // WebKit is loading a different report or switching into the editor.
    WKWebView *previous = self.reportPreviewWebView;
    if (!previous || previous.isLoading || ![previous.URL isEqual:request.URL]) {
        if (previous) {
            [self cancelNativeDialogsForWebView:previous];
            [self cancelNativeDownloadsForWebView:previous];
            previous.navigationDelegate = nil;
            previous.UIDelegate = nil;
            [previous stopLoading];
        }
        WKWebViewConfiguration *isolatedConfiguration = [[WKWebViewConfiguration alloc] init];
        isolatedConfiguration.websiteDataStore = configuration.websiteDataStore;
        isolatedConfiguration.preferences.javaScriptCanOpenWindowsAutomatically = NO;
        self.reportPreviewWebView = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:isolatedConfiguration];
        self.reportPreviewWebView.navigationDelegate = self;
        self.reportPreviewWebView.UIDelegate = self;
        self.reportPreviewWebView.allowsMagnification = YES;
    }
    if (!self.reportPreviewWindow) {
        self.reportPreviewWindow = [[OptionHelperWindow alloc] initWithContentRect:NSMakeRect(0, 0, 980, 760)
                                                               styleMask:(NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable)
                                                                 backing:NSBackingStoreBuffered
                                                                   defer:NO];
        self.reportPreviewWindow.title = @"OptionHelper报告预览";
        self.reportPreviewWindow.releasedWhenClosed = NO;
        self.reportPreviewWindow.delegate = self;
        [self.reportPreviewWindow center];
    }
    if (self.reportPreviewWindow.contentView != self.reportPreviewWebView) {
        self.reportPreviewWindow.contentView = self.reportPreviewWebView;
    }
    self.reportWindowIsEditor = [self isAllowedReportEditorURL:request.URL];
    self.reportPreviewWindow.isReportPreview = !self.reportWindowIsEditor;
    self.reportPreviewWindow.title = self.reportWindowIsEditor ? @"OptionHelper报告编辑" : @"OptionHelper报告预览";
    [self.reportPreviewWebView loadRequest:request];
    [self.reportPreviewWindow makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (WKWebView *)webView:(WKWebView *)webView
 createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
    forNavigationAction:(WKNavigationAction *)navigationAction
         windowFeatures:(WKWindowFeatures *)windowFeatures {
    if (navigationAction.targetFrame != nil) return nil;
    if (webView == self.webView && navigationAction.sourceFrame.isMainFrame
        && [self isAllowedReportEditorURL:navigationAction.request.URL]) {
        [self showReportPreview:navigationAction.request configuration:configuration];
        return nil;
    }
    if (![self isAllowedReportArtifactURL:navigationAction.request.URL]) {
        NSBeep();
        return nil;
    }
    if ([self isReportDownloadURL:navigationAction.request.URL]) {
        [self downloadReportArtifact:navigationAction.request];
        return nil;
    }
    [self showReportPreview:navigationAction.request configuration:configuration];
    return nil;
}

- (BOOL)nativeDialogURLIsSameOrigin:(NSURL *)url {
    return url != nil && self.appOrigin != nil && url.user == nil && url.password == nil
        && [url.scheme isEqualToString:self.appOrigin.scheme]
        && [url.host isEqualToString:self.appOrigin.host]
        && ((url.port == nil && self.appOrigin.port == nil) || [url.port isEqualToNumber:self.appOrigin.port]);
}

- (BOOL)isTrustedNativeDialogSource:(WKWebView *)source frame:(WKFrameInfo *)frame {
    BOOL ownedMain = source == self.webView && [self isSafeAppURL:source.URL];
    BOOL ownedEditor = source == self.reportPreviewWebView && self.reportWindowIsEditor
        && [self isAllowedReportEditorURL:source.URL];
    if ((!ownedMain && !ownedEditor) || ![self nativeDialogURLIsSameOrigin:source.URL]
        || ![self nativeDialogURLIsSameOrigin:frame.request.URL]) return NO;
    WKSecurityOrigin *origin = frame.securityOrigin;
    NSInteger expectedPort = self.appOrigin.port != nil ? self.appOrigin.port.integerValue
        : ([self.appOrigin.scheme isEqualToString:@"https"] ? 443 : 80);
    if (![origin.protocol isEqualToString:self.appOrigin.scheme] || ![origin.host isEqualToString:self.appOrigin.host]
        || origin.port != expectedPort) return NO;
    NSURL *url = frame.request.URL;
    if ([self isSafeAppURL:url] || [self isAllowedReportEditorURL:url]) return YES;
    for (NSString *module in @[@"datafetcher", @"payoffer", @"pricer", @"backtester", @"reporter"]) {
        NSString *path = [NSString stringWithFormat:@"/capability/assets/pages/%@/%@.html", module, module];
        if ([url.path isEqualToString:path]) return YES;
    }
    return NO;
}

- (NSWindow *)nativeDialogWindowForWebView:(WKWebView *)source {
    NSWindow *window = source.window;
    BOOL ownedMain = source == self.webView && window == self.window;
    BOOL ownedEditor = source == self.reportPreviewWebView && window == self.reportPreviewWindow && self.reportWindowIsEditor;
    return (ownedMain || ownedEditor) && window.isVisible ? window : nil;
}

- (void)cancelNativeDialogsForWebView:(WKWebView *)source {
    for (OptionHelperNativeDialog *dialog in [self.nativeDialogs.allValues copy]) {
        if (source == nil || dialog.sourceView == source) [dialog cancel];
    }
}

- (void)webView:(WKWebView *)webView
runJavaScriptConfirmPanelWithMessage:(NSString *)message
initiatedByFrame:(WKFrameInfo *)frame
completionHandler:(void (^)(BOOL result))completionHandler {
    NSWindow *hostWindow = [self nativeDialogWindowForWebView:webView];
    if (![self isTrustedNativeDialogSource:webView frame:frame] || hostWindow == nil) {
        completionHandler(NO);
        return;
    }
    [self cancelNativeDialogsForWebView:webView];
    NSAlert *alert = [NSAlert new];
    alert.messageText = [message substringToIndex:MIN(message.length, 4000)];
    [alert addButtonWithTitle:@"确认"];
    NSButton *cancel = [alert addButtonWithTitle:@"取消"];
    cancel.keyEquivalent = @"\033";
    NSUUID *identity = [NSUUID UUID];
    OptionHelperNativeDialog *dialog = [OptionHelperNativeDialog new];
    dialog.sourceView = webView;
    dialog.sheetWindow = alert.window;
    NSURL *sourceURL = webView.URL;
    __weak typeof(self) weakSelf = self;
    __weak WKWebView *weakView = webView;
    dialog.completion = ^(BOOL accepted) {
        [weakSelf.nativeDialogs removeObjectForKey:identity];
        BOOL valid = weakView != nil && [weakView.URL isEqual:sourceURL]
            && [weakSelf isTrustedNativeDialogSource:weakView frame:frame];
        completionHandler(accepted && valid);
    };
    if (self.nativeDialogs == nil) self.nativeDialogs = [NSMutableDictionary dictionary];
    self.nativeDialogs[identity] = dialog;
    [alert beginSheetModalForWindow:hostWindow completionHandler:^(NSModalResponse response) {
        [dialog finish:response == NSAlertFirstButtonReturn];
    }];
}

- (void)webView:(WKWebView *)webView
runOpenPanelWithParameters:(WKOpenPanelParameters *)parameters
initiatedByFrame:(WKFrameInfo *)frame
completionHandler:(void (^)(NSArray<NSURL *> * _Nullable URLs))completionHandler {
    NSWindow *hostWindow = [self nativeDialogWindowForWebView:webView];
    if (![self isTrustedNativeDialogSource:webView frame:frame] || hostWindow == nil) {
        completionHandler(nil);
        return;
    }
    [self cancelNativeDialogsForWebView:webView];
    NSOpenPanel *panel = [NSOpenPanel openPanel];
    panel.canChooseFiles = YES;
    panel.canChooseDirectories = parameters.allowsDirectories;
    panel.allowsMultipleSelection = parameters.allowsMultipleSelection;
    panel.canCreateDirectories = NO;
    panel.resolvesAliases = YES;
    NSUUID *identity = [NSUUID UUID];
    OptionHelperNativeDialog *dialog = [OptionHelperNativeDialog new];
    dialog.sourceView = webView;
    dialog.sheetWindow = panel;
    NSURL *sourceURL = webView.URL;
    __weak typeof(self) weakSelf = self;
    __weak WKWebView *weakView = webView;
    dialog.completion = ^(BOOL accepted) {
        [weakSelf.nativeDialogs removeObjectForKey:identity];
        BOOL valid = weakView != nil && [weakView.URL isEqual:sourceURL]
            && [weakSelf isTrustedNativeDialogSource:weakView frame:frame];
        completionHandler(accepted && valid ? panel.URLs : nil);
    };
    if (self.nativeDialogs == nil) self.nativeDialogs = [NSMutableDictionary dictionary];
    self.nativeDialogs[identity] = dialog;
    [panel beginSheetModalForWindow:hostWindow completionHandler:^(NSModalResponse response) {
        [dialog finish:response == NSModalResponseOK];
    }];
}

- (void)webView:(WKWebView *)webView
 decidePolicyForNavigationAction:(WKNavigationAction *)navigationAction
 decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    NSURL *url = navigationAction.request.URL;
    OptionHelperNativeDownloadKind kind = [self nativeDownloadKindForURL:url];
    if (kind != OptionHelperNativeDownloadNone && (kind != OptionHelperNativeDownloadBlob || navigationAction.shouldPerformDownload)) {
        BOOL trusted = [self isTrustedNativeDownloadSource:webView]
            && [self isTrustedNativeDialogSource:webView frame:navigationAction.sourceFrame];
        decisionHandler(trusted ? WKNavigationActionPolicyDownload : WKNavigationActionPolicyCancel);
        return;
    }
    if (navigationAction.shouldPerformDownload && ![self isAllowedReportArtifactURL:url]) {
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    if (webView == self.webView && navigationAction.targetFrame.isMainFrame && [self isSafeAppURL:url] && [url.path isEqualToString:@"/settings"]) {
        [self showSettingsCenter:navigationAction.request];
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    if (webView == self.settingsWebView) {
        if ([self isSafeAppURL:url] && [url.path isEqualToString:@"/settings"]) {
            decisionHandler(WKNavigationActionPolicyAllow);
        } else if ([self isSafeAppURL:url]) {
            [self closeSettingsCenter:nil];
            decisionHandler(WKNavigationActionPolicyCancel);
        } else {
            decisionHandler(WKNavigationActionPolicyCancel);
        }
        return;
    }
    if ([self isAllowedReportArtifactURL:url] && [self isReportDownloadURL:url]) {
        [self downloadReportArtifact:navigationAction.request];
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    if (webView != self.reportPreviewWebView) {
        decisionHandler(WKNavigationActionPolicyAllow);
        return;
    }
    if (self.reportWindowIsEditor && [self isSafeAppURL:url] && [url.path isEqualToString:@"/optchat"]) {
        decisionHandler(WKNavigationActionPolicyCancel);
        [self closeReportPreview];
        return;
    }
    decisionHandler(([url.scheme isEqualToString:@"about"] || [self isAllowedReportArtifactURL:url]
        || (self.reportWindowIsEditor && [self isAllowedReportEditorURL:url]))
        ? WKNavigationActionPolicyAllow
        : WKNavigationActionPolicyCancel);
}

- (void)webView:(WKWebView *)webView decidePolicyForNavigationResponse:(WKNavigationResponse *)navigationResponse
 decisionHandler:(void (^)(WKNavigationResponsePolicy))decisionHandler {
    NSURLResponse *response = navigationResponse.response;
    OptionHelperNativeDownloadKind kind = [self nativeDownloadKindForURL:response.URL];
    if (kind != OptionHelperNativeDownloadNone) {
        NSHTTPURLResponse *http = [response isKindOfClass:NSHTTPURLResponse.class] ? (NSHTTPURLResponse *)response : nil;
        BOOL validStatus = kind == OptionHelperNativeDownloadBlob || (http != nil && http.statusCode >= 200 && http.statusCode < 300);
        decisionHandler([self isTrustedNativeDownloadSource:webView] && validStatus ? WKNavigationResponsePolicyDownload : WKNavigationResponsePolicyCancel);
        return;
    }
    NSHTTPURLResponse *http = [response isKindOfClass:NSHTTPURLResponse.class] ? (NSHTTPURLResponse *)response : nil;
    NSString *disposition = [http valueForHTTPHeaderField:@"Content-Disposition"].lowercaseString;
    BOOL unsupportedDownload = !navigationResponse.canShowMIMEType || [disposition hasPrefix:@"attachment"];
    decisionHandler(unsupportedDownload ? WKNavigationResponsePolicyCancel : WKNavigationResponsePolicyAllow);
}

- (void)webView:(WKWebView *)webView navigationAction:(WKNavigationAction *)navigationAction didBecomeDownload:(WKDownload *)download {
    [self registerNativeDownload:download webView:webView requestURL:navigationAction.request.URL];
}

- (void)webView:(WKWebView *)webView navigationResponse:(WKNavigationResponse *)navigationResponse didBecomeDownload:(WKDownload *)download {
    [self registerNativeDownload:download webView:webView requestURL:download.originalRequest.URL];
}

- (void)download:(WKDownload *)download decideDestinationUsingResponse:(NSURLResponse *)response
 suggestedFilename:(NSString *)suggestedFilename completionHandler:(void (^)(NSURL * _Nullable destination))completionHandler {
    OptionHelperNativeDownload *item = [self.nativeDownloads objectForKey:download];
    NSHTTPURLResponse *http = [response isKindOfClass:NSHTTPURLResponse.class] ? (NSHTTPURLResponse *)response : nil;
    BOOL validStatus = item.kind == OptionHelperNativeDownloadBlob || (http != nil && http.statusCode >= 200 && http.statusCode < 300);
    NSString *filename = [self nativeDownloadFilename:suggestedFilename kind:item.kind];
    if (![self nativeDownload:item matchesURL:response.URL] || !validStatus || filename == nil || item.destinationDialog != nil) {
        completionHandler(nil);
        [self finishNativeDownload:item cancel:YES];
        if (item != nil && filename == nil) [self showDataAssetDownloadFailure:@"下载文件名或类型不受支持。"];
        return;
    }
    NSSavePanel *panel = [NSSavePanel savePanel];
    panel.canCreateDirectories = YES;
    panel.nameFieldStringValue = filename;
    panel.allowedFileTypes = @[filename.pathExtension];
    panel.allowsOtherFileTypes = NO;
    OptionHelperNativeDialog *dialog = [OptionHelperNativeDialog new];
    dialog.sourceView = item.sourceView; dialog.sheetWindow = panel; item.destinationDialog = dialog;
    __weak typeof(self) weakSelf = self;
    dialog.completion = ^(BOOL accepted) {
        OptionHelperAppDelegate *self = weakSelf;
        item.destinationDialog = nil;
        BOOL valid = self != nil && accepted && [self nativeDownload:item matchesURL:response.URL]
            && panel.URL.isFileURL && [panel.URL.pathExtension.lowercaseString isEqualToString:filename.pathExtension.lowercaseString];
        if (valid) {
            item.destinationURL = panel.URL;
            NSString *temporaryName = [NSString stringWithFormat:@".optionhelper-download-%@.%@", NSUUID.UUID.UUIDString, filename.pathExtension];
            item.stagingURL = [[panel.URL URLByDeletingLastPathComponent] URLByAppendingPathComponent:temporaryName];
            completionHandler(item.stagingURL);
        } else {
            completionHandler(nil);
            [self finishNativeDownload:item cancel:YES];
        }
    };
    [panel beginSheetModalForWindow:[self nativeDialogWindowForWebView:item.sourceView] completionHandler:^(NSModalResponse result) {
        [dialog finish:result == NSModalResponseOK];
    }];
}

- (void)download:(WKDownload *)download willPerformHTTPRedirection:(NSHTTPURLResponse *)response
 newRequest:(NSURLRequest *)request decisionHandler:(void (^)(WKDownloadRedirectPolicy))decisionHandler {
    OptionHelperNativeDownload *item = [self.nativeDownloads objectForKey:download];
    BOOL allowed = [self nativeDownload:item matchesURL:request.URL];
    decisionHandler(allowed ? WKDownloadRedirectPolicyAllow : WKDownloadRedirectPolicyCancel);
    if (!allowed) [self finishNativeDownload:item cancel:YES];
}

- (void)downloadDidFinish:(WKDownload *)download {
    OptionHelperNativeDownload *item = [self.nativeDownloads objectForKey:download];
    if (item == nil || item.finished) return;
    NSError *error = nil;
    if (![self nativeDownload:item matchesURL:item.requestURL] || item.stagingURL == nil || item.destinationURL == nil) {
        [self finishNativeDownload:item cancel:YES];
        return;
    }
    if ([NSFileManager.defaultManager fileExistsAtPath:item.destinationURL.path]) {
        [NSFileManager.defaultManager replaceItemAtURL:item.destinationURL withItemAtURL:item.stagingURL backupItemName:nil options:0 resultingItemURL:nil error:&error];
    } else {
        [NSFileManager.defaultManager moveItemAtURL:item.stagingURL toURL:item.destinationURL error:&error];
    }
    [self finishNativeDownload:item cancel:NO];
    if (error != nil) [self showDataAssetDownloadFailure:error.localizedDescription];
}

- (void)download:(WKDownload *)download didFailWithError:(NSError *)error resumeData:(NSData *)resumeData {
    OptionHelperNativeDownload *item = [self.nativeDownloads objectForKey:download];
    if (item == nil || item.finished) return;
    [self finishNativeDownload:item cancel:NO];
    if (![self isCancelledNavigationError:error]) [self showDataAssetDownloadFailure:error.localizedDescription];
}

- (void)windowDidResize:(NSNotification *)notification {
    if (notification.object != self.window) return;
    [self ensureTitlebarControlsForWindow:self.window];
    [self syncWorkspaceTitlebarControlsForURL:self.webView.URL];
}

- (void)windowDidBecomeKey:(NSNotification *)notification {
    if (notification.object != self.window) return;
    [self ensureTitlebarControlsForWindow:self.window];
    [self syncWorkspaceTitlebarControlsForURL:self.webView.URL];
}

- (void)closeReportPreview {
    NSWindow *preview = self.reportPreviewWindow;
    WKWebView *view = self.reportPreviewWebView;
    if (!preview || !view) return;
    BOOL restoreFocus = preview.isKeyWindow || NSApp.keyWindow == nil;
    [self cancelNativeDialogsForWebView:view];
    [self cancelNativeDownloadsForWebView:view];
    [view stopLoading];
    [preview orderOut:nil];
    if (restoreFocus && self.window.isVisible && !self.window.attachedSheet && !self.settingsWindow.isVisible) {
        [self.window makeKeyAndOrderFront:nil];
    }
}

- (void)webViewDidClose:(WKWebView *)webView {
    if (webView == self.reportPreviewWebView) [self closeReportPreview];
}

- (BOOL)windowShouldClose:(NSWindow *)sender {
    if (sender == self.settingsWindow) {
        [self closeSettingsCenter:nil];
        return NO;
    }
    if (sender == self.reportPreviewWindow) {
        [self closeReportPreview];
        return NO;
    }
    if (sender != self.window) return YES;
    if (self.closeAfterInterrupt || ([self.activeOperationState isEqualToString:@"ready"] && self.activeOperationCount == 0)) {
        [self cancelNativeDialogsForWebView:nil];
        [self cancelNativeDownloadsForWebView:nil];
        return YES;
    }
    NSAlert *alert = [[NSAlert alloc] init];
    BOOL runtimeReady = [self.activeOperationState isEqualToString:@"ready"];
    alert.messageText = runtimeReady ? @"仍有任务正在运行" : @"正在确认后台任务状态";
    alert.informativeText = runtimeReady ? @"退出会停止这些运行，并将它们标记为中断。" : @"当前无法确认活动Operation数量。退出仍会请求停止后台运行。";
    [alert addButtonWithTitle:@"退出并停止"];
    [alert addButtonWithTitle:@"取消"];
    if ([alert runModal] != NSAlertFirstButtonReturn) return NO;
    self.closeAfterInterrupt = YES;
    [self cancelNativeDialogsForWebView:nil];
    [self cancelNativeDownloadsForWebView:nil];
    [self.webView evaluateJavaScript:@"fetch('/api/runtime/shutdown',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>{}).finally(()=>window.webkit?.messageHandlers?.optionhelperRuntime?.postMessage({type:'shutdown_complete'}));" completionHandler:nil];
    return NO;
}

- (void)windowWillClose:(NSNotification *)notification {
    if (notification.object == self.reportPreviewWindow) {
        [self closeReportPreview];
        return;
    }
    if (notification.object == self.window) {
        [self cancelNativeDialogsForWebView:nil];
        [self cancelNativeDownloadsForWebView:nil];
    }
    if (notification.object == self.window) [NSApp terminate:nil];
}

- (void)userContentController:(WKUserContentController *)userContentController didReceiveScriptMessage:(WKScriptMessage *)message {
    if ([message.name isEqualToString:@"optionhelperSession"] && message.webView == self.webView
        && message.frameInfo.isMainFrame && [self isSafeAppURL:message.frameInfo.request.URL]
        && [message.body isKindOfClass:NSDictionary.class] && [message.body[@"type"] isEqualToString:@"workspace_rail_state"]
        && [message.body[@"collapsed"] isKindOfClass:NSNumber.class]
        && CFGetTypeID((__bridge CFTypeRef)message.body[@"collapsed"]) == CFBooleanGetTypeID()) {
        BOOL collapsed = [message.body[@"collapsed"] boolValue];
        NSString *label = collapsed ? @"展开任务栏" : @"收起任务栏";
        self.railToggle.toolTip = label;
        [self.railToggle setAccessibilityLabel:label];
        [self.railToggle setAccessibilityValue:collapsed ? @"已收起" : @"已展开"];
        return;
    }
    if ([message.name isEqualToString:@"optionhelperSession"] && [message.body isKindOfClass:[NSDictionary class]]
        && [message.body[@"type"] isEqualToString:@"signed_out"]) {
        [self cancelNativeDialogsForWebView:nil];
        [self cancelNativeDownloadsForWebView:nil];
        [self cancelSettingsNavigationWatchdog];
        [self.settingsWebView stopLoading];
        [self.settingsWebView loadHTMLString:@"" baseURL:nil];
        [self.settingsWindow orderOut:nil];
        [self.reportPreviewWebView stopLoading];
        [self.reportPreviewWebView loadHTMLString:@"" baseURL:nil];
        [self.reportPreviewWindow orderOut:nil];
        return;
    }
    if ([message.name isEqualToString:@"optionhelperUIScale"] && [message.body isKindOfClass:[NSDictionary class]]) {
        NSDictionary *value = message.body;
        NSNumber *requestedScale = value[@"scale"];
        NSNumber *acceptedScale = [value[@"type"] isEqualToString:@"set_ui_scale"] && [requestedScale isKindOfClass:[NSNumber class]]
            ? [self validatedUIScale:requestedScale.doubleValue]
            : nil;
        if (acceptedScale != nil) [self applyUIScale:acceptedScale.doubleValue persist:YES notifyPage:YES];
        return;
    }
    if ([message.name isEqualToString:@"optionhelperRuntime"] && [message.body isKindOfClass:[NSDictionary class]]) {
        NSDictionary *runtime = (NSDictionary *)message.body;
        if ([runtime[@"type"] isEqualToString:@"active_operations"]) {
            NSString *state = [runtime[@"state"] isKindOfClass:NSString.class] ? runtime[@"state"] : nil;
            if ([runtime[@"count"] isKindOfClass:NSNumber.class] && [runtime[@"count"] integerValue] >= 0 && [state isEqualToString:@"ready"]) {
                self.activeOperationCount = MAX(0, [runtime[@"count"] integerValue]);
                self.activeOperationState = @"ready";
            } else {
                self.activeOperationState = @"recovering";
            }
        } else if ([runtime[@"type"] isEqualToString:@"shutdown_complete"]) {
            self.activeOperationCount = 0;
            self.activeOperationState = @"ready";
            [self.window performClose:nil];
        }
        return;
    }
    if (![message.name isEqualToString:@"optionhelperTheme"] || ![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *value = (NSDictionary *)message.body;
    NSString *theme = value[@"theme"];
    NSString *preference = value[@"preference"];
    if (![@[@"light", @"dark", @"auto"] containsObject:preference] || ![@[@"light", @"dark"] containsObject:theme]) return;
    self.themePreference = preference;
    NSString *syncThemeScript = [NSString stringWithFormat:@"window.OptionHelperTheme?.setThemePreference?.('%@', {persist:false,notifyNative:false});", preference];
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.webView evaluateJavaScript:syncThemeScript completionHandler:nil];
        [self.settingsWebView evaluateJavaScript:syncThemeScript completionHandler:nil];
    });
    if ([preference isEqualToString:@"auto"]) {
        self.window.appearance = nil;
        self.settingsWindow.appearance = nil;
        NSAppearanceName appearance = [NSApp.effectiveAppearance bestMatchFromAppearancesWithNames:@[NSAppearanceNameDarkAqua, NSAppearanceNameAqua]];
        [self applySidebarMaterial:[appearance isEqualToString:NSAppearanceNameDarkAqua] ? @"dark" : @"light"];
        [self applyDockIcon:[appearance isEqualToString:NSAppearanceNameDarkAqua] ? @"dark" : @"light"];
    } else {
        self.window.appearance = [NSAppearance appearanceNamed:[theme isEqualToString:@"dark"] ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
        self.settingsWindow.appearance = self.window.appearance;
        [self applySidebarMaterial:theme];
        [self applyDockIcon:theme];
    }
}

- (void)observeValueForKeyPath:(NSString *)keyPath
                      ofObject:(id)object
                        change:(NSDictionary<NSKeyValueChangeKey, id> *)change
                       context:(void *)context {
    if ([keyPath isEqualToString:@"effectiveAppearance"] && object == NSApp) {
        if (![self.themePreference isEqualToString:@"auto"]) return;
        NSAppearanceName appearance = [NSApp.effectiveAppearance bestMatchFromAppearancesWithNames:@[NSAppearanceNameDarkAqua, NSAppearanceNameAqua]];
        [self applySidebarMaterial:[appearance isEqualToString:NSAppearanceNameDarkAqua] ? @"dark" : @"light"];
        [self applyDockIcon:[appearance isEqualToString:NSAppearanceNameDarkAqua] ? @"dark" : @"light"];
        return;
    }
    [super observeValueForKeyPath:keyPath ofObject:object change:change context:context];
}

- (void)applySidebarMaterial:(NSString *)theme {
    BOOL dark = [theme isEqualToString:@"dark"];
    self.sidebarMaterialView.material = NSVisualEffectMaterialSidebar;
    self.sidebarMaterialView.appearance = [NSAppearance appearanceNamed:dark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
}

- (void)applyDockIcon:(NSString *)theme {
    if (![theme isEqualToString:@"dark"]) {
        NSApp.applicationIconImage = nil;
        return;
    }
    NSURL *path = [[[NSBundle mainBundle] resourceURL] URLByAppendingPathComponent:@"assets/icons/optionhelper-app-icon-tile-dark.icns"];
    NSApp.applicationIconImage = [[NSImage alloc] initWithContentsOfURL:path];
}

- (BOOL)validateMenuItem:(NSMenuItem *)item {
    if (item.action == @selector(toggleRail:)) {
        return [@[@"/optchat", @"/optdesk"] containsObject:self.webView.URL.path ?: @""];
    }
    return YES;
}

- (void)installMainMenu {
    NSMenu *mainMenu = [[NSMenu alloc] initWithTitle:@""];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:@"OptionHelper"];
    NSMenuItem *appMenuItem = [[NSMenuItem alloc] initWithTitle:@"" action:nil keyEquivalent:@""];
    appMenuItem.submenu = appMenu;
    [appMenu addItemWithTitle:@"退出OptionHelper" action:@selector(terminate:) keyEquivalent:@"q"];
    [mainMenu addItem:appMenuItem];

    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"编辑"];
    NSMenuItem *editMenuItem = [[NSMenuItem alloc] initWithTitle:@"" action:nil keyEquivalent:@""];
    editMenuItem.submenu = editMenu;
    [self addEditItem:@"撤销" action:@selector(undo:) key:@"z" modifiers:NSEventModifierFlagCommand toMenu:editMenu];
    [self addEditItem:@"重做" action:@selector(redo:) key:@"z" modifiers:(NSEventModifierFlagCommand | NSEventModifierFlagShift) toMenu:editMenu];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [self addEditItem:@"剪切" action:@selector(cut:) key:@"x" modifiers:NSEventModifierFlagCommand toMenu:editMenu];
    [self addEditItem:@"复制" action:@selector(copy:) key:@"c" modifiers:NSEventModifierFlagCommand toMenu:editMenu];
    [self addEditItem:@"粘贴" action:@selector(paste:) key:@"v" modifiers:NSEventModifierFlagCommand toMenu:editMenu];
    [self addEditItem:@"全选" action:@selector(selectAll:) key:@"a" modifiers:NSEventModifierFlagCommand toMenu:editMenu];
    [mainMenu addItem:editMenuItem];

    NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"显示"];
    NSMenuItem *viewMenuItem = [[NSMenuItem alloc] initWithTitle:@"" action:nil keyEquivalent:@""];
    viewMenuItem.submenu = viewMenu;
    NSMenuItem *sidebar = [[NSMenuItem alloc] initWithTitle:@"收起或展开任务栏" action:@selector(toggleRail:) keyEquivalent:@"s"];
    sidebar.keyEquivalentModifierMask = NSEventModifierFlagControl | NSEventModifierFlagCommand;
    sidebar.target = self;
    [viewMenu addItem:sidebar];
    self.zoomInMenuItem = [[NSMenuItem alloc] initWithTitle:@"放大" action:@selector(increaseUIScale:) keyEquivalent:@"+"];
    self.zoomInMenuItem.keyEquivalentModifierMask = NSEventModifierFlagCommand;
    self.zoomInMenuItem.target = self;
    [viewMenu addItem:self.zoomInMenuItem];
    self.zoomOutMenuItem = [[NSMenuItem alloc] initWithTitle:@"缩小" action:@selector(decreaseUIScale:) keyEquivalent:@"-"];
    self.zoomOutMenuItem.keyEquivalentModifierMask = NSEventModifierFlagCommand;
    self.zoomOutMenuItem.target = self;
    [viewMenu addItem:self.zoomOutMenuItem];
    [viewMenu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *actualSize = [[NSMenuItem alloc] initWithTitle:@"实际大小" action:@selector(resetUIScale:) keyEquivalent:@"0"];
    actualSize.keyEquivalentModifierMask = NSEventModifierFlagCommand;
    actualSize.target = self;
    [viewMenu addItem:actualSize];
    [mainMenu addItem:viewMenuItem];
    NSApp.mainMenu = mainMenu;
    [self updateScaleMenuAvailability];
}

- (NSArray<NSNumber *> *)uiScaleSteps {
    return @[@0.8, @0.9, @1.0, @1.1, @1.25, @1.4];
}

- (NSNumber *)validatedUIScale:(double)value {
    for (NSNumber *step in [self uiScaleSteps]) {
        if (fabs(step.doubleValue - value) < 0.0001) return step;
    }
    return nil;
}

- (CGFloat)loadUIScale {
    NSData *data = self.uiPreferencesURL == nil ? nil : [NSData dataWithContentsOfURL:self.uiPreferencesURL];
    if (data == nil) return 1.0;
    NSDictionary *object = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    if (![object isKindOfClass:[NSDictionary class]] || [object[@"schema_version"] integerValue] != 1) return 1.0;
    NSNumber *accepted = [self validatedUIScale:[object[@"ui_scale"] doubleValue]];
    return accepted == nil ? 1.0 : accepted.doubleValue;
}

- (void)persistUIScale {
    if (self.uiPreferencesURL == nil) return;
    NSDictionary *object = @{@"schema_version": @1, @"ui_scale": @(self.uiScale)};
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:NSJSONWritingPrettyPrinted error:nil];
    [data writeToURL:self.uiPreferencesURL options:NSDataWritingAtomic error:nil];
}

- (void)applyUIScale:(CGFloat)scale persist:(BOOL)persist notifyPage:(BOOL)notifyPage {
    NSNumber *accepted = [self validatedUIScale:scale];
    if (accepted == nil) return;
    self.uiScale = accepted.doubleValue;
    self.webView.pageZoom = self.uiScale;
    self.settingsWebView.pageZoom = self.uiScale;
    if (persist) [self persistUIScale];
    [self updateScaleMenuAvailability];
    if (notifyPage) [self syncUIScaleToPage];
}

- (void)syncUIScaleToPage {
    if (self.webView == nil && self.settingsWebView == nil) return;
    NSString *script = [NSString stringWithFormat:@"document.documentElement.dataset.uiScale='%.4f';document.documentElement.style.setProperty('--native-titlebar-height','%.4fpx');document.documentElement.style.setProperty('--native-titlebar-collapsed-leading-safe-area','%.4fpx');window.OptionHelperUIScale?.syncFromNative?.(%.4f);", self.uiScale, 36.0 / self.uiScale, 166.0 / self.uiScale, self.uiScale];
    [self.webView evaluateJavaScript:script completionHandler:nil];
    [self.settingsWebView evaluateJavaScript:script completionHandler:nil];
}

- (void)changeUIScaleBy:(NSInteger)offset {
    NSArray<NSNumber *> *steps = [self uiScaleSteps];
    NSInteger current = [steps indexOfObject:@(self.uiScale)];
    if (current == NSNotFound) current = [steps indexOfObject:@1.0];
    NSInteger next = MAX(0, MIN((NSInteger)steps.count - 1, current + offset));
    [self applyUIScale:steps[next].doubleValue persist:YES notifyPage:YES];
}

- (void)updateScaleMenuAvailability {
    NSArray<NSNumber *> *steps = [self uiScaleSteps];
    self.zoomOutMenuItem.enabled = self.uiScale > steps.firstObject.doubleValue;
    self.zoomInMenuItem.enabled = self.uiScale < steps.lastObject.doubleValue;
}

- (void)increaseUIScale:(id)sender { [self changeUIScaleBy:1]; }
- (void)decreaseUIScale:(id)sender { [self changeUIScaleBy:-1]; }
- (void)resetUIScale:(id)sender { [self applyUIScale:1.0 persist:YES notifyPage:YES]; }

- (void)addEditItem:(NSString *)title action:(SEL)action key:(NSString *)key modifiers:(NSEventModifierFlags)modifiers toMenu:(NSMenu *)menu {
    NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title action:action keyEquivalent:key];
    item.keyEquivalentModifierMask = modifiers;
    item.target = nil;
    [menu addItem:item];
}

- (void)showFailure:(NSString *)text {
    [NSApp activateIgnoringOtherApps:YES];
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = @"OptionHelper无法启动";
    alert.informativeText = text;
    [alert addButtonWithTitle:@"退出"];
    [alert runModal];
    [NSApp terminate:nil];
}

@end

#if defined(OPTIONHELPER_NATIVE_RECOVERY_PROBE)
static NSArray<NSButton *> *OptionHelperRecoveryButtons(NSView *root) {
    NSMutableArray<NSButton *> *buttons = [NSMutableArray array];
    if ([root isKindOfClass:NSButton.class]) [buttons addObject:(NSButton *)root];
    for (NSView *child in root.subviews) [buttons addObjectsFromArray:OptionHelperRecoveryButtons(child)];
    return buttons.copy;
}

int main(int argc, const char * argv[]) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        OptionHelperAppDelegate *delegate = [[OptionHelperAppDelegate alloc] init];
        NSView *contentView = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 900, 640)];
        delegate.window = [[NSWindow alloc] initWithContentRect:contentView.bounds
                                                     styleMask:NSWindowStyleMaskTitled
                                                       backing:NSBackingStoreBuffered
                                                         defer:NO];
        delegate.window.contentView = contentView;
        delegate.webView = [[WKWebView alloc] initWithFrame:contentView.bounds];
        [contentView addSubview:delegate.webView];
        delegate.appOrigin = [NSURL URLWithString:@"http://127.0.0.1:61000/"];
        delegate.lastSafeURL = [NSURL URLWithString:@"http://127.0.0.1:61000/optdesk"];
        [delegate showNavigationFailure:@"probe-detail"];
        if (delegate.navigationRecoveryView == nil || delegate.navigationRecoveryView.hidden) return 2;
        if (![delegate.navigationRecoveryDetail.stringValue isEqualToString:@"probe-detail"]) return 3;
        NSSet<NSString *> *titles = [NSSet setWithArray:[OptionHelperRecoveryButtons(delegate.navigationRecoveryView) valueForKey:@"title"]];
        if (![titles containsObject:@"重新打开上一个页面"] || ![titles containsObject:@"返回工作台"]) return 4;
        if (delegate.navigationRecoveryView.superview != contentView) return 5;
        puts("native-navigation-recovery=ok");
        NSString *healthScript = [delegate visibleRootHealthScript];
        if ([healthScript rangeOfString:@"body.login-page"].location == NSNotFound
            || [healthScript rangeOfString:@"elementFromPoint"].location != NSNotFound) return 6;
        puts("native-login-root-health=ok");
        OptionHelperPresentationDecision firstCheck = OptionHelperPresentationDecisionForAttempt(NO, NO, 0, YES);
        OptionHelperPresentationDecision laterCheck = OptionHelperPresentationDecisionForAttempt(YES, YES, 1, YES);
        OptionHelperPresentationDecision healthySnapshotFallback = OptionHelperPresentationDecisionForAttempt(YES, NO, presentationMaxAttempts - 1, YES);
        OptionHelperPresentationDecision exhausted = OptionHelperPresentationDecisionForAttempt(NO, NO, presentationMaxAttempts - 1, YES);
        OptionHelperPresentationDecision timedOut = OptionHelperPresentationDecisionForAttempt(NO, NO, 0, NO);
        if (firstCheck != OptionHelperPresentationDecisionRetry
            || laterCheck != OptionHelperPresentationDecisionReady
            || healthySnapshotFallback != OptionHelperPresentationDecisionReady
            || exhausted != OptionHelperPresentationDecisionFailed
            || timedOut != OptionHelperPresentationDecisionFailed) return 7;
        puts("native-presentation-retry-and-fallback=ok");
        NSURL *settingsURL = [NSURL URLWithString:@"http://127.0.0.1:61000/settings?return_to=%2Foptdesk"];
        [delegate showSettingsCenter:[NSURLRequest requestWithURL:settingsURL]];
        if (delegate.settingsWindow != nil || delegate.settingsWebView != nil) return 8;
        NSString *settingsScript = OptionHelperSettingsPresentationScript([NSURL URLWithString:@"http://127.0.0.1:61000/settings#models"]);
        if (![settingsScript containsString:@"module.openWorkspaceSettings"] || ![settingsScript containsString:@"models"]) return 9;
        puts("native-settings-isolation=ok");
        puts("native-settings-success=ok");
    }
    return 0;
}
#else
int main(int argc, const char * argv[]) {
    @autoreleasepool {
        NSApplication *application = [NSApplication sharedApplication];
        OptionHelperAppDelegate *delegate = [[OptionHelperAppDelegate alloc] init];
        application.delegate = delegate;
        [application run];
    }
    return 0;
}
#endif
