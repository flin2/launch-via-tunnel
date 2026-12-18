# Changelog

## 0.1.0 — 2026-12-18

- Configure SSH exits with local HTTP and SOCKS5 listeners. Each exit can try a list of SSH hosts in order.
- Choose an exit per app profile. Launch command-line programs and desktop apps with `lvt run` and `lvt open`, or generate command and Finder launchers.
- Run a one-off command with an exit's proxy environment using `lvt exec`.
- Opt in to gateway mode for a generated Finder launcher. The running app may retain the launcher's Dock name or icon, depending on the app and macOS. Some browsers may exit immediately in this mode.
- See tunnel and app status with `lvt status`, test both local listeners with `lvt proxy check`, and diagnose SSH and launcher problems with `lvt doctor`.
