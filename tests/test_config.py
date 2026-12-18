# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from launchviatunnel.config import ConfigError, load_config
from launchviatunnel.errors import UsageError

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "config.toml"
EXIT = '[exit.home]\nhosts = ["server"]\n'
APP = '[app.editor]\nbundle = ["/Applications/Example Editor.app"]\n'


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    path = home / ".config/launchviatunnel/config.toml"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST", "1")
    monkeypatch.setenv("LAUNCHVIATUNNEL_TEST_BASE", str(tmp_path))
    return path


def _cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "launchviatunnel", "config", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def _invalid(path, source):
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.exit_code == 2
    assert {problem.code for problem in caught.value.problems} == {"config-invalid"}
    assert all(str(path) in problem.message for problem in caught.value.problems)
    return [problem.message for problem in caught.value.problems]


def test_defaults_and_exit_lookup(config_file):
    config_file.write_text(EXIT + '[app.assistant]\nprogram = ["assistant"]\n')
    config = load_config(config_file)
    assert config.require_exit("home").settings == {
        "kind": "ssh",
        "hosts": ["server"],
        "check": None,
        "socks_port": 17881,
        "http_port": 17880,
    }
    app = config.apps["assistant"]
    assert app.exit == "home"
    assert app.bundle == app.program_args == ()
    assert app.program == ("assistant",)
    assert app.bundle_flags == "none"
    assert not app.reopen_after_update
    assert app.launcher_app is app.launcher_command is None
    assert app.launcher_mode == "native"
    assert app.badge == "LVT"
    assert app.icon == "plain"
    assert config.check_url == "https://api.ipify.org"
    with pytest.raises(UsageError) as caught:
        config.require_exit("office")
    assert caught.value.exit_code == 2
    assert caught.value.problems[0].code == "unknown-exit"
    assert "office" in caught.value.problems[0].message


def test_fields_at_boundaries(config_file):
    name = "a" + "0" * 30 + "-"
    config_file.write_text(
        f"""
[exit.{name}]
kind = "ssh"
hosts = ["a", "server-vm"]
check = ["/some dir/check-route", "--host={{host}}/", "{{host}}"]
socks_port = 1024
http_port = 65535

[app.{name}]
exit = "{name}"
bundle = ["/Example Editor.app"]
program = ["assistant", "/opt/assistant"]
program_args = ["", "two words"]
bundle_flags = "chromium"
reopen_after_update = true
launcher_app = "Editor via Home"
launcher_command = "assistant-home"
badge = "αβγ"
icon = "badged"

[check]
url = "https://[::1]:444/@check?key=a@b"
""",
        encoding="utf-8",
    )
    config = load_config(config_file)
    exit_config = config.exits[name]
    assert (exit_config.socks_port, exit_config.http_port) == (1024, 65535)
    assert exit_config.check == ("/some dir/check-route", "--host={host}/", "{host}")
    app = config.apps[name]
    assert app.bundle_flags == "chromium" and app.reopen_after_update
    assert app.launcher_app == "Editor via Home"
    assert app.badge == "αβγ" and app.icon == "badged"
    assert app.program_args == ("", "two words")
    assert config.check_url == "https://[::1]:444/@check?key=a@b"


@pytest.mark.parametrize(
    ("setting", "key"),
    [
        ('kind = "socks"', "kind"),
        ("kind = 1", "kind"),
        ('hosts = "server"', "hosts"),
        ("hosts = []", "hosts"),
        ('hosts = [""]', "hosts"),
        ('hosts = ["server vm"]', "hosts"),
        ('hosts = ["server\\tvm"]', "hosts"),
        ('hosts = ["server", 10]', "hosts"),
        ('check = "check-route"', "check"),
        ("check = []", "check"),
        ('check = ["", "{host}"]', "check"),
        ('check = ["{host}"]', "check"),
        ('check = ["checks/{host}", "--target={host}"]', "check"),
        ('check = ["check-route", true, "{host}"]', "check"),
        ('check = ["check-route", "server"]', "check"),
        ('check = ["check-route", "{other}", "{host}"]', "check"),
        ('check = ["check-route", "{host", "{host}"]', "check"),
        ("socks_port = 1023", "socks_port"),
        ("socks_port = true", "socks_port"),
        ("http_port = 65536", "http_port"),
        ("http_port = 17880.0", "http_port"),
        ('http_port = "17880"', "http_port"),
        ("extra = 1", "extra"),
    ],
)
def test_invalid_exit_fields(config_file, setting, key):
    source = "[exit.home]\n" if key == "hosts" else EXIT
    messages = _invalid(config_file, source + setting + "\n")
    assert len(messages) == 1
    assert f"exit.home.{key}:" in messages[0]


