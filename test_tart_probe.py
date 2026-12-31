import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call

from deploy.tart_probe import TARGETS, TEMPLATE, Blocked, Observation, Plan, run_probe


class ProbeRunner(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "pending"
        self.model = model = Mock()
        model.stopped_source.return_value = "source-id"
        model.absent.return_value = True
        model.supports.return_value = True
        model.clone_exclusive.return_value = "new-id"
        model.start_owned.return_value = "launch-id"
        model.agent_boot.return_value = "boot-id"
        model.running_identity.return_value = ("new-id", "launch-id")
        model.stopped_identity.return_value = "new-id"
        model.stop_owned.return_value = True
        model.delete_stopped_owned.return_value = True
        self.trace = Observation(
            "new-id",
            "launch-id",
            "boot-id",
            TARGETS,
            ("unix-dgram-socketpair",),
            0,
            True,
        )
        model.trace.return_value = self.trace

    def probe(self, **kwargs):
        run_probe(
            self.path, "a" * 32, "b" * 32, model=self.model, enabled=True, **kwargs
        )

    def test_disabled(self):
        with self.assertRaises(Blocked):
            run_probe(self.path, "a" * 32, "b" * 32, model=self.model)
        self.assertFalse(self.model.mock_calls)
        self.assertFalse(self.path.exists())

    def test_rehearsal(self):
        def create(intent, source):
            event = json.loads(self.path.read_text())
            self.assertEqual(event["intent"], vars(intent))
            self.assertEqual(event["name"], intent.name)
            self.assertNotEqual(intent.name, TEMPLATE)
            return "new-id"

        m = self.model
        m.clone_exclusive.side_effect = create
        self.probe(clock=lambda: 10)
        intent = m.clone_exclusive.call_args.args[0]
        self.assertEqual(
            m.mock_calls,
            [
                call.stopped_source(TEMPLATE),
                call.absent(intent.name),
                call.supports(Plan()),
                call.clone_exclusive(intent, "source-id"),
                call.start_owned(intent, "new-id", Plan(), 130),
                call.agent_boot(intent, "new-id", "launch-id", 130),
                call.synthetic_checks(
                    intent, "new-id", "launch-id", "boot-id", TARGETS
                ),
                call.running_identity(intent),
                call.stop_owned(intent, "new-id", "launch-id"),
                call.stopped_identity(intent),
                call.delete_stopped_owned(intent, "new-id"),
                call.trace(intent),
            ],
        )
        self.probe()
        self.assertNotEqual(intent.name, m.clone_exclusive.call_args.args[0].name)

    def test_collision(self):
        self.model.absent.return_value = False
        with self.assertRaises(Blocked):
            self.probe()
        self.model.clone_exclusive.assert_not_called()
        self.model.delete_stopped_owned.assert_not_called()

    def test_missing_support(self):
        self.model.supports.return_value = None
        with self.assertRaises(Blocked):
            self.probe()
        self.model.clone_exclusive.assert_not_called()

    def test_template_identity(self):
        self.model.clone_exclusive.return_value = "source-id"
        with self.assertRaises(Blocked):
            self.probe()
        self.model.start_owned.assert_not_called()
        self.model.delete_stopped_owned.assert_not_called()

    def test_shared_timeout(self):
        with self.assertRaisesRegex(Blocked, "timeout"):
            self.probe(clock=Mock(side_effect=[5, 120, 125]))
        self.model.synthetic_checks.assert_not_called()
        self.model.delete_stopped_owned.assert_called_once()
        self.assertFalse(self.path.exists())

    def test_lost_reply(self):
        for operation in (
            "clone_exclusive",
            "start_owned",
            "stop_owned",
            "delete_stopped_owned",
        ):
            with self.subTest(operation=operation):
                self.path = self.path.with_name(operation)
                self.model.reset_mock(side_effect=True)
                getattr(self.model, operation).side_effect = TimeoutError
                with self.assertRaises(TimeoutError):
                    self.probe()
                if operation != "delete_stopped_owned":
                    self.model.delete_stopped_owned.assert_not_called()
                before = self.path.read_bytes()
                with self.assertRaises(FileExistsError):
                    self.probe()
                self.assertEqual(before, self.path.read_bytes())
                self.model.clone_exclusive.assert_called_once()

    def test_changed_process(self):
        self.model.stop_owned.return_value = False
        with self.assertRaises(Blocked):
            self.probe()
        self.model.delete_stopped_owned.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_replaced_after_stop(self):
        self.model.stopped_identity.return_value = "source-id"
        with self.assertRaises(Blocked):
            self.probe()
        self.model.delete_stopped_owned.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_interrupted(self):
        self.model.synthetic_checks.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.probe()
        self.model.delete_stopped_owned.assert_called_once()

    def test_missing_or_mismatched_trace(self):
        for trace in (
            None,
            replace(self.trace, full_capture=False),
            replace(self.trace, guest_denied=TARGETS[:-1]),
            replace(self.trace, forwarded_frames=1),
            replace(self.trace, boot="reboot"),
            replace(self.trace, adapters=("nat",)),
        ):
            self.model.trace.return_value = trace
            with self.assertRaisesRegex(Blocked, "incomplete-trace"):
                self.probe()
