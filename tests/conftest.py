# SPDX-License-Identifier: GPL-3.0-or-later

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from standins import MAC_PROGRAMS, Standins, Unavailable


def pytest_addoption(parser):
    parser.addoption(
        "--live",
        action="store_true",
        help="Run tests that need a real application, exit, or update.",
    )


def pytest_collection_modifyitems(config, items):
    if config.getoption("--live"):
        return

    skip_live = pytest.mark.skip(reason="requires --live")
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip_live)


@pytest.fixture
def tmp_path(request):
    base = os.environ.get("LAUNCHVIATUNNEL_TEST_BASE")
    if base is None:
        yield request.getfixturevalue("tmp_path")
    else:
        with TemporaryDirectory(dir=base, prefix="lvt-") as directory:
            yield Path(directory).resolve()


@pytest.fixture(autouse=True)
def standins(tmp_path, monkeypatch, request):
    with Standins(
        tmp_path / "standins", test_base=os.environ.get("LAUNCHVIATUNNEL_TEST_BASE")
    ) as rig:
        for name, value in rig.variables.items():
            monkeypatch.setenv(name, value)
        try:
            if request.node.get_closest_marker("macos"):
                if sys.platform != "darwin":
                    pytest.skip("requires macOS system tools")
                for name in MAC_PROGRAMS:
                    rig.require(name)
                rig.real_programs(MAC_PROGRAMS)
            if request.node.get_closest_marker("sshd"):
                rig.sshd()
        except Unavailable as error:
            pytest.skip(str(error))
        yield rig


@pytest.fixture
def sshd(request, standins):
    if not request.node.get_closest_marker("sshd"):
        pytest.fail("the sshd fixture requires the sshd marker")
    return standins.ssh_alias


@pytest.fixture
def real_lsof(standins):
    try:
        return standins.require("lsof")
    except Unavailable as error:
        pytest.skip(str(error))


@pytest.fixture
def http_origin(standins):
    return standins.origin()


@pytest.fixture
def https_origin(standins):
    try:
        return standins.origin(tls=True)
    except Unavailable as error:
        pytest.skip(str(error))
