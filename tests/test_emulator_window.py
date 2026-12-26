"""模拟器启动完成后只最小化目标实例，不受前台焦点切换影响。"""

import itertools
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module.device.env import IS_WINDOWS

if IS_WINDOWS:
    from module.device.platform import platform_windows
    from module.device.platform.emulator_windows import EmulatorInstance
    from module.device.platform.platform_windows import PlatformWindows


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器窗口测试')
class TestProcessWindow(unittest.TestCase):
    def setUp(self):
        self.user32 = Mock()
        self.enterContext(patch.object(platform_windows.ctypes.windll, 'user32', self.user32))

    def set_windows(self, windows):
        """窗口夹具包含句柄、进程、可见性、owner 与可选标题长度，不枚举真实桌面。"""
        self.user32.IsWindowVisible.side_effect = lambda hwnd: windows[hwnd.value]['visible']
        self.user32.GetWindow.side_effect = lambda hwnd, _: windows[hwnd.value]['owner']
        self.user32.GetWindowTextLengthW.side_effect = lambda hwnd: windows[hwnd.value].get('title_len', 0)

        def get_pid(hwnd, pointer):
            pointer._obj.value = windows[hwnd.value]['pid']
            return 1

        def enum_windows(callback, _):
            for hwnd in windows:
                callback(hwnd, 0)
            return 1

        self.user32.GetWindowThreadProcessId.side_effect = get_pid
        self.user32.EnumWindows.side_effect = enum_windows

    def test_ignores_unrelated_hidden_and_owned_windows(self):
        target = 0x100000001
        self.set_windows({
            10: {'pid': 2, 'visible': True, 'owner': 0},
            20: {'pid': 1, 'visible': False, 'owner': 0, 'title_len': 6},
            30: {'pid': 1, 'visible': True, 'owner': target},
            target: {'pid': 1, 'visible': True, 'owner': 0},
        })

        self.assertEqual(platform_windows.get_process_window(1), target)

    def test_include_hidden_selects_only_titled_top_level_window(self):
        self.set_windows({
            10: {'pid': 1, 'visible': False, 'owner': 0, 'title_len': 0},
            20: {'pid': 1, 'visible': False, 'owner': 0, 'title_len': 8},
            30: {'pid': 1, 'visible': False, 'owner': 20, 'title_len': 4},
        })

        self.assertEqual(platform_windows.get_process_window(1), 0)
        self.assertEqual(platform_windows.get_process_window(1, include_hidden=True), 20)

    def test_ambiguous_or_missing_window_is_skipped(self):
        self.set_windows({
            10: {'pid': 1, 'visible': True, 'owner': 0},
            20: {'pid': 1, 'visible': True, 'owner': 0},
        })

        self.assertEqual(platform_windows.get_process_window(1), 0)
        self.assertEqual(platform_windows.get_process_window(2), 0)
        self.assertEqual(platform_windows.get_process_window(0), 0)

    def test_enumeration_failure_is_skipped(self):
        self.user32.EnumWindows.return_value = 0
        self.assertEqual(platform_windows.get_process_window(1), 0)

    def test_window_operations_preserve_pointer_sized_handles(self):
        target = 0x100000001
        platform_windows.minimize_window(target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[0].value, target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[1], 6)

        platform_windows.hide_window(target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[0].value, target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[1], 0)

        self.user32.IsIconic.return_value = 0
        platform_windows.show_window(target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[0].value, target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[1], 5)

        self.user32.IsIconic.return_value = 1
        platform_windows.show_window(target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[0].value, target)
        self.assertEqual(self.user32.ShowWindow.call_args.args[1], 9)


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器实例定位测试')
class TestEmulatorWindow(unittest.TestCase):
    def setUp(self):
        self.platform = PlatformWindows.__new__(PlatformWindows)
        self.window = self.enterContext(patch.object(platform_windows, 'get_process_window', return_value=100))
        self.enterContext(patch.object(platform_windows, 'logger'))

    def set_instance(self, path, name):
        self.platform.emulator_instance = EmulatorInstance(serial='127.0.0.1:5555', name=name, path=path)

    def test_mumu_query_selects_only_the_configured_instance(self):
        self.set_instance('D:/MuMu/nx_main/MuMuNxMain.exe', 'MuMuPlayer-12.0-1')
        info = {
            '0': {'pid': 10, 'is_process_started': True},
            '1': {'pid': 20, 'is_process_started': True},
        }
        with patch.object(self.platform, '_mumu12_instances', return_value=info):
            self.assertEqual(self.platform._get_emulator_window(), 100)

        self.window.assert_called_once_with(20)

    def test_mumu_unavailable_or_shared_process_is_skipped(self):
        self.set_instance('D:/MuMu/nx_main/MuMuNxMain.exe', 'MuMuPlayer-12.0-1')
        cases = [
            None,
            {},
            {'1': {'is_process_started': False, 'pid': 20}},
            {'1': {'is_process_started': True, 'pid': None}},
            {'0': {'is_process_started': True, 'pid': 20},
             '1': {'is_process_started': True, 'pid': 20}},
        ]
        for info in cases:
            with self.subTest(info=info), patch.object(self.platform, '_mumu12_instances', return_value=info):
                self.assertEqual(self.platform._get_emulator_window(), 0)

        self.window.assert_not_called()

    def test_ldplayer_query_selects_index_and_checks_window_owner(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1')
        stdout = '0,同名窗口,101,201,1,11,21\n1,同名窗口,102,202,1,12,22,1280,720,160\n'
        result = SimpleNamespace(returncode=0, stdout=stdout)
        with (
            patch.object(platform_windows.subprocess, 'run', return_value=result) as run,
            patch.object(platform_windows, 'get_window_process_id', return_value=12),
            patch.object(platform_windows.ctypes.windll.user32, 'IsWindowVisible', return_value=1),
        ):
            self.assertEqual(self.platform._get_emulator_window(), 102)

        self.assertEqual(run.call_args.args[0], ['D:/LDPlayer9/ldconsole.exe', 'list2'])
        self.assertEqual(run.call_args.kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)

    def test_ldplayer_unavailable_or_reused_handle_is_skipped(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1')
        cases = [
            SimpleNamespace(returncode=1, stdout=''),
            SimpleNamespace(returncode=0, stdout='invalid output'),
            SimpleNamespace(returncode=0, stdout='1,窗口,0,202,1,12,22'),
            SimpleNamespace(returncode=0, stdout='1,窗口,102,202,1,12,22'),
            subprocess.TimeoutExpired('ldconsole', 5),
            FileNotFoundError('ldconsole'),
        ]
        for result in cases:
            with (
                self.subTest(result=result),
                patch.object(platform_windows.subprocess, 'run', side_effect=[result]),
                patch.object(platform_windows, 'get_window_process_id', return_value=99),
            ):
                self.assertEqual(self.platform._get_emulator_window(), 0)

    def test_other_emulators_match_path_and_exact_instance_arguments(self):
        cases = [
            ('D:/Nox/bin/Nox.exe', 'Nox_1', ['-clone:Nox_1'], ['-clone:Nox_10']),
            ('D:/BlueStacks_nxt/HD-Player.exe', 'Pie64', ['--instance', 'Pie64'], ['--instance', 'Pie64_1']),
            ('D:/BlueStacks/Bluestacks.exe', 'Android_1', ['-vmname', 'Android_1'], ['-vmname', 'Android_10']),
            ('D:/MEmu/MEmu.exe', 'MEmu_1', ['MEmu_1'], ['MEmu_10']),
            ('D:/MuMu9/emulator/nemu9/EmulatorShell/NemuPlayer.exe',
             'nemu-12.0-x64-1', ['-m', 'nemu-12.0-x64-1'], ['-m', 'nemu-12.0-x64-10']),
        ]
        for path, name, args, other_args in cases:
            with self.subTest(name=name):
                self.set_instance(path, name)
                processes = [
                    SimpleNamespace(pid=1, info={'exe': 'D:/Other/other.exe', 'cmdline': ['other.exe', *args]}),
                    SimpleNamespace(pid=2, info={'exe': path, 'cmdline': [path, *other_args]}),
                    SimpleNamespace(pid=3, info={'exe': path.lower().replace('/', '\\'), 'cmdline': [path, *args]}),
                ]
                self.window.reset_mock()
                with patch('psutil.process_iter', return_value=processes):
                    self.assertEqual(self.platform._get_emulator_window(), 100)
                self.window.assert_called_once_with(3)

    def test_missing_or_duplicate_process_is_skipped(self):
        self.set_instance('D:/Nox/bin/Nox.exe', 'Nox_1')
        process = SimpleNamespace(pid=1, info={
            'exe': 'D:/Nox/bin/Nox.exe', 'cmdline': ['Nox.exe', '-clone:Nox_1'],
        })
        for processes in ([], [process, process]):
            with patch('psutil.process_iter', return_value=processes):
                self.assertEqual(self.platform._get_emulator_window(), 0)
        self.window.assert_not_called()


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器启动焦点回归测试')
class TestEmulatorStartWindow(unittest.TestCase):
    def setUp(self):
        self.platform = PlatformWindows.__new__(PlatformWindows)
        # read_run_param 对 None config 回退默认值,本测试无需真实配置
        self.platform.config = None
        self.platform.emulator_instance = SimpleNamespace(serial='127.0.0.1:5555')
        self.platform.serial = '127.0.0.1:5555'
        devices = Mock()
        devices.first_or_none.return_value = SimpleNamespace(status='device')
        self.platform.list_device = Mock()
        self.platform.list_device.return_value.select.return_value = devices
        self.platform.adb_shell = Mock(return_value='pong')
        self.platform.list_known_packages = Mock(side_effect=[[], ['package']])
        self.platform._get_emulator_window = Mock(return_value=100)
        self.focus = self.enterContext(patch.object(platform_windows, 'get_focused_window'))
        self.set_focus = self.enterContext(patch.object(platform_windows, 'set_focus_window'))
        self.minimize = self.enterContext(patch.object(platform_windows, 'minimize_window'))
        self.flash = self.enterContext(patch.object(platform_windows, 'flash_window'))
        self.enterContext(patch.object(platform_windows, 'logger'))
        timer = Mock()
        timer.start.return_value = timer
        timer.reached.side_effect = [False, False, False, True]
        timer.reached_and_reset.return_value = False
        self.enterContext(patch.object(platform_windows, 'Timer', return_value=timer))

    def test_focus_switch_does_not_change_minimize_target(self):
        self.focus.side_effect = itertools.chain([1], itertools.repeat(2))

        self.assertTrue(self.platform.emulator_start_watch())

        self.minimize.assert_called_once_with(100)
        self.set_focus.assert_not_called()
        self.flash.assert_called_once_with(100, flash=True)

    def test_emulator_taking_focus_restores_previous_window(self):
        self.focus.side_effect = itertools.chain([1], itertools.repeat(100))

        self.assertTrue(self.platform.emulator_start_watch())

        self.minimize.assert_called_once_with(100)
        self.set_focus.assert_called_once_with(1)

    def test_missing_window_does_not_touch_other_applications(self):
        self.platform._get_emulator_window.return_value = 0
        self.focus.side_effect = itertools.chain([1], itertools.repeat(2))

        self.assertTrue(self.platform.emulator_start_watch())

        self.minimize.assert_not_called()
        self.set_focus.assert_not_called()
        self.flash.assert_not_called()

    def test_missing_initial_focus_still_minimizes_emulator(self):
        self.focus.return_value = 0

        self.assertTrue(self.platform.emulator_start_watch())

        self.minimize.assert_called_once_with(100)
        self.set_focus.assert_not_called()

    def test_emulator_already_focused_still_minimizes_itself(self):
        self.focus.return_value = 100

        self.assertTrue(self.platform.emulator_start_watch())

        self.minimize.assert_called_once_with(100)
        self.set_focus.assert_not_called()

    def test_hide_option_replaces_minimize_and_flash(self):
        self.platform.config = SimpleNamespace(EmulatorManagement_HideEmulatorWindow=True)
        self.focus.return_value = 1
        with patch.object(self.platform, 'emulator_hide_window', return_value=True) as hide_emu:
            self.assertTrue(self.platform.emulator_start_watch())

        hide_emu.assert_called_once_with(restore_focus_hwnd=1)
        self.minimize.assert_not_called()
        self.flash.assert_not_called()


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器隐藏窗口测试')
class TestEmulatorHideWindow(unittest.TestCase):
    def setUp(self):
        self.platform = PlatformWindows.__new__(PlatformWindows)
        self.platform.config = SimpleNamespace(EmulatorManagement_HideEmulatorWindow=True)
        self.enterContext(patch.object(platform_windows, 'logger'))

    def set_instance(self, path, name, serial='127.0.0.1:16416'):
        self.platform.emulator_instance = EmulatorInstance(serial=serial, name=name, path=path)

    def test_mumu12_uses_control_hide_window_and_restores_focus(self):
        self.set_instance('F:/mumu/shell/MuMuPlayer.exe', 'MuMuPlayer-12.0-1')
        ok = SimpleNamespace(returncode=0, stdout='', stderr='')
        info = {'1': {'is_process_started': True, 'pid': 20}}
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=info),
            patch.object(platform_windows.subprocess, 'run', return_value=ok) as run,
            patch.object(self.platform, '_get_emulator_window', return_value=200),
            patch.object(platform_windows, 'get_focused_window', return_value=200),
            patch.object(platform_windows, 'set_focus_window') as set_focus,
        ):
            self.assertTrue(self.platform.emulator_hide_window(restore_focus_hwnd=100))

        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            ['F:/mumu/shell/MuMuManager.exe', 'control', '-v', '1', 'hide_window'],
        )
        set_focus.assert_called_once_with(100)

    def test_mumu12_not_started_skips_hide_command(self):
        self.set_instance('F:/mumu/shell/MuMuPlayer.exe', 'MuMuPlayer-12.0-0')
        info = {'0': {'is_process_started': False}}
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=info),
            patch.object(platform_windows.subprocess, 'run') as run,
        ):
            self.assertFalse(self.platform.emulator_hide_window())
        run.assert_not_called()

    def test_mumu12_falls_back_to_api_hide_player_window(self):
        self.set_instance('F:/mumu/nx_main/MuMuNxMain.exe', 'MuMuPlayer-15.0-2')
        fail = SimpleNamespace(returncode=1, stdout='', stderr='unknown')
        ok = SimpleNamespace(returncode=0, stdout='', stderr='')
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=None),
            patch.object(platform_windows.subprocess, 'run', side_effect=[fail, ok]) as run,
        ):
            self.assertTrue(self.platform.emulator_hide_window())

        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ['F:/mumu/nx_main/MuMuManager.exe', 'control', '-v', '2', 'hide_window'],
        )
        self.assertEqual(
            run.call_args_list[1].args[0],
            ['F:/mumu/nx_main/MuMuManager.exe', 'api', '-v', '2', 'hide_player_window'],
        )

    def test_mumu12_missing_manager_stops_immediately(self):
        self.set_instance('F:/mumu/shell/MuMuPlayer.exe', 'MuMuPlayer-12.0-0')
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=None),
            patch.object(platform_windows.subprocess, 'run', side_effect=FileNotFoundError('missing')) as run,
        ):
            self.assertFalse(self.platform.emulator_hide_window())
        run.assert_called_once()

    def test_ldplayer_hides_visible_window(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1', serial='127.0.0.1:5557')
        stdout = '0,雷电0,101,201,1,11,21\n1,雷电1,102,202,1,12,22,1280,720,160\n'
        result = SimpleNamespace(returncode=0, stdout=stdout)
        with (
            patch.object(platform_windows.subprocess, 'run', return_value=result),
            patch.object(platform_windows, 'get_window_process_id', return_value=12),
            patch.object(platform_windows.ctypes.windll.user32, 'IsWindowVisible', return_value=1),
            patch.object(platform_windows, 'get_focused_window', return_value=102),
            patch.object(platform_windows, 'set_focus_window') as set_focus,
            patch.object(platform_windows, 'hide_window') as hide,
        ):
            self.assertTrue(self.platform.emulator_hide_window(restore_focus_hwnd=50))

        set_focus.assert_called_once_with(50)
        hide.assert_called_once_with(102)

    def test_ldplayer_already_hidden_or_headless_returns_true(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1', serial='127.0.0.1:5557')
        cases = [
            ('1,雷电1,0,202,1,12,22\n', 0),
            ('1,雷电1,102,202,1,12,22\n', 0),
        ]
        for stdout, visible in cases:
            with (
                self.subTest(stdout=stdout),
                patch.object(platform_windows.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=stdout)),
                patch.object(platform_windows, 'get_window_process_id', return_value=12),
                patch.object(platform_windows.ctypes.windll.user32, 'IsWindowVisible', return_value=visible),
                patch.object(platform_windows, 'hide_window') as hide,
            ):
                self.assertTrue(self.platform.emulator_hide_window())
                hide.assert_not_called()

    def test_ldplayer_reused_handle_or_stopped_returns_false(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1', serial='127.0.0.1:5557')
        cases = [
            ('1,雷电1,0,0,0,-1,-1\n', 12),
            ('1,雷电1,102,202,1,12,22\n', 99),
        ]
        for stdout, actual_pid in cases:
            with (
                self.subTest(stdout=stdout, actual_pid=actual_pid),
                patch.object(platform_windows.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=stdout)),
                patch.object(platform_windows, 'get_window_process_id', return_value=actual_pid),
                patch.object(platform_windows, 'hide_window') as hide,
            ):
                self.assertFalse(self.platform.emulator_hide_window())
                hide.assert_not_called()

    def test_ldplayer9_keeps_mini_launch_flag_for_restorable_window_handle(self):
        instance = EmulatorInstance(serial='127.0.0.1:5555', name='leidian0', path='D:/LDPlayer9/dnplayer.exe')
        with patch.object(self.platform, 'execute') as execute:
            for enabled in (False, True):
                self.platform.config = SimpleNamespace(EmulatorManagement_HideEmulatorWindow=enabled)
                self.platform._emulator_start(instance)
                self.assertIn('--mini', execute.call_args.args[0])
                self.assertNotIn('--hide', execute.call_args.args[0])

    def test_other_emulator_and_ssh_behavior(self):
        self.set_instance('D:/Nox/bin/Nox.exe', 'Nox_1', serial='127.0.0.1:62001')
        with (
            patch.object(self.platform, '_get_emulator_window', return_value=300),
            patch.object(platform_windows, 'hide_window') as hide,
        ):
            self.assertTrue(self.platform.emulator_hide_window())
        hide.assert_called_once_with(300)

        self.platform.emulator_instance = None
        self.assertFalse(self.platform.emulator_hide_window())

        ssh_instance = SimpleNamespace(type='SSH', name='', path='', emulator=SimpleNamespace(path=''))
        self.platform.emulator_instance = ssh_instance
        self.assertFalse(self.platform.emulator_hide_window())


@unittest.skipUnless(IS_WINDOWS, 'Windows 模拟器恢复显示窗口测试')
class TestEmulatorShowWindow(unittest.TestCase):
    def setUp(self):
        self.platform = PlatformWindows.__new__(PlatformWindows)
        self.platform.config = SimpleNamespace(EmulatorManagement_HideEmulatorWindow=True)
        self.enterContext(patch.object(platform_windows, 'logger'))

    def set_instance(self, path, name, serial='127.0.0.1:16416'):
        self.platform.emulator_instance = EmulatorInstance(serial=serial, name=name, path=path)

    def test_mumu12_uses_control_show_window(self):
        self.set_instance('F:/mumu/shell/MuMuPlayer.exe', 'MuMuPlayer-12.0-1')
        ok = SimpleNamespace(returncode=0, stdout='', stderr='')
        info = {'1': {'is_process_started': True, 'pid': 20}}
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=info),
            patch.object(platform_windows.subprocess, 'run', return_value=ok) as run,
        ):
            self.assertTrue(self.platform.emulator_show_window())

        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            ['F:/mumu/shell/MuMuManager.exe', 'control', '-v', '1', 'show_window'],
        )

    def test_mumu12_falls_back_to_api_show_player_window(self):
        self.set_instance('F:/mumu/nx_main/MuMuNxMain.exe', 'MuMuPlayer-15.0-2')
        fail = SimpleNamespace(returncode=1, stdout='', stderr='unknown')
        ok = SimpleNamespace(returncode=0, stdout='', stderr='')
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=None),
            patch.object(platform_windows.subprocess, 'run', side_effect=[fail, ok]) as run,
        ):
            self.assertTrue(self.platform.emulator_show_window())

        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[0],
            ['F:/mumu/nx_main/MuMuManager.exe', 'control', '-v', '2', 'show_window'],
        )
        self.assertEqual(
            run.call_args_list[1].args[0],
            ['F:/mumu/nx_main/MuMuManager.exe', 'api', '-v', '2', 'show_player_window'],
        )

    def test_mumu12_not_started_skips_show_command(self):
        self.set_instance('F:/mumu/shell/MuMuPlayer.exe', 'MuMuPlayer-12.0-0')
        info = {'0': {'is_process_started': False}}
        with (
            patch.object(self.platform, '_mumu12_instances', return_value=info),
            patch.object(platform_windows.subprocess, 'run') as run,
        ):
            self.assertFalse(self.platform.emulator_show_window())
        run.assert_not_called()

    def test_ldplayer_restores_hidden_window(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1', serial='127.0.0.1:5557')
        stdout = '1,雷电1,102,202,1,12,22,1280,720,160\n'
        with (
            patch.object(platform_windows.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=stdout)),
            patch.object(platform_windows, 'get_window_process_id', return_value=12),
            patch.object(platform_windows.ctypes.windll.user32, 'IsWindowVisible', return_value=0),
            patch.object(platform_windows, 'show_window') as show,
        ):
            self.assertTrue(self.platform.emulator_show_window())
        show.assert_called_once_with(102)

    def test_ldplayer_without_hwnd_or_stopped_skips_show(self):
        self.set_instance('D:/LDPlayer9/dnplayer.exe', 'leidian1', serial='127.0.0.1:5557')
        for stdout in ('1,雷电1,0,202,1,12,22\n', '1,雷电1,0,0,0,-1,-1\n'):
            with (
                self.subTest(stdout=stdout),
                patch.object(platform_windows.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=stdout)),
                patch.object(platform_windows, 'show_window') as show,
            ):
                self.assertFalse(self.platform.emulator_show_window())
                show.assert_not_called()

    def test_other_emulator_restores_hidden_window_and_skips_ssh(self):
        self.set_instance('D:/Nox/bin/Nox.exe', 'Nox_1', serial='127.0.0.1:62001')
        with (
            patch.object(self.platform, '_get_emulator_window', return_value=300) as get_win,
            patch.object(platform_windows, 'show_window') as show,
        ):
            self.assertTrue(self.platform.emulator_show_window())
        get_win.assert_called_once_with(include_hidden=True)
        show.assert_called_once_with(300)

        ssh_instance = SimpleNamespace(type='SSH', name='', path='', emulator=SimpleNamespace(path=''))
        self.platform.emulator_instance = ssh_instance
        self.assertFalse(self.platform.emulator_show_window())


