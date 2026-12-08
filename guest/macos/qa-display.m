// A virtual display for the macOS target, so the app has a screen with the tester's lid closed.
//
// With the lid shut and sleep disabled the Mac keeps running, but macOS switches the built-in
// panel off and the window server has no active display, so the app's main loop stops as soon
// as the --auto-qa screenshot tour starts (FINDINGS.md, 2026-12-08). This keeps one virtual
// 1920x1080 display active for as long as it runs. bootstrap.sh builds it into
// /usr/local/libexec/espotek-qa-display and starts it in qamac's desktop session through a
// root-owned launch agent (KeepAlive), and the macOS target's reset leaves both alone.
//
// CGVirtualDisplay is a private CoreGraphics API (the one BetterDisplay and DeskPad use), so
// these declarations are ours, not Apple's. The tester can't go past macOS 14, so the API it
// was tested against is the one it keeps.
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

@class CGVirtualDisplay;
@interface CGVirtualDisplayDescriptor : NSObject
@property(retain, nonatomic) dispatch_queue_t queue;
@property(retain, nonatomic) NSString *name;
@property(nonatomic) unsigned int maxPixelsWide;
@property(nonatomic) unsigned int maxPixelsHigh;
@property(nonatomic) CGSize sizeInMillimeters;
@property(nonatomic) unsigned int productID;
@property(nonatomic) unsigned int vendorID;
@property(nonatomic) unsigned int serialNum;
@property(copy, nonatomic) void (^terminationHandler)(id, CGVirtualDisplay *);
@end
@interface CGVirtualDisplayMode : NSObject
- (instancetype)initWithWidth:(unsigned int)width height:(unsigned int)height refreshRate:(double)refreshRate;
@end
@interface CGVirtualDisplaySettings : NSObject
@property(retain, nonatomic) NSArray *modes;
@property(nonatomic) unsigned int hiDPI;
@end
@interface CGVirtualDisplay : NSObject
@property(readonly, nonatomic) unsigned int displayID;
- (instancetype)initWithDescriptor:(CGVirtualDisplayDescriptor *)descriptor;
- (BOOL)applySettings:(CGVirtualDisplaySettings *)settings;
@end

int main(void) {
    @autoreleasepool {
        CGVirtualDisplayDescriptor *descriptor = [CGVirtualDisplayDescriptor new];
        descriptor.queue = dispatch_get_main_queue();
        descriptor.name = @"EspoTek QA virtual display";
        descriptor.maxPixelsWide = 1920;
        descriptor.maxPixelsHigh = 1080;
        descriptor.sizeInMillimeters = CGSizeMake(527, 296);  // a 24-inch 16:9 panel
        descriptor.vendorID = 0xE5B0;
        descriptor.productID = 0x0001;
        descriptor.serialNum = 1;
        // launchd starts it again (KeepAlive) if the window server ever drops the display.
        descriptor.terminationHandler = ^(id unused, CGVirtualDisplay *gone) {
          fprintf(stderr, "espotek-qa-display: the window server terminated the virtual display\n");
          exit(1);
        };
        CGVirtualDisplay *display = [[CGVirtualDisplay alloc] initWithDescriptor:descriptor];
        if (display == nil) {
            fprintf(stderr, "espotek-qa-display: CGVirtualDisplay refused the descriptor\n");
            return 1;
        }
        CGVirtualDisplaySettings *settings = [CGVirtualDisplaySettings new];
        settings.hiDPI = 0;
        settings.modes = @[ [[CGVirtualDisplayMode alloc] initWithWidth:1920 height:1080 refreshRate:60] ];
        if (![display applySettings:settings]) {
            fprintf(stderr, "espotek-qa-display: applySettings refused the 1920x1080 mode\n");
            return 1;
        }
        printf("espotek-qa-display: virtual display %u is active\n", display.displayID);
        fflush(stdout);
        dispatch_main();
    }
}
