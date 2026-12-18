# Using TunnelHolder

An exit can be reached using any suitable SSH alias. If you use TunnelHolder, list its generated aliases for the same destination in the order you prefer. For example, use `server-vm` for a path via the `vm` holder, then fall back to `server`, the destination's base alias.

```toml
[exit.home]
hosts = ["server-vm", "server"]
check = ["tunnelholder", "check", "{host}", "--no-login"]
```

The optional check receives the alias and must succeed within 20 seconds. The `--no-login` flag leaves the fresh noninteractive SSH login to LaunchViaTunnel. Start the holder and its network connection separately so the alias works when the service tries it. LaunchViaTunnel uses the SSH connection to the exit as its tunnel, while TunnelHolder's tunnel is the network connection it keeps on the holder.

Run `lvt apply` from a shell where `tunnelholder` is on `PATH`, or use its absolute path as the first item in `check`. To check both routes independently, including a standby while another route is in use, run `lvt doctor`.

```sh
tunnelholder check server-vm --no-login
lvt apply
lvt doctor
lvt proxy status home
```

If the check fails, inspect the command's output and the exit log at `~/Library/Logs/launchviatunnel/home.log`. The proxy skips hosts whose check fails and tries the next alias. An existing healthy tunnel stays in use even if a preferred alias recovers.