class TestAlasHideEmulatorWindowOnStart(unittest.TestCase):
    def _make_alas(self, enabled: bool):
        import alas as alas_module

        instance = alas_module.AzurLaneAutoScript.__new__(alas_module.AzurLaneAutoScript)
        instance.config = SimpleNamespace(EmulatorManagement_HideEmulatorWindow=enabled)
        instance._emulator_window_hidden_on_start = False
        return instance

    def test_disabled_config_skips_hide(self):
        instance = self._make_alas(enabled=False)
        instance.__dict__['device'] = Mock()
        self.assertFalse(instance._hide_emulator_window_on_start(use_device=True))
        instance.device.emulator_hide_window.assert_not_called()

    def test_pre_connect_success_marks_done_once(self):
        instance = self._make_alas(enabled=True)
        fake_platform = Mock()
        fake_platform.emulator_hide_window.return_value = True
        with patch('module.device.platform.Platform', return_value=fake_platform) as plat_cls:
            self.assertTrue(instance._hide_emulator_window_on_start(use_device=False))
            self.assertTrue(instance._emulator_window_hidden_on_start)
            # 后续连上 device 后不重复隐藏
            instance.__dict__['device'] = Mock()
            self.assertFalse(instance._hide_emulator_window_on_start(use_device=True))

        plat_cls.assert_called_once_with(instance.config, connect=False)
        fake_platform.emulator_hide_window.assert_called_once_with()
        instance.device.emulator_hide_window.assert_not_called()

    def test_pre_connect_miss_retries_after_device_ready_and_supports_toggle(self):
        instance = self._make_alas(enabled=True)
        fake_platform = Mock()
        fake_platform.emulator_hide_window.return_value = False
        with patch('module.device.platform.Platform', return_value=fake_platform):
            self.assertFalse(instance._hide_emulator_window_on_start(use_device=False))
            self.assertFalse(instance._emulator_window_hidden_on_start)

        fake_device = Mock()
        fake_device.emulator_hide_window.return_value = True
        instance.__dict__['device'] = fake_device
        self.assertTrue(instance._hide_emulator_window_on_start(use_device=True))
        self.assertTrue(instance._emulator_window_hidden_on_start)
        fake_device.emulator_hide_window.assert_called_once_with()

        # 关闭再重开后允许再次触发隐藏
        instance.config.EmulatorManagement_HideEmulatorWindow = False
        self.assertFalse(instance._hide_emulator_window_on_start(use_device=True))
        self.assertFalse(instance._emulator_window_hidden_on_start)
        instance.config.EmulatorManagement_HideEmulatorWindow = True
        self.assertTrue(instance._hide_emulator_window_on_start(use_device=True))
        self.assertEqual(fake_device.emulator_hide_window.call_count, 2)

    def test_hide_exception_is_swallowed(self):
        instance = self._make_alas(enabled=True)
        fake_device = Mock()
        fake_device.emulator_hide_window.side_effect = RuntimeError('boom')
        instance.__dict__['device'] = fake_device
        with patch('alas.logger'):
            self.assertFalse(instance._hide_emulator_window_on_start(use_device=True))
        self.assertTrue(instance._emulator_window_hidden_on_start)

    def test_loop_finally_restores_window_on_exit(self):
        instance = self._make_alas(enabled=True)
        fake_device = Mock()
        fake_device.emulator_show_window.return_value = True
        instance.__dict__['device'] = fake_device
        instance._emulator_window_hidden_on_start = True

        with patch.object(instance, '_loop_body', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                instance.loop()

        fake_device.emulator_show_window.assert_called_once_with()
        self.assertFalse(instance._emulator_window_hidden_on_start)

    def test_restore_on_exit_skipped_when_disabled_or_no_config(self):
        instance = self._make_alas(enabled=False)
        fake_device = Mock()
        instance.__dict__['device'] = fake_device
        self.assertFalse(instance._restore_emulator_window_on_exit())
        fake_device.emulator_show_window.assert_not_called()

        del instance.__dict__['config']
        self.assertFalse(instance._restore_emulator_window_on_exit())


@unittest.skipUnless(IS_WINDOWS, '父进程恢复显示模拟器窗口测试')
class TestSupervisorRestoreEmulatorWindow(unittest.TestCase):
    def test_skips_when_disabled_or_ssh(self):
        from module.runtime import supervisor

        with patch.object(supervisor, 'read_instance_supervisor_config', return_value={'hide_emulator_window': False}):
            self.assertFalse(supervisor.restore_emulator_window_if_needed('alas'))

        with patch.object(
            supervisor,
            'read_instance_supervisor_config',
            return_value={'hide_emulator_window': True, 'emulator_type': 'SSH'},
        ):
            self.assertFalse(supervisor.restore_emulator_window_if_needed('alas'))

    def test_restores_running_mumu12_and_skips_stopped(self):
        from module.runtime import supervisor

        cfg = {
            'hide_emulator_window': True,
            'emulator_type': 'MuMuPlayer12',
            'emulator_name': 'MuMuPlayer-12.0-1',
            'emulator_path': 'F:/mumu/shell/MuMuPlayer.exe',
            'emulator_serial': '127.0.0.1:16416',
        }
        with (
            patch.object(supervisor, 'read_instance_supervisor_config', return_value=cfg),
            patch.object(PlatformWindows, '_query_mumu12_instances', return_value={'1': {'is_process_started': True}}),
            patch.object(PlatformWindows, '_show_mumu12_window', return_value=True) as show_mumu,
        ):
            self.assertTrue(supervisor.restore_emulator_window_if_needed('alas'))
        show_mumu.assert_called_once_with('F:/mumu/shell/MuMuPlayer.exe', 1, timeout=5)

        with (
            patch.object(supervisor, 'read_instance_supervisor_config', return_value=cfg),
            patch.object(PlatformWindows, '_query_mumu12_instances', return_value={'1': {'is_process_started': False}}),
            patch.object(PlatformWindows, '_show_mumu12_window') as show_mumu,
        ):
            self.assertFalse(supervisor.restore_emulator_window_if_needed('alas'))
        show_mumu.assert_not_called()

    def test_restores_ldplayer_window(self):
        from module.runtime import supervisor

        cfg = {
            'hide_emulator_window': True,
            'emulator_type': 'LDPlayer9',
            'emulator_name': 'leidian1',
            'emulator_path': 'D:/LDPlayer9/dnplayer.exe',
            'emulator_serial': '127.0.0.1:5557',
        }
        with (
            patch.object(supervisor, 'read_instance_supervisor_config', return_value=cfg),
            patch.object(PlatformWindows, '_query_ldplayer_window', return_value=(102, 12, False)),
            patch.object(platform_windows, 'show_window') as show,
        ):
            self.assertTrue(supervisor.restore_emulator_window_if_needed('alas'))
        show.assert_called_once_with(102)
