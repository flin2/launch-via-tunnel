# Troubleshooting

## A Finder launcher appears to do nothing

A missing bundle, running copy or unavailable proxy can stop the launch. Quit any running copy of the editor. Run the installed launcher from a terminal to see its message.

```sh
"$HOME/Applications/Example Editor via LVT.app/Contents/MacOS/launcher"
lvt status
```

`lvt open editor` runs the editor executable directly and can succeed even when Finder fails. Quit the editor again, open **Example Editor via LVT** in Finder and check `lvt status`. Look for new failure messages in the private log at `~/Library/Logs/launchviatunnel/launch.editor.log`.

If the launch log reports a different mode, run `lvt apply` if you have not already applied the change. A pending native watcher cannot reopen the app after you switch to gateway mode. Open the current launcher in Finder.

If the browser exits immediately in gateway mode, set `launcher_mode = "native"` in its profile and apply.

## A host was skipped or SSH login was refused

The route check may be failing, the login may require a prompt, or the server may refuse forwarding. Use `proxy status` for the skipped hosts and `doctor` to check the SSH options, optional check and noninteractive login for each alias. The service log for `home` is `~/Library/Logs/launchviatunnel/home.log`.

```sh
lvt proxy status home
lvt doctor
ssh -G server
ssh -S none -o BatchMode=yes -o StrictHostKeyChecking=yes -- server true
```

If the fresh login fails, confirm the alias, identity file and trusted host key, and follow the [Keychain setup](quick-start.md#verify-ssh) for a passphrase-protected key. If the check fails, run the configured command by hand with the affected alias. If login works but the forward fails, check the local port and ask the SSH server administrator whether TCP forwarding is allowed.

## A page stalls or the proxy check fails

A stalled request can come from an unavailable tunnel, an unreachable destination or an app using different network settings. Check the exit status and then check both listeners. The listener probe tests only the configured HTTPS URL and reports the first line it receives. It uses the listeners directly, ignores inherited proxy settings and starts no service.

```sh
lvt proxy status home
lvt proxy check home
```

If the service is stopped, use `lvt proxy start home`. If settings changed, use `lvt apply`. A port conflict in the status or log calls for freeing the port or choosing unused ports and applying again. If both listeners reach the probe URL, test the affected destination using a proxy-aware client, and check the app's chosen exit and profile. A TLS probe failure can also come from the probe URL's certificate or Python's local trust store.

## Sign-in opens a browser on a different network

The system may hand sign-in to a browser that is already running separately. That browser follows its own settings. Check the app profile and use the browser's supported proxy settings or a configured browser launcher if the sign-in flow permits it.

```sh
lvt status
lvt proxy check home
```

## A background task or sandbox cannot connect

An app may delegate requests to a previously started daemon or use separate proxy settings for its sandbox. Compare a request via `lvt exec` with the failing action. If the probe succeeds, identify which process made the failing request and follow the app's documented daemon or sandbox proxy settings. See [App profiles](app-profiles.md#proxy-settings-and-verification).

```sh
lvt run assistant
lvt exec --exit home -- curl https://api.ipify.org
```
