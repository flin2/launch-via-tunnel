# Quick start

Set up a `home` exit and launch `editor`, a Chromium-based application, from Finder. First [install LaunchViaTunnel](../README.md#install) and choose an SSH server you can use for TCP forwarding.

## Verify SSH

Use an alias such as `server` in `~/.ssh/config`. Set its real hostname, remote user and identity there as needed. For a first connection, compare the server's host key fingerprint with one supplied through a trusted channel before accepting it.

```sh
/usr/bin/ssh server true
```

### Optional Keychain setup for a passphrase-protected key file

Skip this section if you rely on a separate SSH agent. To let the macOS SSH client retrieve the passphrase from Keychain, set these options inside the existing `Host server` section of `~/.ssh/config`. Keep your other settings and use your actual key path in both places below.

```sshconfig
    IdentityFile ~/.ssh/id_ed25519
    UseKeychain yes
```

Store the passphrase in Keychain, then check that login works even if the agent has no keys loaded after logout. The second command bypasses the agent for this connection only.

```sh
/usr/bin/ssh-add --apple-use-keychain "$HOME/.ssh/id_ed25519"
/usr/bin/ssh -S none -o IdentityAgent=none -o BatchMode=yes -o StrictHostKeyChecking=yes -- server true
```

### Check noninteractive login

For any authentication method, check that a fresh login can run `true` without a prompt and with the host key already trusted. The command should exit successfully.

```sh
/usr/bin/ssh -S none -o BatchMode=yes -o StrictHostKeyChecking=yes -- server true
```

## Configure and apply

Use `lvt config path` to find the file. Create its parent directory if needed.

```sh
lvt config path
mkdir -p "$HOME/.config/launchviatunnel"
```

Save the following configuration with your own alias and bundle path. If the file exists, merge these entries into it and keep the exits, apps and launchers you still use. For other kinds of apps, see [App profiles](app-profiles.md).

```toml
[exit.home]
hosts = ["server"]

[app.editor]
exit = "home"
bundle = ["/Applications/Example Editor.app"]
bundle_flags = "chromium"
launcher_app = "Example Editor via LVT"
```

Validate and preview the configuration from your macOS login session.

```sh
lvt config check
lvt apply --dry-run
```

Review every `delete` line. `lvt apply` removes generated LaunchAgents and launchers omitted from the configuration, stopping services for any omitted exits. When the changes look right, install and load the LaunchAgent and create `~/Applications/Example Editor via LVT.app`.

```sh
lvt apply
```

## Check and launch

Use `lvt proxy start home` to wait for both listeners. Once it reports `home: up`, check the proxy. The two listeners should return the exit's public address using the default address-echo service. See [Troubleshooting](troubleshooting.md) if either check fails.

```sh
lvt proxy start home
lvt status
lvt proxy check home
```

Quit any running copy of the editor. Open **Example Editor via LVT** in Finder, or start the app from a terminal.

```sh
lvt open editor
```

Run `lvt status` again in a terminal. If you started the app from a terminal, use a second one. For this profile, `through proxy` shows that the running app has the expected Chromium proxy switch. Verify connectivity from the app itself by loading a page that shows the exit address.

## Stop or remove

Stopping the service interrupts traffic through it. You can start it again, and launching via `lvt open` or the generated app can also start it on demand.

```sh
lvt proxy stop home
lvt proxy start home
```

Before uninstalling the package, run `lvt remove` to unload and delete all marked LaunchAgents and delete all marked Finder and command launchers for your account. This affects every exit. Your configuration and logs remain.

```sh
lvt remove
```
