// SPDX-License-Identifier: GPL-3.0-or-later

// Ask the workspace for the running application itself.
ObjC.import('AppKit');

function pathOf(url) {
    return url.isNil() ? null : ObjC.unwrap(url.URLByResolvingSymlinksInPath.path);
}

function describe(app, previous, start) {
    const date = app.launchDate;
    return {
        pid: app.processIdentifier,
        bundle: pathOf(app.bundleURL),
        executable: pathOf(app.executableURL),
        terminated: app.isTerminated,
        reused: previous.containsObject(app) || date.isNil() || date.timeIntervalSinceDate(start) < 0
    };
}

function run(args) {
    const [mode, payload] = args;
    const data = $(payload).dataUsingEncoding($.NSUTF8StringEncoding);
    const request = $.NSJSONSerialization.JSONObjectWithDataOptionsError(data, 0, null);
    const url = $.NSURL.fileURLWithPath(request.objectForKey('bundle'));
    const config = $.NSMutableDictionary.alloc.init;
    const argumentsKey = $.NSWorkspaceLaunchConfigurationArguments;
    const environmentKey = $.NSWorkspaceLaunchConfigurationEnvironment;
    config.setObjectForKey(request.objectForKey('arguments'), argumentsKey);
    config.setObjectForKey(request.objectForKey('environment'), environmentKey);

    const workspace = $.NSWorkspace.sharedWorkspace;
    if (mode === 'inspect') {
        // A command-line interpreter need not have a workspace pid or launch date.
        const start = $.NSDate.dateWithTimeIntervalSince1970(100);
        const fixture = {
            processIdentifier: $.NSProcessInfo.processInfo.processIdentifier,
            bundleURL: url,
            executableURL: url.URLByAppendingPathComponent('Contents/MacOS/Editor'),
            launchDate: start.dateByAddingTimeInterval(1),
            isTerminated: false
        };
        const unseen = {containsObject: () => false};
        return JSON.stringify({
            available: typeof workspace.launchApplicationAtURLOptionsConfigurationError === 'function',
            bundle: ObjC.unwrap(url.path),
            arguments: ObjC.deepUnwrap(config.objectForKey(argumentsKey)),
            environment: ObjC.deepUnwrap(config.objectForKey(environmentKey)),
            fresh: describe(fixture, unseen, start),
            seen: describe(fixture, {containsObject: app => app === fixture}, start),
            older: describe(Object.assign({}, fixture, {launchDate: start.dateByAddingTimeInterval(-1)}), unseen, start),
            exited: describe(Object.assign({}, fixture, {isTerminated: true}), unseen, start)
        });
    }
    const previous = workspace.runningApplications;
    const start = $.NSDate.date;
    const test = $.NSProcessInfo.processInfo.environment.objectForKey('LAUNCHVIATUNNEL_TEST');
    if (mode !== 'launch' || (!test.isNil() && ObjC.unwrap(test) === '1')) {
        throw new Error('Refusing to launch an application in test mode.');
    }

    // The synchronous API returns the application directly without a cross-thread JS callback. Never force a new instance.
    const app = workspace.launchApplicationAtURLOptionsConfigurationError(url, 0, config, null);
    if (app.isNil()) {
        throw new Error('The workspace could not launch the requested application.');
    }
    return JSON.stringify(describe(app, previous, start));
}
