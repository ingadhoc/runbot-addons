##############################################################################
#
#    Copyright (C) 2026  ADHOC SA  (http://www.adhoc.com.ar)
#    All Rights Reserved.
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU Affero General Public License as
#    published by the Free Software Foundation, either version 3 of the
#    License, or (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU Affero General Public License for more details.
#
#    You should have received a copy of the GNU Affero General Public License
#    along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
##############################################################################
{
    "name": "Runbot Merge UX",
    "version": "17.0.0.6.0",
    "category": "Technical",
    "author": "ADHOC SA",
    "website": "https://www.adhoc.com.ar",
    "license": "AGPL-3",
    "summary": "UX improvements for runbot_merge",
    "depends": [
        "runbot_merge",
    ],
    "data": [
        "security/runbot_merge_ux_groups.xml",
        "security/ir.model.access.csv",
        "data/runbot_merge.pull_requests.feedback.template.csv",
        "views/runbot_merge_project_views.xml",
        "views/runbot_merge_pull_requests_views.xml",
        "views/templates.xml",
    ],
    "post_load": "post_load",
    "installable": True,
    "auto_install": True,
    "application": False,
}
