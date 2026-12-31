#
# Copyright (C) 2020 GNS3 Technologies Inc.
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

from .access_tickets import AccessTicketService
from .authentication import AuthService
from .image_prune_tokens import ImagePruneTokenStore
from .ldap import LDAPService, LDAPUserProfile

auth_service = AuthService()
access_ticket_service = AccessTicketService()
image_prune_token_store = ImagePruneTokenStore()
ldap_service = LDAPService()

__all__ = [
    "AccessTicketService",
    "AuthService",
    "ImagePruneTokenStore",
    "LDAPService",
    "LDAPUserProfile",
    "access_ticket_service",
    "auth_service",
    "image_prune_token_store",
    "ldap_service",
]
