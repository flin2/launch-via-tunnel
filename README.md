# LaunchViaTunnel

LaunchViaTunnel (`lvt`) is a macOS command-line tool that launches selected desktop apps and command-line programs with proxy settings for an SSH exit. The *tunnel* is the SSH connection from your Mac to the exit. Apps that honor the settings connect to a local HTTP or SOCKS5 listener, and the tunnel opens their connections from the exit. The exit needs an SSH server that permits TCP forwarding.

Use it to reach services that answer only from a particular network, such as a campus, an office or a home, and to keep one application on a network you choose without moving the whole computer. You are responsible for the terms of the services you use and the rules of the networks you route through.

## Limits

The proxy fails requests when the exit is unavailable. A firewall is needed to enforce which traffic an app can send. Apps and helpers that ignore the proxy settings can connect directly, and the proxy handles TCP only. Browser sign-in that opens in a separate app follows that app's settings. Traffic initiated on a service's own servers follows that service's network.

The listeners accept connections from any process on your Mac. See the [security notes](https://github.com/flin2/launch-via-tunnel/blob/main/SECURITY.md) before setting up an exit.

## Install

Use Python 3.11 or later and the system OpenSSH client (8.7 or later). macOS 13 is the provisional minimum. Testing has been on newer macOS versions.

Install from PyPI with either tool.

```sh
uv tool install launch-via-tunnel
```

```sh
pipx install launch-via-tunnel
```

Both `lvt` and `launchviatunnel` are installed.

```sh
lvt --version
lvt --help
```

## Guides

- [Quick start](https://github.com/flin2/launch-via-tunnel/blob/main/docs/quick-start.md) for one exit and a desktop launcher
- [Configuration](https://github.com/flin2/launch-via-tunnel/blob/main/docs/configuration.md) for all keys and defaults
- [App profiles](https://github.com/flin2/launch-via-tunnel/blob/main/docs/app-profiles.md) for programs, bundles and updates
- [Using TunnelHolder](https://github.com/flin2/launch-via-tunnel/blob/main/docs/tunnelholder.md) for exits reached through a holder
- [Troubleshooting](https://github.com/flin2/launch-via-tunnel/blob/main/docs/troubleshooting.md) for launch, SSH and proxy problems
- [Example TOML files](https://github.com/flin2/launch-via-tunnel/tree/main/examples)
