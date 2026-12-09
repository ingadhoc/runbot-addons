from odoo.addons.runbot.tests.common import RunbotCase
from odoo.tests import tagged


@tagged("-at_install", "post_install")
class TestMissingDependencies(RunbotCase):
    """Tests for the triggers that build without the dependencies missing in the bundle version"""

    def setUp(self):
        super().setUp()
        self.additionnal_setup()
        # A repo with no branch in the bundle version, like an OCA repo created in a later one.
        self.repo_new = self.Repo.create({"name": "new-in-a-later-version", "project_id": self.project.id})
        self.trigger_addons.dependency_ids |= self.repo_new

    def _prepared_batch(self):
        batch = self.master_bundle._force()
        batch._process()
        return batch

    def test_builds_without_the_missing_dependency(self):
        batch = self._prepared_batch()
        self.assertNotIn(self.trigger_addons, batch.slot_ids.trigger_id, "by default the trigger is skipped")

        self.trigger_addons.skip_missing_dependencies = True
        batch = self._prepared_batch()
        slot = batch.slot_ids.filtered(lambda s: s.trigger_id == self.trigger_addons)
        self.assertTrue(slot.build_id, "the trigger builds with the repos it has")
        self.assertEqual(
            slot.params_id.commit_ids.repo_id,
            self.repo_odoo | self.repo_enterprise,
            "the missing dependency is left out of the build",
        )
        self.assertEqual(
            batch.log_ids.filtered(lambda log: self.repo_new.name in log.message).mapped("level"),
            ["INFO"],
            "the batch says what was left out, without marking itself as warn",
        )
        self.assertFalse(batch.has_warning)

    def test_missing_own_repo_still_skips_the_trigger(self):
        trigger_new = self.Trigger.create(
            {
                "name": "New repo trigger",
                "repo_ids": [(4, self.repo_new.id)],
                "dependency_ids": [(4, self.repo_odoo.id)],
                "config_id": self.default_config.id,
                "project_id": self.project.id,
                "skip_missing_dependencies": True,
            }
        )
        batch = self._prepared_batch()
        self.assertNotIn(trigger_new, batch.slot_ids.trigger_id, "without its own repo there is nothing to build")
