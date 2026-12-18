// SPDX-License-Identifier: GPL-3.0-or-later

// Run with macOS osascript to build an iconset from the installed app's icon.
ObjC.import('AppKit');
ObjC.import('CoreGraphics');

function drawBadge(size, badgeText) {
    const small = size <= 32;
    const width = size * (small ? 0.44 : 0.345);
    const height = size * (small ? 0.28 : 0.205);
    const badge = $.NSMakeRect(size * 0.91 - width, size * 0.10, width, height);
    const radius = size * (small ? 0.08 : 0.065);
    const path = $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius(badge, radius, radius);
    $.NSColor.colorWithSRGBRedGreenBlueAlpha(0.08, 0.22, 0.43, 1).setFill;
    path.fill;
    $.NSColor.whiteColor.setStroke;
    path.setLineWidth(Math.max(1, size * 0.012));
    path.stroke;

    const label = $(badgeText);
    const attributes = $.NSMutableDictionary.alloc.init;
    const fontSize = size * (small ? 0.18 : 0.13);
    attributes.setObjectForKey($.NSFont.boldSystemFontOfSize(fontSize), 'NSFont');
    attributes.setObjectForKey($.NSColor.whiteColor, 'NSColor');
    let text = label.sizeWithAttributes(attributes);
    const scale = Math.min(1, width * 0.85 / (text.width || 1), height / (text.height || 1));
    if (scale < 1) {
        attributes.setObjectForKey($.NSFont.boldSystemFontOfSize(fontSize * scale), 'NSFont');
        text = label.sizeWithAttributes(attributes);
    }
    const position = $.NSMakePoint(badge.origin.x + (width - text.width) / 2, badge.origin.y + (height - text.height) / 2);
    label.drawAtPointWithAttributes(position, attributes);
}

function renderIcon(icon, size, badgeText) {
    const rect = $.NSMakeRect(0, 0, size, size);
    const colorSpace = $.CGColorSpaceCreateWithName($.kCGColorSpaceSRGB);
    const bitmap = $.CGBitmapContextCreate(null, size, size, 8, 0, colorSpace, $.kCGImageAlphaPremultipliedLast);
    const context = $.NSGraphicsContext.graphicsContextWithCGContextFlipped(bitmap, false);
    $.NSGraphicsContext.saveGraphicsState;
    try {
        $.NSGraphicsContext.setCurrentContext(context);
        context.setImageInterpolation($.NSImageInterpolationHigh);
        icon.drawInRectFromRectOperationFraction(rect, $.NSMakeRect(0, 0, 0, 0), $.NSCompositingOperationSourceOver, 1);
        drawBadge(size, badgeText);
    } finally {
        $.NSGraphicsContext.restoreGraphicsState;
    }
    const image = $.NSBitmapImageRep.alloc.initWithCGImage($.CGBitmapContextCreateImage(bitmap));
    return image.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
}

function run(args) {
    const [iconFile, output, badgeText] = args;
    const icon = $.NSImage.alloc.initWithContentsOfFile(iconFile);
    if (!icon.isValid) {
        throw new Error(`Could not read the icon at ${iconFile}`);
    }

    for (const size of [16, 32, 128, 256, 512]) {
        for (const scale of [1, 2]) {
            const suffix = scale === 2 ? '@2x' : '';
            const file = `${output}/icon_${size}x${size}${suffix}.png`;
            if (!renderIcon(icon, size * scale, badgeText).writeToFileAtomically(file, true)) {
                throw new Error(`Could not write the icon at ${file}`);
            }
        }
    }
}
