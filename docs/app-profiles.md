# App profiles

Add a profile for each program or desktop bundle you want to launch. An app can have both `program` and `bundle`. Each launch uses the profile's exit. With a single exit you can leave the `exit` field out.

## Command-line programs

Set `program` to an ordered list of executable paths or names. Set `program_args` for options you want on every launch. If the program reuses a daemon started earlier, check whether it supports running in the foreground or starting its own server with the same proxy settings. Use only arguments supported by your program.

```toml
[app.assistant]
exit = "office"
program = ["assistant"]
launcher_command = "assistant-office"
```

```sh
lvt run assistant
```

Arguments after `assistant` go to the program. After applying, you can also use `~/.local/bin/assistant-office` or the bare name if that directory is on your `PATH`. A terminal launch uses your current `PATH` to look for a bare program name. An absolute path makes that choice explicit. See the [complete program example](../examples/assistant.toml).

## Desktop bundles

List absolute bundle paths in `bundle`. In Finder, choose **Show Package Contents** on the target app and inspect `Contents/Frameworks` for two clues.

- **Electron Framework.framework.** Electron apps embed Chromium. For an app that honors Chromium proxy switches, set `bundle_flags = "chromium"` to pass the local HTTP proxy and bypass loopback. Test the actual app and its helpers, since the framework alone establishes neither support nor traffic coverage.
- **Sparkle.framework.** Sparkle indicates an update mechanism. Check whether the app installs updates when it quits and whether the updater relaunches the app itself. Use your app's documented update behavior when choosing whether to opt in to reopening.

```toml
[app.editor]
exit = "home"
bundle = ["/Applications/Example Editor.app"]
bundle_flags = "chromium"
launcher_app = "Example Editor via LVT"
```

```sh
lvt open editor
```

Quit running copies before launching. `lvt open` and the Finder launcher both refuse if any installed copy listed in `bundle` is already running. Arguments after `editor` go to the app when launching from the terminal. Set `bundle_flags = "none"` for bundles that use environment variables or their own proxy settings. See the [complete bundle example](../examples/editor.toml).

## Finder launch modes

The default, `launcher_mode = "native"`, opens the app under its own macOS identity. The target controls its own Dock name and icon.

With `launcher_mode = "gateway"`, the generated Finder launcher runs in the foreground and replaces itself with the target executable. The running app may retain the launcher's name or icon in the Dock, depending on the app and macOS. Some browsers exit immediately in gateway mode. Set `launcher_mode = "native"` or remove the setting to switch back, and run `lvt apply` after changing modes.

Set `launcher_app` to choose the name shown in Finder. The launcher uses a plain icon by default in both modes. Set `icon = "badged"` to use a copy of the app icon with an `LVT` badge. Add `badge = "LAB"` to choose your own badge text. Use the app's network requests to verify proxy use.

## Proxy settings and verification

`run`, `open` and the generated launchers set `HTTP_PROXY` and `HTTPS_PROXY` for HTTP, `ALL_PROXY` with `socks5h://` for SOCKS with names resolved at the exit, and `NO_PROXY` for `localhost`, `127.0.0.1` and `::1`. They set the lowercase equivalents, `WS_PROXY` and `WSS_PROXY` for clients that read them, and `NODE_USE_ENV_PROXY=1` for Node.js versions that support it.

Use `lvt exec` to set the same environment on a one-off command. Use `lvt env` to print the shell exports for an already running exit. Both require `--exit` when several exits are configured.

```sh
lvt exec --exit home -- curl https://api.ipify.org
lvt env --exit home
lvt status
```

Use the app itself to test its egress address and exercise its background work, sign-in flow and sandbox if it has one. Helpers can use different network settings, and a client can resolve names locally even when some of its requests use the proxy. For Chromium profiles, `through proxy` in `status` means the expected proxy switch is present. For other bundles, `status` can determine whether the app is running.

## Reopening after an update

`reopen_after_update` defaults to `false`. Enable it only when the app should reopen after a build change, including an update installed while it was still running. Leave it off if quitting should always leave the app closed.

After the launched app exits, the watcher checks for up to ten minutes for a changed `CFBundleVersion` at the same bundle path with the same `CFBundleIdentifier`. It reopens through LaunchViaTunnel if no listed copy is running. If the build stays unchanged through that window, the app stays closed.

After a gateway launch the watcher asks macOS to open the current generated gateway launcher once. If the launcher is missing or no longer matches the profile, check `lvt doctor` and open the current launcher in Finder. A request in the watcher log does not confirm that the app opened or used the proxy.

An updater that already reopened the app may have launched it with different network settings. The watcher leaves that copy alone. Quit it and use your LaunchViaTunnel launcher again if needed. Check `~/Library/Logs/launchviatunnel/watch-editor.log` for watcher messages.
