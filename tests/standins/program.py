# SPDX-License-Identifier: GPL-3.0-or-later

"""Entry point of the executable stand-ins installed on a test's PATH."""

import contextlib
import hashlib
import json
import os
import plistlib
import signal
import subprocess
import sys
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

from network import LOOPBACK, serve_socks
from state import State

SSH_OPTION_ARGUMENTS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def _ssh_options(args):
    remaining = iter(args)
    options = {}
    for arg in remaining:
        if arg == "--":
            break
        if not arg.startswith("-"):
            return options, arg
        for index, flag in enumerate(arg[1:], 2):
            if flag in SSH_OPTION_ARGUMENTS:
                options[flag] = arg[index:] or next(remaining, "")
                break
            options[flag] = True
    return options, next(remaining, "")


def _real_ssh(state, pid, args, configuration, *, forwarding):
    if "F" in _ssh_options(args)[0] or any(arg.startswith("-F") for arg in args):
        print("The SSH stand-in supplies its own configuration", file=sys.stderr)
        return 2
    command = [configuration["real"]["ssh"], "-F", configuration["ssh_config"], *args]
    state.record("execs", program="ssh", pid=pid, args=command)
    if forwarding:
        state.update("real_forwards", **{str(pid): configuration["ssh_config"]})
    os.execv(command[0], command)


