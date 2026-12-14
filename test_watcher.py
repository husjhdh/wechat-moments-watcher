"""离线测试，不操作真实微信窗口，不写监控记录。"""
import time
import unittest
from unittest.mock import patch

from PIL import Image
import wechat_moments_watcher as core


class FocusTest(unittest.TestCase):
    def setUp(self):
        self.wx, self.chat, self.other = 100, 101, 200
        self.gui = self.start(patch.object(core, "win32gui"))
        self.gui.GetForegroundWindow.return_value = self.other
        self.gui.IsWindowVisible.return_value = True
        self.gui.IsIconic.return_value = False
        self.api = self.start(patch.object(core, "win32api"))
        self.api.GetAsyncKeyState.return_value = 0
        self.start(patch.object(core, "window_pid", side_effect=lambda h: h // 100))
        self.start(patch.multiple(core, _user_active=False, _last_click=time.time(),
                                  _last_restore=0, _standalone=True, log=lambda msg: None))
        self.watcher = core.FocusWatcher(self.wx)
        self.start(patch.object(core, "_watcher", self.watcher))
        self.restore = self.start(patch.object(core, "restore_foreground", return_value=False))
        self.gui.GetForegroundWindow.return_value = self.wx

    def start(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_bounded_retries(self):
        for _ in range(core.FOCUS_RETRIES + 1):
            self.watcher._observe()
        self.assertEqual(self.restore.call_count, core.FOCUS_RETRIES)
        self.assertEqual(self.watcher.fails, 1)
        with self.assertRaises(core.UserActive):
            core.guard()

    def test_manual_click_during_retry(self):
        self.watcher._observe()
        self.watcher.user_click_t = time.time()
        self.watcher._observe()
        self.restore.assert_called_once_with(self.wx, self.other)
        self.assertTrue(core._user_active and self.watcher.opened_target)

    def test_alt_tab_to_chat(self):
        self.gui.GetForegroundWindow.return_value = self.chat
        self.api.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key in (
            core.win32con.VK_MENU, core.win32con.VK_TAB) else 0
        self.watcher._observe()
        self.restore.assert_not_called()
        self.assertTrue(core._user_active)
        self.assertFalse(self.watcher.opened_target)

    def test_user_switch_during_hover(self):
        self.gui.GetForegroundWindow.return_value = self.other
        def switch(_):
            self.watcher.user_switch_t = time.time()
        with patch.object(core, "target_at", return_value=(self.wx, 5, 5)), \
                patch.object(core.time, "sleep", side_effect=switch):
            with self.assertRaises(core.RoundAbort):
                core.post_click(self.wx, 5, 5)
        for call in self.api.PostMessage.call_args_list:
            self.assertEqual(call.args[1], core.win32con.WM_MOUSEMOVE)

    def test_foreground_chat_and_unsafe_game_skip_before_moving(self):
        with patch.multiple(core, log_display_change=lambda: None,
                            get_window_or_none=lambda: self.wx, foreground_exe=lambda: "game.exe",
                            is_gaming_now=lambda exe: True, foreground_elevated=lambda: False), \
                patch.object(core, "renderable") as move:
            self.gui.GetForegroundWindow.return_value = self.chat
            core._check_once({"refresh_stats_standalone": [20, 0]})
            self.gui.GetForegroundWindow.return_value = self.other
            core._check_once({"refresh_stats_standalone": [20, 1],
                              "refresh_last_steal_standalone": 20})
            move.assert_not_called()


class CacheTest(unittest.TestCase):
    def test_exact_pixels_only_and_bounded(self):
        image = Image.new("RGB", (20, 20))
        with patch.object(core, "_ocr_cache", core.OrderedDict()), \
                patch.object(core, "OCR_CACHE_SIZE", 2), \
                patch.object(core, "_recognize", return_value=[{"text": "A"}]) as read:
            core.ocr_lines(image)[0]["text"] = "B"
            self.assertEqual(core.ocr_lines(image.copy())[0]["text"], "A")
            self.assertEqual(read.call_count, 1)
            for n in range(1, 4):
                image.putpixel((0, 0), (0, 0, n))
                core.ocr_lines(image)
            self.assertEqual(read.call_count, 4)
            self.assertEqual(len(core._ocr_cache), 2)


class PrivacyTest(unittest.TestCase):
    def test_defaults_and_directory_names(self):
        self.assertEqual(core.FRIENDS, [])
        self.assertFalse(core.DEBUG_SCREENSHOTS)
        image = unittest.mock.Mock()
        core.save_debug(image, "unused.png")
        image.save.assert_not_called()
        self.assertTrue(core.valid_friend("示例好友"))
        for name in ("", ".", "..", "a/b", "C:", "aux", "name.", None):
            self.assertFalse(core.valid_friend(name))


if __name__ == "__main__":
    unittest.main()