@pytest.mark.parametrize(
    ("setting", "key"),
    [
        ("exit = false", "exit"),
        ('exit = "office"', "exit"),
        ('bundle = ["/Example"]', "bundle"),
        ('bundle = ["Example.app"]', "bundle"),
        ('bundle = "/Example.app"', "bundle"),
        ('program = ["folder/assistant"]', "program"),
        ('program = [""]', "program"),
        ('program = "assistant"', "program"),
        ('program_args = ["", false]', "program_args"),
        ('program_args = "a flag"', "program_args"),
        ('bundle_flags = "other"', "bundle_flags"),
        ("bundle_flags = 2", "bundle_flags"),
        ("reopen_after_update = 1", "reopen_after_update"),
        ('launcher_app = "a/b"', "launcher_app"),
        ('launcher_app = ""', "launcher_app"),
        ('launcher_command = "/assistant"', "launcher_command"),
        ('launcher_command = "lvt"', "launcher_command"),
        ('launcher_command = "launchviatunnel"', "launcher_command"),
        ('launcher_command = "LVT"', "launcher_command"),
        ('launcher_command = "LaunchViaTunnel"', "launcher_command"),
        ('launcher_command = ".."', "launcher_command"),
        ('badge = "abcd"', "badge"),
        ("badge = 123", "badge"),
        ('icon = "custom"', "icon"),
        ("icon = []", "icon"),
        ("extra = 1", "extra"),
    ],
)
def test_invalid_app_fields(config_file, setting, key):
    app = '[app.editor]\nprogram = ["editor"]\n' if key == "bundle" else APP
    if key == "launcher_command":
        app += 'program = ["editor"]\n'
    messages = _invalid(config_file, EXIT + app + setting + "\n")
    assert len(messages) == 1
    assert f"app.editor.{key}:" in messages[0]


@pytest.mark.parametrize(
    ("setting", "key"),
    [
        ('bundle_flags = "chromium"', "bundle_flags"),
        ("reopen_after_update = true", "reopen_after_update"),
        ("reopen_after_update = false", "reopen_after_update"),
        ('launcher_app = "Editor"', "launcher_app"),
        ('badge = ""', "badge"),
        ('icon = "plain"', "icon"),
    ],
)
def test_bundle_options_require_bundle(config_file, setting, key):
    messages = _invalid(
        config_file, EXIT + '[app.editor]\nprogram = ["editor"]\n' + setting + "\n"
    )
    assert len(messages) == 1
    assert f"app.editor.{key}: requires bundle" in messages[0]


@pytest.mark.parametrize("mode", ["native", "gateway"])
def test_explicit_launcher_mode_requires_launcher_app(config_file, mode):
    messages = _invalid(config_file, EXIT + APP + f'launcher_mode = "{mode}"\n')
    assert len(messages) == 1
    assert "app.editor.launcher_mode: requires launcher_app" in messages[0]


@pytest.mark.parametrize("value", ['"foreground"', "[]", "true"])
def test_invalid_launcher_mode(config_file, value):
    source = EXIT + APP + f'launcher_app = "Editor"\nlauncher_mode = {value}\n'
    (message,) = _invalid(config_file, source)
    assert 'app.editor.launcher_mode: expected "native" or "gateway".' in message


def test_gateway_mode_with_launcher_app_requires_bundle(config_file):
    source = (
        EXIT + '[app.editor]\nprogram = ["editor"]\n'
        'launcher_app = "Editor"\nlauncher_mode = "gateway"\n'
    )
    (message,) = _invalid(config_file, source)
    assert "app.editor.launcher_app: requires bundle" in message


@pytest.mark.parametrize("mode", ["native", "gateway"])
def test_launcher_mode_in_check_and_show(config_file, mode):
    source = EXIT + APP + 'launcher_app = "Editor"\n'
    config_file.write_text(source)
    digest = load_config(config_file).require_exit("home").digest
    config_file.write_text(source + f'launcher_mode = "{mode}"\n')

    check = _cli("check", "--json")
    assert check.returncode == 0, check.stderr
    assert json.loads(check.stdout)["ok"] is True
    show = _cli("show")
    assert show.returncode == 0, show.stderr
    effective = json.loads(show.stdout)
    assert effective["app"]["editor"]["launcher_mode"] == mode
    assert effective["exit"]["home"]["digest"] == digest