def _ssh(state, pid, args, configuration):
    options, host = _ssh_options(args)
    if "G" in options or configuration.get("sshd"):
        return _real_ssh(
            state,
            pid,
            args,
            configuration,
            forwarding="D" in options and "G" not in options,
        )
    if "D" in options:
        address, _, port = options["D"].rpartition(":")
        if address not in ("", LOOPBACK):
            print("The SOCKS stand-in listens only on loopback", file=sys.stderr)
            return 255
        if configuration["socks"].get("ignore_term"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            return serve_socks(state, int(port), pid)
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 255
    return _reply(configuration.get("login", {}).get(host, {}))


def _reply(reply):
    time.sleep(reply.get("delay", 0))
    if "stdout" in reply:
        print(reply["stdout"], end="")
    if "stderr" in reply:
        print(reply["stderr"], end="", file=sys.stderr)
    return reply.get("code", 0)


def _launchctl(state, args):
    action, *parameters = args
    target = parameters[0]
    with state.edit() as data:
        agents = data.setdefault("agents", {})
        if action == "bootstrap":
            path = _under_home(parameters[1])
            definition = path.read_bytes()
            job = plistlib.loads(definition)
            label = job["Label"]
            key = f"{target}/{label}"
            if agents.get(key, {}).get("loaded"):
                return 1
            agents[key] = {
                "loaded": True,
                "plist_sha256": hashlib.sha256(definition).hexdigest(),
            }
            if label.startswith("launchviatunnel-test.watch."):
                environment = job["EnvironmentVariables"]
                assert environment["LAUNCHVIATUNNEL_TEST"] == "1"
                assert environment["HOME"] == os.environ["HOME"]
                assert environment["PATH"] == os.environ["PATH"]
                with _under_home(job["StandardErrorPath"]).open("ab") as log:
                    process = subprocess.Popen(
                        job["ProgramArguments"],
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=log,
                        start_new_session=True,
                    )
                agents[key]["watch_pid"] = process.pid
                data.setdefault("watch_jobs", []).append(
                    {
                        "target": key,
                        "path": str(path),
                        "mode": path.stat().st_mode,
                        "job": job,
                    }
                )
            return 0
        if action == "enable":
            return 0
        agent = agents.get(target)
        if not agent or not agent.get("loaded"):
            return 1
        if action == "bootout":
            watch_pid = agent.get("watch_pid")
            if watch_pid is not None and watch_pid != os.getpid():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(watch_pid, signal.SIGTERM)
            agent["remaining_polls"] = agent.get("unload_polls", 0)
        elif action != "print":
            return 2
        if "remaining_polls" in agent:
            remaining = agent["remaining_polls"]
            if remaining == 0:
                del agents[target]
                return int(action == "print")
            if action == "print" and remaining > 0:
                agent["remaining_polls"] -= 1
    return 0


def _ps(processes, args):
    if args == ["-axww", "-o", "pid=,comm="]:
        for pid, entry in processes.items():
            print(pid, entry["comm"])
        return 0
    if args[:4] == ["-ww", "-o", "args=", "-p"] and len(args) == 5:
        entry = processes.get(args[4])
        if entry:
            print(entry["args"])
            return 0
        return 1
    return 2


def _lsof(state, args):
    if args[:1] == ["-w"]:
        args = args[1:]
    if (
        len(args) != 6
        or args[:3] != ["-nP", "-a", "-p"]
        or args[5:] != ["-sTCP:LISTEN"]
    ):
        return 1
    pid, target = args[3:5]
    port = state.read().get("listeners", {}).get(pid)
    return int(
        port is None or target != f"-iTCP@{LOOPBACK}:{port}" or not state.alive(pid)
    )


def _under_home(path):
    path = Path(path).resolve()
    if not path.is_relative_to(Path(os.environ["HOME"]).resolve()):
        raise ValueError(f"Stand-in path is outside the test home: {path}")
    return path


def _icon(action, args):
    if action == "osascript":
        source, iconset, _ = args[-3:]
        directory = _under_home(iconset)
        directory.mkdir(exist_ok=True)
        (directory / "icon_16x16.png").write_bytes(_under_home(source).read_bytes())
    else:
        source = next(arg for arg in args if arg.endswith(".iconset"))
        output = (
            args[args.index("-o") + 1]
            if "-o" in args
            else Path(source).with_suffix(".icns")
        )
        _under_home(output).write_bytes(
            (_under_home(source) / "icon_16x16.png").read_bytes()
        )
    return 0


def _workspace(state, payload, configuration):
    request = json.loads(payload)
    bundle = _under_home(request["bundle"])
    plist = _under_home(bundle / "Contents/Info.plist")
    info = plistlib.loads(plist.read_bytes())
    executable = _under_home(bundle / "Contents/MacOS" / info["CFBundleExecutable"])
    environment = {
        key: value
        for key, value in os.environ.items()
        if key in {"HOME", "TMPDIR", "PATH"} or key.startswith("LAUNCHVIATUNNEL_")
    }
    process = subprocess.Popen(
        [executable, *request["arguments"]],
        env=environment | request["environment"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 4
    while str(process.pid) not in state.read().get("processes", {}):
        if process.poll() is not None or time.monotonic() >= deadline:
            return 1
        time.sleep(0.01)
    options = configuration.get("workspace", {})
    if "update" in options:
        info["CFBundleVersion"] = options["update"]
        plist.write_bytes(plistlib.dumps(info))
    result = {
        "pid": process.pid,
        "bundle": str(bundle),
        "executable": str(executable),
        "terminated": False,
        "reused": False,
    }
    print(json.dumps(result | options.get("response", {})))
    return 0


def _application_request(state, pid, args, *, desktop):
    url = os.environ.get("LAUNCHVIATUNNEL_STANDIN_REQUEST")
    if url is None:
        return
    origin = urlsplit(url)
    if (origin.scheme, origin.hostname) != ("http", "origin.test") or not origin.port:
        raise ValueError("Stand-in request must target the fixture's origin")

    if desktop:
        switch = "--proxy-server="
        address = next(
            (arg.removeprefix(switch) for arg in args if arg.startswith(switch)), ""
        )
    else:
        address = os.environ.get("http_proxy", "")
    proxy = urlsplit(address)
    if (proxy.scheme, proxy.hostname) != ("http", LOOPBACK) or not proxy.port:
        raise ValueError("Stand-in request requires a loopback HTTP proxy")
    with closing(HTTPConnection(LOOPBACK, proxy.port, timeout=5)) as connection:
        connection.request("GET", url)
        response = connection.getresponse()
        state.record(
            "application_responses",
            pid=pid,
            url=url,
            status=response.status,
            body=response.read().decode(),
        )


def _application(state, pid, executable, args, *, stay):
    with state.edit() as data:
        data.setdefault("applications", []).append(
            {
                "pid": pid,
                "executable": executable,
                "args": args,
                "env": dict(os.environ),
            }
        )
        if stay:
            data.setdefault("processes", {})[str(pid)] = {
                "comm": executable,
                "args": " ".join((executable, *args)),
            }
    try:
        _application_request(state, pid, args, desktop=stay)
        if not stay:
            return 0
        while True:
            signal.pause()
    finally:
        if stay:
            with state.edit() as data:
                data["processes"].pop(str(pid), None)


def _exit_on_signal(signum, _):
    raise SystemExit(128 + signum)


def main():
    program, executable, *args = sys.argv[1:]
    state_path = os.environ.get("LAUNCHVIATUNNEL_STANDINS_STATE")
    if state_path is None:
        state_path = Path(os.environ["HOME"]) / "standins.json"
    state = State(state_path)
    pid = os.getpid()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _exit_on_signal)
    with state.track(pid):
        state.record("calls", program=program, args=args, pid=pid)
        configuration = state.read()
        if configuration.get("closing"):
            return 1
        if program == "ssh":
            return _ssh(state, pid, args, configuration)
        # Even real-tool tests must never register or launch an app through the workspace.
        if program == "osascript" and len(args) == 5 and args[3] == "simulate":
            reply = configuration.get("replies", {}).get(program)
            if reply:
                return _reply(reply)
            return _workspace(state, args[4], configuration)
        if program in configuration.get("real_programs", ()):
            real = configuration["real"][program]
            if not real:
                print(f"{program} is unavailable", file=sys.stderr)
                return 127
            os.execv(real, [real, *args])
        if program == "check":
            replies = configuration.get("check", {})
            return _reply(next((replies[arg] for arg in args if arg in replies), {}))
        if program == "ps":
            return _ps(configuration.get("processes", {}), args)
        if program == "lsof":
            return _lsof(state, args)
        if program in {"app", "command"}:
            return _application(state, pid, executable, args, stay=program == "app")

        reply = configuration.get("replies", {}).get(program, {})
        code = _reply(reply)
        if code:
            return code
        if program == "launchctl":
            return _launchctl(state, args)
        return _icon(program, args)


if __name__ == "__main__":
    sys.exit(main())
