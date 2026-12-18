# Configuration

LaunchViaTunnel reads `~/.config/launchviatunnel/config.toml`. Each `[exit.NAME]` defines a proxy and how to reach its exit. Each `[app.NAME]` chooses an exit and how to launch a program or a bundle. The optional `[check]` table sets the HTTPS URL for listener probes.

```sh
lvt config path
lvt config check
lvt config show
```

`config check` validates the file without running the configured programs or checking that their paths exist. `config show` prints the effective configuration as JSON. See [the full example](../examples/config.toml) for two exits and two app profiles. Before applying that example, replace `check-route` with your own check program or remove the `check` line.

| Key | Value | Default | Meaning |
| --- | --- | --- | --- |
| `exit.NAME.kind` | `"ssh"` | `"ssh"` | The exit type. |
| `exit.NAME.hosts` | Nonempty list of strings without whitespace | required | SSH aliases in preference order. |
| `exit.NAME.check` | List starting with a fixed executable | none | Runs before the fresh SSH login. Use `{host}` at least once in the arguments. This is the only placeholder. |
| `exit.NAME.socks_port` | Integer from 1024 to 65535 | `17881` | Port of the local SOCKS5 listener. |
| `exit.NAME.http_port` | Integer from 1024 to 65535 | `17880` | Port of the local HTTP listener. |
| `app.NAME.exit` | Exit name | the only exit | Choose explicitly when there is more than one exit. |
| `app.NAME.bundle` | List of absolute paths ending in `.app` | `[]` | Uses the first candidate with an `Info.plist`. |
| `app.NAME.program` | List of absolute paths or bare executable names | `[]` | Uses the first executable candidate. Bare names are looked up on `PATH`. |
| `app.NAME.program_args` | List of argument strings | `[]` | Arguments for the program, before any supplied at launch. |
| `app.NAME.bundle_flags` | `"chromium"` or `"none"` | `"none"` | `"chromium"` adds HTTP proxy and loopback bypass switches to the bundle launch. |
| `app.NAME.reopen_after_update` | Boolean | `false` | Opts in to reopening after a build change. See [how reopening works](app-profiles.md#reopening-after-an-update). |
| `app.NAME.launcher_app` | Nonempty application name without `/` | none | Names the generated Finder launcher. Omit the `.app` suffix. |
| `app.NAME.launcher_mode` | `"native"` or `"gateway"` | `"native"` | Chooses how the generated Finder launcher starts the bundle. An explicit value requires `launcher_app`. See [Finder launch modes](app-profiles.md#finder-launch-modes). |
| `app.NAME.launcher_command` | File name without `/` | none | Generates a command launcher. The names `.`, `..`, `lvt` and `launchviatunnel` are reserved. |
| `app.NAME.badge` | String of up to three characters | `"LVT"` | Text used when `icon = "badged"`. |
| `app.NAME.icon` | `"plain"` or `"badged"` | `"plain"` | Uses the generic macOS app icon or adds a badge to a local copy of the target's icon. |
| `check.url` | HTTPS URL without a username or password | `"https://api.ipify.org"` | Probed once per listener by `proxy check`, with up to 20 seconds per request. The URL appears in JSON output. Keep credentials out of it. |

Exit and app names start with a lowercase letter and have up to 32 characters drawn from lowercase ASCII letters, digits and hyphens. Unknown keys and tables are errors. Both ports must be unique across all exits, including across listener types on the same exit.

Every app needs at least one bundle or program candidate. A bundle is required for Chromium switches and for specifying `reopen_after_update`, `launcher_app`, `badge` or `icon`. An explicit launcher mode requires a Finder launcher. A command launcher requires a program. Launcher names must be unique within their directory, ignoring case.

## Host selection

For each host in order, the optional check must exit successfully within 20 seconds. Then a fresh SSH login must succeed within 12 seconds, and the SSH process must establish its own SOCKS listener. The service holds a healthy tunnel. After the tunnel ends, or when no host is usable, it waits 15 seconds before trying the list again. Existing connections break when the tunnel ends.

Use `~/.ssh/config` for usernames, identity files and jump hosts. The check command runs directly with argument substitution. `apply` resolves its executable to an absolute path because the LaunchAgent runs without your shell's `PATH`. Use an absolute path inside the check for any helper it needs, or arrange its environment within the check.

## Files and changes

| Files | Location |
| --- | --- |
| Configuration | `~/.config/launchviatunnel/config.toml` |
| Service state | `~/.local/state/launchviatunnel/NAME.json` |
| Private logs | `~/Library/Logs/launchviatunnel/` |
| Generated LaunchAgents | `~/Library/LaunchAgents/launchviatunnel.exit.NAME.plist` |
| Generated Finder launchers | `~/Applications/` |
| Generated commands | `~/.local/bin/` |

After editing the configuration or upgrading the package, preview the changes.

```sh
lvt apply --dry-run
```

Review every `delete` line before running `lvt apply`. For each omitted exit, it unloads and deletes the marked LaunchAgent. It also deletes marked launchers missing from the configuration.

```sh
lvt apply
```

Applying refreshes marked launchers and definitions as needed and starts the configured services. A healthy service with the same definition stays running. Launches and listener probes refuse an exit with settings pending apply.

After upgrading, the next `lvt apply` refreshes badged icons that used the old default with the new `LVT` text. The profile's `launcher_app` and any explicit `badge` still determine the launcher name and badge text.

`lvt remove` unloads and deletes all marked LaunchAgents and deletes all marked Finder and command launchers for your account, including those absent from the configuration. You can reuse the configuration and consult the logs after removal.