@pytest.mark.parametrize(
    "setting", ['launcher_command = "editor-home"', "bundle = []\nprogram = []"]
)
def test_app_needs_candidates_for_the_requested_launcher(config_file, setting):
    app = APP if setting.startswith("launcher_command") else "[app.editor]\n"
    messages = _invalid(config_file, EXIT + app + setting + "\n")
    assert len(messages) == 1
    assert "requires program" in messages[0] or "supply at least one" in messages[0]


@pytest.mark.parametrize(
    "value", ['"http://example.com"', '"https://"', '"https://host:65536"', "42", "[]"]
)
def test_check_url(config_file, value):
    messages = _invalid(config_file, f"[check]\nurl = {value}\n")
    assert len(messages) == 1
    assert "check.url:" in messages[0]


@pytest.mark.parametrize("userinfo", ["probe-user:probe-secret", "probe-user", ""])
def test_check_url_rejects_userinfo_without_echoing_it(config_file, userinfo):
    config_file.write_text(f'[check]\nurl = "https://{userinfo}@origin.test/"\n')
    result = _cli("check", "--json")
    assert result.returncode == 2
    assert "check.url:" in json.loads(result.stdout)["problems"][0]["message"]
    for value in ("probe-user", "probe-secret", "origin.test"):
        assert value not in result.stdout + result.stderr


def test_multiple_exits_require_explicit_choice(config_file):
    source = (
        '[exit.office]\nhosts = ["server"]\nsocks_port = 2001\nhttp_port = 2002\n'
        + EXIT
        + APP
    )
    messages = _invalid(config_file, source)
    assert len(messages) == 1
    assert "app.editor.exit: choose an exit" in messages[0]
    config_file.write_text(source + 'exit = "office"\n')
    config = load_config(config_file)
    assert list(config.exits) == ["office", "home"]
    assert config.apps["editor"].exit == "office"


def test_no_exit_for_app(config_file):
    messages = _invalid(config_file, APP)
    assert len(messages) == 1
    assert "app.editor.exit: define an exit" in messages[0]


def test_duplicate_ports_include_defaults(config_file):
    messages = _invalid(
        config_file,
        EXIT
        + '[exit.office]\nhosts = ["server"]\nsocks_port = 17880\nhttp_port = 2002\n',
    )
    assert len(messages) == 1
    assert (
        "exit.office.socks_port: 17880 is already used by exit.home.http_port"
        in messages[0]
    )
    messages = _invalid(config_file, EXIT + "http_port = 17881\n")
    assert len(messages) == 1
    assert (
        "exit.home.http_port: 17881 is already used by exit.home.socks_port"
        in messages[0]
    )


@pytest.mark.parametrize(
    "app, command",
    [("Editor via Home", "editor-home"), ("editor via HOME", "Editor-Home")],
)
def test_duplicate_launchers(config_file, app, command):
    first = """[app.editor]
bundle = ["/Example.app"]
program = ["editor"]
launcher_app = "Editor via Home"
launcher_command = "editor-home"
"""
    second = f"""[app.assistant]
bundle = ["/Assistant.app"]
program = ["assistant"]
launcher_app = "{app}"
launcher_command = "{command}"
"""
    messages = _invalid(config_file, EXIT + first + second)
    assert len(messages) == 2
    for key, value in [("launcher_app", app), ("launcher_command", command)]:
        assert any(
            f"app.assistant.{key}: {value!r} is already used by app.editor.{key}"
            in message
            for message in messages
        )


@pytest.mark.parametrize("name", ["a" * 33, "0home", "Home", "a_b", ""])
def test_named_table_rules(config_file, name):
    messages = _invalid(
        config_file,
        f'[exit."{name}"]\nhosts = ["server"]\n[app."{name}"]\nprogram = ["editor"]\n',
    )
    assert any(f"exit.{name}: names must start" in message for message in messages)
    assert any(f"app.{name}: names must start" in message for message in messages)


def test_malformed_table_types(config_file):
    messages = _invalid(
        config_file, 'exit = false\ncheck = []\n[app]\neditor = "editor"\n'
    )
    assert len(messages) == 3
    for key in ("exit", "app.editor", "check"):
        assert any(f"{key}: expected a table" in message for message in messages)


