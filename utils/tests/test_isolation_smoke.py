import io
import logging
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import config
from injection.core.manager import InjectionManager, NoOpInjectionManager
from main.core import initialization as core_init
from main.core import threads as core_threads
from utils.core import logging as rose_logging
from utils.integration.startup_verifier import ClientSample, StartupInjectionVerifier


class IsolationSmokeTests(unittest.TestCase):
    """Smoke tests for NoOpInjectionManager, feature flags, StartupInjectionVerifier, and QueueHandler."""

    def test_noop_injection_manager_interface_and_calls(self):
        required_methods = [
            "refresh_injection_threshold",
            "prepare_selection",
            "on_champion_locked",
            "update_skin",
            "on_loadout_countdown",
            "inject_skin_immediately",
            "inject_party_skins_only",
            "inject_skin_for_testing",
            "clean_system",
            "initialize_when_ready",
            "stop_injection",
            "watch_game_exit",
            "restore_game_files",
            "stop_injection_by_user",
            "shutdown",
        ]
        for name in required_methods:
            self.assertTrue(callable(getattr(InjectionManager, name, None)), f"Missing on InjectionManager: {name}")
            self.assertTrue(callable(getattr(NoOpInjectionManager, name, None)), f"Missing on NoOpInjectionManager: {name}")

        state = SimpleNamespace(ui_skin_thread=None)
        noop = NoOpInjectionManager(shared_state=state)
        self.assertIsInstance(noop.refresh_injection_threshold(), float)
        noop.prepare_selection("champ")
        noop.on_champion_locked("Ahri", champion_id=103)
        self.assertEqual(noop.current_champion, "Ahri")
        noop.update_skin("Spirit Blossom Ahri")
        self.assertEqual(noop.last_injected_skin, "Spirit Blossom Ahri")
        noop.on_loadout_countdown(10)
        self.assertFalse(noop.inject_skin_immediately("Spirit Blossom Ahri"))
        self.assertFalse(noop.inject_party_skins_only())
        self.assertFalse(noop.inject_skin_for_testing("Spirit Blossom Ahri"))
        self.assertTrue(noop.clean_system())
        noop.initialize_when_ready()
        noop.watch_game_exit()
        noop.restore_game_files()
        noop.stop_injection()
        noop.stop_injection_by_user()
        noop.shutdown()

    def test_feature_flags_and_component_isolation(self):
        env_vars = {
            "ROSE_DISABLE_WAD_BACKEND": "1",
            "ROSE_DISABLE_PENGU": "true",
            "ROSE_DISABLE_BRIDGE": "yes",
            "ROSE_DISABLE_PARTY": "on",
            "ROSE_DISABLE_ANALYTICS": "1",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            self.assertTrue(config.is_feature_disabled("ROSE_DISABLE_WAD_BACKEND", "disableWadBackend"))
            self.assertTrue(config.is_feature_disabled("ROSE_DISABLE_PENGU", "disablePengu"))
            self.assertTrue(config.is_feature_disabled("ROSE_DISABLE_BRIDGE", "disableBridge"))
            self.assertTrue(config.is_feature_disabled("ROSE_DISABLE_PARTY", "disableParty"))
            self.assertTrue(config.is_feature_disabled("ROSE_DISABLE_ANALYTICS", "disableAnalytics"))

        with patch.dict(os.environ, {"ROSE_DISABLE_WAD_BACKEND": "0"}, clear=False):
            with patch.object(config, "get_config_option", return_value="false"):
                self.assertFalse(config.is_feature_disabled("ROSE_DISABLE_WAD_BACKEND", "disableWadBackend"))

        # Verify initialize_core_components returns NoOpInjectionManager when ROSE_DISABLE_WAD_BACKEND=True
        fake_args = SimpleNamespace(lockfile=None)
        with (
            patch.object(core_init, "ROSE_DISABLE_WAD_BACKEND", True),
            patch.object(core_init, "ensure_admin_rights") as mock_admin,
            patch.object(core_init, "set_config_option"),
            patch.object(core_init, "LCU", return_value=MagicMock()),
            patch.object(core_init, "LCUSkinScraper", return_value=MagicMock()),
            patch.object(core_init, "resume_orphaned_game") as mock_resume,
        ):
            _, _, state, inj = core_init.initialize_core_components(fake_args)
            mock_admin.assert_called_once()
            mock_resume.assert_not_called()
            self.assertIsInstance(inj, NoOpInjectionManager)

        # Verify initialize_threads skips PenguSkinMonitorThread and AnalyticsThread when disabled
        mock_tm = MagicMock()
        mock_phase_cls = MagicMock()
        mock_ws_cls = MagicMock()
        mock_lcu_mon_cls = MagicMock()
        mock_ui_cls = MagicMock()
        mock_analytics_cls = MagicMock()
        args = SimpleNamespace(phase_hz=2.0, ws_ping=20, timer_hz=1000, fallback_loadout_ms=0)
        app_status = MagicMock()

        with (
            patch.object(core_threads, "ROSE_DISABLE_BRIDGE", True),
            patch.object(core_threads, "ROSE_DISABLE_ANALYTICS", True),
            patch.object(core_threads, "ThreadManager", return_value=mock_tm),
            patch.object(core_threads, "PhaseThread", mock_phase_cls),
            patch.object(core_threads, "WSEventThread", mock_ws_cls),
            patch.object(core_threads, "LCUMonitorThread", mock_lcu_mon_cls),
            patch.object(core_threads, "PenguSkinMonitorThread", mock_ui_cls),
            patch.object(core_threads, "AnalyticsThread", mock_analytics_cls),
        ):
            _, _, t_ui, _, _ = core_threads.initialize_threads(
                MagicMock(), state, args, inj, MagicMock(), app_status, lambda: None
            )
            self.assertIsNone(t_ui)
            self.assertIsNone(state.ui_skin_thread)
            mock_ui_cls.assert_not_called()
            mock_analytics_cls.assert_not_called()

    def test_startup_verifier_diagnostic_format_and_branches(self):
        lcu = MagicMock(ok=True)
        lcu.get.return_value = "Lobby"
        state = SimpleNamespace(stop=False, phase="Lobby")

        def make_bridge(active: bool):
            plugin_ev = threading.Event()
            client_ev = threading.Event()
            if active:
                plugin_ev.set()
            return SimpleNamespace(
                plugin_ready_event=plugin_ev,
                client_seen_event=client_ev,
                connections=set(),
                is_responsive=True,
                on_client_seen=None,
            )

        diag_pattern = re.compile(
            r"\[Pengu\] StartupVerifier outcome=(cancelled_bridge_ready|triggered_failure) "
            r"elapsed_s=\d+\.\d{2} lcu_connected=(True|False) bridge_ready=(True|False) phase=\S+"
        )

        # Branch 1: cancelled (bridge ready)
        on_failure = MagicMock()
        verifier_ok = StartupInjectionVerifier(lcu, state, make_bridge(True), on_failure, grace=0.01)
        with patch("utils.integration.startup_verifier.log") as mock_log:
            self.assertFalse(verifier_ok.decide())
            on_failure.assert_not_called()
            info_msgs = [call.args[0] % call.args[1:] for call in mock_log.info.call_args_list]
            self.assertTrue(any(diag_pattern.search(m) and "outcome=cancelled_bridge_ready" in m for m in info_msgs))

        # Branch 2: triggered_failure
        on_failure_2 = MagicMock()
        verifier_fail = StartupInjectionVerifier(lcu, state, make_bridge(False), on_failure_2, grace=0.01)
        with (
            patch("utils.integration.startup_verifier.sample_client", return_value=ClientSample((1234, 1.0), False)),
            patch("utils.integration.startup_verifier.client_matches_lcu", return_value=True),
            patch("utils.integration.startup_verifier.log") as mock_log,
        ):
            self.assertTrue(verifier_fail.decide())
            on_failure_2.assert_called_once_with(1234)
            info_msgs = [call.args[0] % call.args[1:] for call in mock_log.info.call_args_list]
            self.assertTrue(any(diag_pattern.search(m) and "outcome=triggered_failure" in m for m in info_msgs))

    def test_queue_handler_dropped_counter_resets_and_logs(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = logging.getLogger()
        old_handlers = root.handlers[:]
        old_level = root.level

        def restore():
            for h in root.handlers[:]:
                if h not in old_handlers:
                    root.removeHandler(h)
                    h.close()
            root.handlers[:] = old_handlers
            root.setLevel(old_level)

        self.addCleanup(restore)

        with (
            patch("utils.core.paths.get_user_data_dir", return_value=Path(temp.name)),
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            rose_logging.setup_logging("debug", write_logs=False)

        queue_handler = next(h for h in root.handlers if hasattr(h, "queue") and hasattr(h, "_dropped_count"))
        gate_entered = threading.Event()
        gate_release = threading.Event()
        recorded_messages = []
        orig_handle = queue_handler.target_handler.handle

        def gated_handle(record):
            if not gate_entered.is_set():
                gate_entered.set()
                gate_release.wait(5.0)
            recorded_messages.append(record.getMessage())
            return orig_handle(record)

        with patch.object(queue_handler.target_handler, "handle", side_effect=gated_handle):
            logger = logging.getLogger("isolation-drop-test")
            logger.info("gate-blocker")
            self.assertTrue(gate_entered.wait(2.0))

            for i in range(1100):
                logger.info(f"burst-{i}")

            self.assertGreater(queue_handler._dropped_count, 0)
            gate_release.set()
            queue_handler.queue.join()

            logger.warning("after-recovery")
            queue_handler.queue.join()

        self.assertEqual(queue_handler._dropped_count, 0)
        self.assertTrue(any(re.match(r"^Dropped \d+ log records$", m) for m in recorded_messages))


if __name__ == "__main__":
    unittest.main()
