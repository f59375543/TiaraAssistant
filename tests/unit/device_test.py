import io
import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from tiara import timings
from tiara.config import default_config
from tiara.device.adb import AdbDevice, AdbError, AdbTransportError, _ldplayer_index


class DeviceTest(unittest.TestCase):
    def setUp(self):
        self.device = AdbDevice(default_config()["emulator"])
        self.device.serial = "emulator-5554"
        self.device.auto = False
        self.device._execute = Mock(side_effect=AssertionError("unexpected subprocess"))
        self.device.wait = Mock()

    def test_mumu_matches_only_the_requested_instance(self):
        device = self.device
        device.emulator_path = "MuMuManager.exe"
        device.emulator_args = ["--vmindex=2"]
        device.auto = True
        device._run = Mock(return_value="device")
        def answer(command, timeout):
            info = {"index": 2, "adb_port": 16512}
            return subprocess.CompletedProcess(command, 0, json.dumps(info).encode(), b"")
        device._execute.side_effect = answer
        device.connect()
        self.assertEqual(device.serial, "127.0.0.1:16512")
        device.emulator_args = ["-v", "3"]
        with self.assertRaises(AdbError):
            device.connect()
        self.assertEqual(device._run.call_count, 1)

    def test_game_resolution_order_and_fallback(self):
        component = self.device.package + "/.Launcher"
        self.device._run = Mock(side_effect=["none", component, "Starting"])
        self.device.launch_game()
        self.assertEqual([c.args[1] for c in self.device._run.call_args_list], ["cmd", "pm", "am"])
        self.device._run = Mock(side_effect=["none", "none", "OK"])
        self.device.launch_game()
        self.assertEqual([c.args[1] for c in self.device._run.call_args_list], ["cmd", "pm", "monkey"])

    def test_readiness_and_transport_limits(self):
        self.device._run = Mock(return_value="unauthorized")
        with self.assertRaises(AdbError) as caught:
            self.device.connect()
        self.assertNotIsInstance(caught.exception, AdbTransportError)
        self.assertEqual([c.args[0] for c in self.device.wait.call_args_list], [0.5, 1, 1.5])
        self.device._run = Mock(side_effect=["device", "", "device", "package:android"])
        self.device.wait_until_ready()
        self.assertEqual(self.device.wait.call_args.args[0], 2)
        self.device._run = Mock(side_effect=["", ""])
        with self.assertRaisesRegex(AdbError, "包管理器"):
            self.device.installed()

    def test_only_confirmed_stopped_default_player_skips_initial_retries(self):
        device = self.device
        device.emulator_path = "dnplayer.exe"
        device._run = Mock(side_effect=AdbTransportError("no devices"))
        stopped = b"0,player,0,0,0,-1,-1,1920,1080,240\n"
        device._execute.side_effect = None
        for listing, attempts in ((stopped, 1), (b"0,player,0,0,0,123,-1", 4),
                                  (stopped + b"1,other,0,0,0,-1,-1", 4), (b"", 4)):
            with self.subTest(listing=listing):
                device._run.reset_mock()
                device.wait.reset_mock()
                device._execute.return_value = subprocess.CompletedProcess([], 0, listing)
                with self.assertRaises(AdbTransportError):
                    device.connect()
                self.assertEqual(device._run.call_count, attempts)
                self.assertEqual(device.wait.call_count, attempts - 1)

    def test_player_probe_does_not_change_boot_polling_or_battle_reconnect(self):
        device = self.device
        device.emulator_path = "dnplayer.exe"
        for kwargs in ({"rediscover": False}, {"deadline": float("inf")}):
            device._run = Mock(side_effect=[AdbTransportError("offline"), "device"])
            device.connect(**kwargs)
            self.assertEqual(device._run.call_count, 2)
        device._execute.assert_not_called()
        device._execute.side_effect = subprocess.TimeoutExpired("list2", 1)
        device._run = Mock(side_effect=[AdbTransportError("offline"), "device"])
        device.connect()
        self.assertEqual(device._run.call_count, 2)

    def test_cold_adb_only_skips_retries_for_confirmed_default_player(self):
        device = self.device
        device.emulator_path = "dnplayer.exe"
        banner = b"* daemon not running; starting now at tcp:5037\r\n* daemon started successfully\r\n"
        missing = b"error: device 'emulator-5554' not found\r\n"
        for error, listing, attempts, transport in (
                (missing, b"0,player,0,0,0,-1,-1", 1, True),
                (missing, b"0,player,0,0,1,123,456", 4, True),
                (b"error: device unauthorized", b"", 4, False),
                (b"error: device 'emulator-5556' not found", b"", 4, False)):
            def answer(command, timeout):
                if command[-1] == "list2":
                    return subprocess.CompletedProcess(command, 0, listing)
                return subprocess.CompletedProcess(command, 1, b"", banner + error)

            with self.subTest(error=error, listing=listing):
                device._execute = Mock(side_effect=answer)
                device.wait.reset_mock()
                with self.assertRaises(AdbError) as caught:
                    device.connect()
                self.assertEqual(isinstance(caught.exception, AdbTransportError), transport)
                operations = [c.args[0][-1] for c in device._execute.call_args_list]
                self.assertEqual(operations.count("list2"), int(transport))
                self.assertEqual(operations.count("get-state"), attempts)
                self.assertEqual(device.wait.call_count, attempts - 1)

    def test_reconnect_is_scoped_and_never_retried_by_combat_screen(self):
        image = io.BytesIO()
        Image.new("RGB", (20, 10)).save(image, "PNG")
        events = []
        self.device._run = Mock(side_effect=[AdbTransportError(), "", "device", image.getvalue()])
        with timings.observe(lambda name, **fields: events.append((name, fields))):
            self.assertEqual(self.device.screen(), image.getvalue())
        self.assertEqual([n for n, _ in events], ["recovery_started", "recovery_finished"])
        self.assertEqual([c.args[0] for c in self.device._run.call_args_list],
                         ["exec-out", "reconnect", "get-state", "shell"])
        self.device._run = Mock(side_effect=AdbTransportError("offline"))
        with self.assertRaises(AdbTransportError):
            self.device.screen(recover_transport=False)
        self.device._run.assert_called_once()

    def test_instance_shutdown_requires_unique_pid(self):
        one = b"2,instance,1,2,1,321,99\n"
        self.assertEqual(_ldplayer_index(one, 321), 2)
        self.assertIsNone(_ldplayer_index(one + one, 321))
        self.assertIsNone(_ldplayer_index(one + b"3,other,1,2,1,321,99\n", 321))
        with patch("tiara.device.adb.subprocess.run") as execute:
            self.device.stop_emulator()
            execute.assert_not_called()
