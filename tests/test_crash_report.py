#
# Copyright (C) 2026 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import pytest

from gns3server.crash_report import SENTRY_SDK_AVAILABLE, CrashReport


@pytest.fixture
def fresh_crash_report():
    """Keep the singleton out of other tests."""
    previous = CrashReport._instance
    CrashReport._instance = None
    yield
    CrashReport._instance = previous


@pytest.fixture
def sentry_sdk():
    """
    Import the Sentry SDK, skipping the test if it is not installed,
    and reset the process-global SDK state around the test.
    """

    sentry_sdk = pytest.importorskip("sentry_sdk")
    sentry_sdk.init(dsn=None, default_integrations=False)
    yield sentry_sdk
    sentry_sdk.init(dsn=None, default_integrations=False)


@pytest.mark.skipif(not SENTRY_SDK_AVAILABLE, reason="sentry-sdk is not installed")
def test_crash_report_init_does_not_raise(fresh_crash_report):
    # Regression test: the server must not crash at startup when the
    # installed sentry-sdk version changed its scope API (issue #3130).
    assert CrashReport.instance() is not None


def test_crash_report_is_not_initialized_when_report_errors_is_disabled(config, fresh_crash_report, sentry_sdk):
    # issue #3357: no client, no transport and no worker thread must be
    # armed when crash reporting is turned off.
    config.update_config({"Server": {"report_errors": False}})
    CrashReport.instance()
    assert sentry_sdk.get_client().transport is None


def test_crash_report_is_initialized_when_report_errors_is_enabled(config, fresh_crash_report, sentry_sdk):
    CrashReport.instance()
    client = sentry_sdk.get_client()
    assert client.transport is not None
    assert client.dsn == CrashReport.DSN


def test_crash_report_follows_report_errors_setting_changes(config, fresh_crash_report, sentry_sdk):
    CrashReport.instance()
    assert sentry_sdk.get_client().transport is not None

    # turning the setting off tears down the transport and captures become no-ops
    config.update_config({"Server": {"report_errors": False}})
    assert sentry_sdk.get_client().transport is None
    assert sentry_sdk.capture_message("crash reporting is disabled") is None

    # and it can be turned back on without restarting the server
    config.update_config({"Server": {"report_errors": True}})
    client = sentry_sdk.get_client()
    assert client.transport is not None
    assert client.dsn == CrashReport.DSN


def test_crash_report_is_not_reinitialized_on_unrelated_config_change(config, fresh_crash_report, sentry_sdk):
    CrashReport.instance()
    client = sentry_sdk.get_client()

    # a configuration file reload that does not change report_errors
    # must not re-initialize the SDK
    config.reload_and_notify()
    assert sentry_sdk.get_client() is client
    assert sentry_sdk.get_client().transport is not None