def test_reports_all_errors_from_one_document(config_file):
    source = """
[unknown]
[exit.home]
kind = "socks"
hosts = ["server vm"]
check = ["check-route", "{other}"]
socks_port = 1024
http_port = 1024
extra = "key"
[app.editor]
program = ["editor"]
program_args = [1]
badge = "long"
icon = "custom"
[check]
url = "http://server"
"""
    messages = _invalid(config_file, source)
    expected = [
        "configuration.unknown",
        "exit.home.kind",
        "exit.home.hosts",
        "exit.home.check",
        "exit.home.http_port",
        "exit.home.extra",
        "app.editor.program_args",
        "app.editor.badge: expected a string of at most three characters.",
        "app.editor.badge: requires bundle.",
        'app.editor.icon: expected "badged" or "plain".',
        "app.editor.icon: requires bundle.",
        "check.url",
    ]
    assert len(messages) == len(expected)
    assert all(any(detail in message for message in messages) for detail in expected)
    result = _cli("check", "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["data"] == {
        "path": str(config_file),
        "exits": ["home"],
        "apps": ["editor"],
    }
    assert [problem["message"] for problem in payload["problems"]] == messages
    assert all(message in result.stderr for message in messages)


def test_exit_digest(config_file):
    source = """[exit.home]
hosts = ["server-vm", "server"]
check = ["./checks/check-route", "{host}"]
"""
    config_file.write_text(source)
    exit_config = load_config(config_file).require_exit("home")
    settings = {
        "kind": "ssh",
        "hosts": ["server-vm", "server"],
        "check": ["./checks/check-route", "{host}"],
        "socks_port": 17881,
        "http_port": 17880,
    }
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    assert exit_config.settings == settings
    assert exit_config.digest == digest
    config_file.write_text("""[exit.home]
check = ["./checks/check-route", "{host}"]
http_port = 17880
kind = "ssh"
hosts = ["server-vm", "server"]
socks_port = 17881
""")
    assert load_config(config_file).require_exit("home").digest == digest
    for modified in (
        source.replace('"server-vm", "server"', '"server", "server-vm"'),
        source + "http_port = 2000\n",
        source.replace('"{host}"', '"{host}", "--quiet"'),
    ):
        config_file.write_text(modified)
        assert load_config(config_file).require_exit("home").digest != digest


@pytest.mark.parametrize(
    ("source", "location"),
    [
        (b"[exit.home]\nhosts = @\n", "line 2, column 9"),
        (b"[exit.home]\r\nhosts = [", "line 2, column 10"),
        (b"[exit.home]\nhosts = [\n", "line 3, column 1"),
        (b"[exit.home]\n# \xff\n", "line 2, column 3"),
    ],
)
def test_parse_error_reports_path_and_location(config_file, source, location):
    config_file.write_bytes(source)
    result = _cli("check", "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["data"] == {"path": str(config_file), "exits": [], "apps": []}
    assert len(payload["problems"]) == 1
    problem = payload["problems"][0]
    assert problem["code"] == "config-invalid"
    assert str(config_file) in problem["message"]
    assert location in problem["message"]
    assert problem["message"] in result.stderr
    show = _cli("show")
    assert show.returncode == 2
    assert str(config_file) in show.stderr and not show.stdout


@pytest.mark.parametrize("source", [None, "[exit.home", "[exit.home]\nhosts = []"])
def test_config_errors_suggest_rechecking(config_file, source):
    if source is not None:
        config_file.write_text(source)
    with pytest.raises(ConfigError) as caught:
        load_config(config_file)
    assert all("lvt config check" in problem.fix for problem in caught.value.problems)


def test_config_path_and_missing_file(config_file):
    result = _cli("path")
    assert result.returncode == 0
    assert result.stdout == f"{config_file}\n" and not result.stderr
    assert not config_file.exists()
    result = _cli("check", "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["data"] == {"path": str(config_file), "exits": [], "apps": []}
    assert len(payload["problems"]) == 1
    assert str(config_file) in result.stderr
    assert not config_file.exists()


def test_example_and_commands(config_file):
    config_file.write_bytes(EXAMPLE.read_bytes())
    config = load_config(config_file)
    assert set(config.exits) == {"home", "office"}
    assert list(config.apps) == ["editor", "assistant"]
    result = _cli("check", "--json")
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["problems"] == []
    assert payload["data"] == {
        "path": str(config_file),
        "exits": ["home", "office"],
        "apps": ["editor", "assistant"],
    }
    show = _cli("show")
    assert show.returncode == 0 and not show.stderr
    effective = json.loads(show.stdout)
    assert show.stdout.startswith('{\n  "exit":')
    assert effective["check"] == {"url": "https://api.ipify.org"}
    assert effective["exit"]["home"] == {
        **config.exits["home"].settings,
        "digest": config.exits["home"].digest,
    }
    assert effective["app"]["editor"]["badge"] == "LVT"
    assert effective["app"]["editor"]["icon"] == "plain"
    assert effective["app"]["editor"]["launcher_app"] == "Example Editor via LVT"
    assert effective["app"]["assistant"]["program_args"] == ["--no-daemon"]
