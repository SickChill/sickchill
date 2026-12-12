from __future__ import annotations

import socket
import sys
import time
from unittest.mock import Mock, patch

import pytest

from sickchill import settings
from sickchill.helper.event_queue import Events
from sickchill.views.server_settings import SCWebServer


def _wait_until_serving(server: SCWebServer) -> int:
    deadline = time.time() + 5
    while time.time() < deadline:
        if server._serving and server.server is not None:
            return server.server.port
        if not server.is_alive() and not server.alive:
            break
        time.sleep(0.02)
    raise AssertionError("web server did not start listening")


def test_shutdown_releases_the_listen_port():
    server = SCWebServer({"host": "127.0.0.1", "port": 0, "enable_https": False})
    server.start()
    try:
        port = _wait_until_serving(server)
        probe = socket.create_connection(("127.0.0.1", port), timeout=2)
        probe.close()
    finally:
        server.shutdown()
        server.join(10)

    assert server.is_alive() is False
    rebound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        rebound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rebound.bind(("127.0.0.1", port))
    finally:
        rebound.close()


def test_run_honors_shutdown_requested_before_start():
    server = SCWebServer({"host": "127.0.0.1", "port": 0, "enable_https": False})
    server.shutdown()
    server.run()

    assert server.alive is False
    assert server.server is None
    assert server._serving is False


def test_dual_stack_empty_host_listens():
    probe = None
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        probe.bind(("::", 0))
    except OSError:
        pytest.skip("IPv6 is not available")
    finally:
        if probe is not None:
            probe.close()

    server = SCWebServer({"host": "", "port": 0, "enable_https": False})
    server.start()
    try:
        port = _wait_until_serving(server)
        client = socket.create_connection(("::1", port), timeout=2)
        client.close()
    finally:
        server.shutdown()
        server.join(10)
    assert server.is_alive() is False


def _restore_restart_settings(started, no_restart, fullname, args):
    settings.started = started
    settings.NO_RESTART = no_restart
    settings.MY_FULLNAME = fullname
    settings.MY_ARGS = args


@patch("SickChill.os._exit")
@patch("SickChill.subprocess.Popen")
@patch("SickChill.remove_pid_file")
@patch("SickChill.logger")
@patch("sickchill.start.save_all")
@patch("sickchill.start.halt")
def test_restart_spawns_after_web_server_stops(halt, save_all, logger, remove_pid_file, popen, exit_fn):
    from SickChill import SickChill

    saved = (settings.started, settings.NO_RESTART, settings.MY_FULLNAME, settings.MY_ARGS)
    settings.started = {"0": True}
    settings.NO_RESTART = False
    settings.MY_FULLNAME = "/opt/sickchill/SickChill.py"
    settings.MY_ARGS = ["--datadir=/data"]
    try:
        app = SickChill.__new__(SickChill)
        app.web_server = Mock()
        app.web_server.is_alive.return_value = False

        app.shutdown(Events.SystemEvent.RESTART)

        halt.assert_called_once_with()
        save_all.assert_called_once_with()
        app.web_server.shutdown.assert_called_once_with()
        app.web_server.join.assert_called_once_with(10)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        assert args[0][:2] == [sys.executable, settings.MY_FULLNAME]
        assert "--datadir=/data" in args[0]
        assert "--nolaunch" in args[0]
        assert kwargs["start_new_session"] is True
        exit_fn.assert_called_once_with(0)
        logger.shutdown.assert_called()
        remove_pid_file.assert_called_once_with()
    finally:
        _restore_restart_settings(*saved)


@patch("SickChill.os._exit")
@patch("SickChill.subprocess.Popen")
@patch("SickChill.remove_pid_file")
@patch("SickChill.logger")
@patch("sickchill.start.save_all")
@patch("sickchill.start.halt")
def test_restart_does_not_spawn_if_web_server_still_running(halt, save_all, logger, remove_pid_file, popen, exit_fn):
    from SickChill import SickChill

    saved = (settings.started, settings.NO_RESTART, settings.MY_FULLNAME, settings.MY_ARGS)
    settings.started = {"0": True}
    settings.NO_RESTART = False
    settings.MY_FULLNAME = "/opt/sickchill/SickChill.py"
    settings.MY_ARGS = []
    try:
        app = SickChill.__new__(SickChill)
        app.web_server = Mock()
        app.web_server.is_alive.return_value = True

        app.shutdown(Events.SystemEvent.RESTART)

        popen.assert_not_called()
        logger.warning.assert_called()
        exit_fn.assert_called_once_with(0)
        remove_pid_file.assert_called_once_with()
        save_all.assert_called_once_with()
        halt.assert_called_once_with()
    finally:
        _restore_restart_settings(*saved)
