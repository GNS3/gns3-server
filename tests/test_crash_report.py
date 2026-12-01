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


@pytest.mark.skipif(not SENTRY_SDK_AVAILABLE, reason="sentry-sdk is not installed")
def test_crash_report_init_does_not_raise(fresh_crash_report):
    # Regression test: the server must not crash at startup when the
    # installed sentry-sdk version changed its scope API (issue #3130).
    assert CrashReport.instance() is not None
