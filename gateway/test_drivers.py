"""The driver contract (drivers.py): every driver answers the same questions the same way."""
import asyncio
import inspect
import unittest

from fastapi import HTTPException

import test_env  # noqa: F401  (a temporary FANXIN_BASE before app is imported)
import drivers
from drivers import Driver, HubDriver, JobsDriver, Ref

CONTRACT = ("capabilities", "list_items", "detail", "messages", "options", "create_thread", "send", "stop", "update",
            "run_turn", "check", "active_turn", "busy", "approve", "upload", "git_changes", "git_diff", "read_file", "queued_action")


class FakeBot(dict):
    pass


def bot(**fields):
    base = {"runtime": "harness", "harness": "claude", "device_id": "dev", "workspace_id": "w", "tools": 1,
            "auth_type": "subscription", "default_model": None, "model": None, "default_effort": None, "default_permission": None}
    base.update(fields)
    return FakeBot(base)


class DriverContractTests(unittest.TestCase):
    def test_every_driver_implements_the_whole_contract(self):
        for cls in (JobsDriver, HubDriver):
            for name in CONTRACT:
                method = getattr(cls, name)
                self.assertTrue(inspect.isfunction(method), f"{cls.__name__}.{name}")
                self.assertFalse(getattr(method, "__isabstractmethod__", False))
        for name in CONTRACT:
            self.assertTrue(hasattr(Driver, name), f"Driver.{name}")
        # Drivers whose events come from elsewhere are pumped into the log, so they must have a source.
        for cls in (JobsDriver, HubDriver):
            self.assertTrue(cls.needs_pump)
            self.assertIsNot(cls.source, Driver.source)

    def test_capability_flags_are_the_same_set_for_every_driver(self):
        device = {"access": "execute", "manager_protocol": 0}

        class Stub:
            @staticmethod
            def supports_spawn_env(_):
                return False

        jobs = JobsDriver(Stub()).capabilities(bot(runtime="direct"), None)
        hub = HubDriver(Stub()).capabilities(bot(), device)
        self.assertEqual(set(jobs), set(hub))
        self.assertTrue(all(isinstance(value, (bool, list)) for value in jobs.values()))

    def test_a_jobs_thread_greys_out_what_it_cannot_do(self):
        caps = JobsDriver(None).capabilities(bot(runtime="direct"))
        for flag in ("approvals", "steer", "git_changes", "files", "change_permission", "import_history", "host_uploads"):
            self.assertFalse(caps[flag], flag)
        self.assertTrue(caps["stop"] and caps["change_model"] and caps["attachments"])

    def test_features_a_driver_lacks_fail_with_the_same_errors_as_before(self):
        jobs = JobsDriver(None)
        ref = Ref("c", "conv", None)

        def failure(coro):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(coro)
            return caught.exception.status_code

        self.assertEqual(failure(jobs.approve(None, "c_conv", ref, None, "a1", None, None)), 404)
        self.assertEqual(failure(jobs.git_changes(None, "c_conv", ref, None)), 404)
        self.assertEqual(failure(jobs.git_diff(None, "c_conv", ref, None, "a.py", False)), 404)
        self.assertEqual(failure(jobs.queued_action(None, "c_conv", ref, None, "x", "cancel", None)), 404)

    def test_hub_steer_support_follows_the_harness(self):
        class Stub:
            @staticmethod
            def supports_spawn_env(_):
                return False

        device = {"access": "execute"}
        hub = HubDriver(Stub())
        self.assertTrue(hub.capabilities(bot(harness="claude"), device)["steer"])
        self.assertTrue(hub.capabilities(bot(harness="codex"), device)["steer"])
        self.assertFalse(hub.capabilities(bot(harness="agy"), device)["steer"])
        self.assertEqual(hub.capabilities(bot(tools=0), device)["approvals"], False)

    def test_refs_and_constants_are_shared_with_bots(self):
        import bots as bots_module
        self.assertIs(bots_module.Ref, Ref)
        self.assertEqual(bots_module.SERVER, drivers.SERVER)
        self.assertEqual(bots_module.NO_TOOLS_MODE, drivers.NO_TOOLS_MODE)


if __name__ == "__main__":
    unittest.main()
