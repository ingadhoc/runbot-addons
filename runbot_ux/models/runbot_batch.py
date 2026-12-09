from odoo import models
from odoo.addons.runbot.common import markdown_escape


class RunbotBatch(models.Model):
    _inherit = "runbot.batch"

    def _start_builds(self):
        draft_branches = self.bundle_id.branch_ids.filtered(lambda b: b.alive and b.draft)
        if draft_branches:
            self._log("Draft pr, not starting builds: %s", ",".join(draft_branches.mapped("name")))
            return
        return super()._start_builds()

    def _prepare(self, auto_rebase=False, use_base_commits=False):
        res = super()._prepare(auto_rebase=auto_rebase, use_base_commits=use_base_commits)
        self._prepare_without_missing_dependencies(use_base_commits=use_base_commits)
        return res

    def _prepare_without_missing_dependencies(self, use_base_commits=False):
        """Create the slots that _prepare skipped because a dependency has no commit for the
        bundle version, without that dependency, for the triggers with skip_missing_dependencies.

        The build params are the ones of runbot.batch._prepare, with fewer commits.
        """
        bundle = self.bundle_id
        project = bundle.project_id
        triggers = (
            self.env["runbot.trigger"]
            .search(
                [
                    ("project_id", "=", project.id),
                    ("category_id", "=", self.category_id.id),
                    ("skip_missing_dependencies", "=", True),
                    ("id", "not in", self.slot_ids.trigger_id.ids),
                ]
            )
            .filtered(lambda t: not t.version_domain or bundle.version_id.filtered_domain(t._get_version_domain()))
        )
        if not triggers:
            return
        batch_repos = self.commit_link_ids.commit_id.repo_id
        commit_link_by_repos = {link.commit_id.repo_id.id: link for link in self.commit_link_ids}
        base_commit_link_by_repos = {
            link.commit_id.repo_id.id: link for link in self.base_reference_batch_id.commit_link_ids
        }
        if use_base_commits:
            commit_link_by_repos = base_commit_link_by_repos
        trigger_customs = {custom.trigger_id: custom for custom in bundle.all_trigger_custom_ids}
        dockerfile = (
            bundle.dockerfile_id
            or bundle.base_id.dockerfile_id
            or project.dockerfile_id
            or bundle.version_id.dockerfile_id
        )
        for trigger in triggers:
            missing_repos = trigger.dependency_ids - batch_repos
            if not missing_repos or trigger.repo_ids - batch_repos:
                continue  # without its own repos there is nothing to build
            trigger_custom = trigger_customs.get(trigger, self.env["runbot.bundle.trigger.custom"])
            config = trigger.config_id
            if (
                not trigger_custom
                and trigger.light_config_id
                and not bundle.build_all
                and not self.build_all
                and not bundle.is_staging
                and not bundle.is_base
            ):
                if (
                    project.use_light_default
                    or project.use_light_draft
                    and any(branch.draft for branch in bundle.branch_ids)
                    or project.use_light_no_pr
                    and not any(branch.is_pr for branch in bundle.branch_ids)
                ):
                    config = trigger.light_config_id
            if trigger_custom.config_id:
                config = trigger_custom.config_id
            elif trigger_custom.start_mode == "light" and trigger.light_config_id:
                config = trigger.light_config_id
            trigger_commit_link_by_repos = commit_link_by_repos
            if trigger_custom.use_base_commits and self.base_reference_batch_id:
                trigger_commit_link_by_repos = base_commit_link_by_repos
            repos = (trigger.repo_ids | trigger.dependency_ids) - missing_repos
            if any(repo.id not in trigger_commit_link_by_repos for repo in repos):
                continue
            params = self.env["runbot.build.params"].create(
                {
                    "version_id": bundle.version_id.id
                    if (trigger.version_dependent or trigger.batch_dependent)
                    else False,
                    "extra_params": trigger_custom.extra_params or "",
                    "config_id": config.id,
                    "project_id": project.id,
                    "trigger_id": trigger.id,
                    "config_data": dict(trigger.config_data or {}) | dict(trigger_custom.config_data or {}),
                    "commit_link_ids": [(6, 0, [trigger_commit_link_by_repos[repo.id].id for repo in repos])],
                    "modules": bundle.modules,
                    "dockerfile_id": dockerfile.id,
                    "create_batch_id": self.id,
                    "used_custom_trigger": bool(
                        trigger_custom.config_id
                        or trigger_custom.extra_params
                        or trigger_custom.config_data
                        or trigger_custom.use_base_commits
                    ),
                }
            )
            self.env["runbot.batch.slot"].create(
                {
                    "batch_id": self.id,
                    "trigger_id": trigger.id,
                    "params_id": params.id,
                    "link_type": "created",
                }
            )
            # The trigger builds, so the "Missing commit" warning of _prepare must not mark the batch as warn.
            missing_commit_warning = self.log_ids.filtered(
                lambda log, trigger=trigger: log.level == "WARNING"
                and log.message.startswith("Missing commit for repo")
                and log.message.endswith(f"for trigger {markdown_escape(trigger.name)}")
            )
            missing_commit_warning.unlink()
            self.has_warning = any(log.level == "WARNING" for log in self.log_ids)
            self._log(
                "Trigger %s builds without %s: no commit for version %s",
                trigger.name,
                ", ".join(missing_repos.mapped("name")),
                bundle.version_id.name,
            )
