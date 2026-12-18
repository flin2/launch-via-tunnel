# Security

LaunchViaTunnel sets proxy variables and, when requested, Chromium switches for apps it launches. Use a firewall to enforce routing. An app or helper can ignore the settings and connect directly. UDP and traffic initiated by a service's own servers are outside the proxy's scope.

- HTTP and SOCKS5 bind to `127.0.0.1`. Any process on the Mac can connect to them without authentication. While the running service waits for a usable tunnel, the HTTP listener returns an error and the SOCKS port has no forward.
- The SSH connection encrypts traffic from the Mac to the exit. HTTPS stays encrypted to the origin through `CONNECT`. The exit can see destinations and the contents of plain HTTP requests. Use exits you trust.
- Each route needs a fresh SSH login with prompting, shared control connections and agent forwarding disabled. OpenSSH handles authentication and host trust through your SSH configuration. Verify host key fingerprints through a trusted channel. The `doctor` login check requires a known host key and disables host key updates.
- Keep SSH passphrases in your SSH tooling, such as the macOS Keychain. Use a trusted executable for any configured host check. Keep credentials out of check command arguments and the HTTPS probe URL, since the service definition and reporting can expose those values.
- Generated files carry a LaunchViaTunnel marker. The apply and remove operations act on marked files. Treat state, diagnostics and logs as private. They can include hostnames, paths and probe details. Logs are local, use private permissions and are appended without rotation.

## Report a vulnerability

Use [GitHub's private vulnerability reporting form](https://github.com/flin2/launch-via-tunnel/security/advisories/new) if it is available. Include the version from `lvt --version`, your macOS version, the impact and a minimal reproduction with credentials and identifying details removed.

If private reporting is unavailable, open a [public issue](https://github.com/flin2/launch-via-tunnel/issues/new) asking for a private contact method. Wait for a private channel before sharing the reproduction or vulnerability details.
