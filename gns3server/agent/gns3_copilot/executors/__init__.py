#
# Copyright (C) 2026 GNS3 Technologies Inc.
# Author: Yue Guobin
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
# along with GNS3. If not, see <https://www.gnu.org/licenses/>.
#

"""
Executor modules for the device command tools.

The package hosts the L2 executor-module layer of the device-executor
refactor: a registry of per-device-type modules that the common runner
layer dispatches to (one invocation per device), replacing the nornir
worker pool. Modules declare their device types and provide config/show
execution; builtin modules live in this package under the same contract
as community modules dropped into the plugin directory.
"""
