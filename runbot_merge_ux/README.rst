================
Runbot Merge UX
================

Automatic Version Bumping
=========================

This module extends runbot_merge to automatically bump addon versions after merging pull requests.

Features
--------

* Automatically increments addon versions in ``__manifest__.py`` after PR merge
* Command-based control via PR comments (``bump`` / ``bump-major`` / ``nobump`` / ``bumped``)
* Manual retry button for failed version bumps
* Success/failure notifications posted to PRs
* Provider notification system for bump failures
* Only bumps addons that were modified in the PR

Usage
-----

Setting bump policy
~~~~~~~~~~~~~~~~~~~

Add a comment to your PR to enable version bumping for all modified modules::

    @mergebot bump

To bump the major version instead of the minor one::

    @mergebot bump-major

To bump only specific modules, use a comma-separated list. It works with both commands::

    @mergebot bump=sale,purchase
    @mergebot bump-major=sale,purchase

To disable version bumping::

    @mergebot nobump

The version bump happens automatically after merge if the PR has a ``bump`` or
``bump-major`` policy.

Manual retry
~~~~~~~~~~~~

If an automatic version bump fails:

1. A notification will be posted to the PR
2. The provider will be notified via webhook
3. Use the **Retry Version Bump** button in the PR form to retry
4. Or manually bump the version and mark as done with::

    @mergebot bumped

Squashing fixup commits
~~~~~~~~~~~~~~~~~~~~~~~

Fixes asked in a review can be pushed as ``fixup!`` or ``squash!`` commits, so
the reviewer sees only what changed. The mergebot squashes each of them into the
commit it fixes when it merges with ``rebase-ff`` or ``rebase-merge``, and in the
forward-ports. ``merge`` keeps the commits as they are, so a PR with these
commits fails to merge with it and goes to error. To merge it, change the
method and retry in the same comment::

    @mergebot rebase-ff retry

A PR of several commits that squash to a single one is merged with ``rebase-ff``,
without asking for a merge method. If more than one commit is left, the mergebot
asks for a merge method as usual.

As with ``git rebase --autosquash``, a ``fixup!`` commit drops its message and a
``squash!`` commit adds its body, without the subject, to the message of the
commit it fixes.

If one of these commits does not match a previous commit of the PR, conflicts
when moved next to it, or leaves it empty, the staging fails and the history has
to be squashed by hand with ``git rebase -i --autosquash``.

A forward-port whose ``fixup!`` or ``squash!`` commits do not squash on the new
branch is created with those commits as they are. It cannot be merged that way:
the staging tries the same squash and fails. Squash them by hand on the branch
of the forward-port with ``git rebase -i --autosquash``, push and approve it.

Web pages for users without access to the models
------------------------------------------------

Users with the *Mergebot Viewer* group can open the ``/forwardport/outstanding``
page and the page of each pull request. The group gives no access to the models,
so it can be given to a portal user. Internal users have it by default.

The page of a pull request checks the *Accessible to* group of its repository.
New repositories use *Mergebot Viewer*. On repositories created before, change it
by hand if portal users have to see their pull requests.

Internal users also have read-only access to batches (``runbot_merge.batch``),
which the dashboard needs to show how many forward-ports are outstanding.

Version Format
--------------

Versions follow the pattern: ``series.major.minor.patch``

With ``bump``:

* Minor version increments by 1
* Patch version resets to 0

Example: ``18.0.1.2.3`` → ``18.0.1.3.0``

With ``bump-major``:

* Major version increments by 1
* Minor and patch versions reset to 0

Example: ``18.0.1.2.3`` → ``18.0.2.0.0``

Technical Details
-----------------

* Version bumps are pushed as a separate commit after merge
* Failed bumps notify the provider via JSONRPC endpoint
* Manual retry available through UI button or ``bumped`` command
* Uses git tree operations for efficient commits

Configuration
-------------

Provider Notification
~~~~~~~~~~~~~~~~~~~~~

Configure these parameters on the runbot instance:

* ``saas_client.provider_url``: Provider base URL
* ``saas_provider.odoo_project_token``: Authentication token

The provider should implement the ``/runbot_merge/version_bump_failure`` endpoint.
