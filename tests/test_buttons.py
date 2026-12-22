"""Button and LED logic, with the hardware and speaker faked. Run: python3 -m unittest discover tests"""
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for name in ("board", "busio", "pychromecast", "mutagen", "nfc_reader", "lgpio"):
    sys.modules[name] = mock.MagicMock()

import nfc_player as np  # noqa: E402
import panel  # noqa: E402


class FakeMedia:
    def __init__(self):
        self.calls = []
        self.status = types.SimpleNamespace(content_id=None, player_state="IDLE",
                                            idle_reason=None, adjusted_current_time=0.0)

    def play_media(self, url, *_, current_time=None, **__):
        self.calls.append(("load", url, current_time))
        self.status.content_id, self.status.player_state = url, "PLAYING"
        self.status.adjusted_current_time = current_time or 0.0

    def block_until_active(self, timeout=None):
        pass

    def seek(self, pos):
        self.calls.append(("seek", pos))  # status deliberately left stale, like the real thing


class FakeSpeaker:
    def __init__(self):
        self.cast = types.SimpleNamespace(media_controller=FakeMedia())
        self.fail = False

    def connected(self):
        return not self.fail

    def connect(self):
        if self.fail:
            raise RuntimeError("no speaker")
        return self.cast

    def close(self):
        pass


class Buttons(unittest.TestCase):
    def setUp(self):
        self.sp = FakeSpeaker()
        self.mc = self.sp.cast.media_controller
        self.p = np.Player(self.sp)
        self.p.url_for = lambda t: t["path"].name
        self.p.tracks = [{"path": Path(f"{i}.mp3"), "title": str(i), "artist": None, "album": "a"}
                         for i in (1, 2, 3)]

    def at(self, index, seconds):
        self.p.load(index, 0.0)
        self.p.started_at -= seconds
        self.mc.status.adjusted_current_time = seconds
        self.mc.calls.clear()

    def test_back_mid_track_restarts(self):
        self.at(1, 30)
        self.p.back()
        self.assertEqual((self.p.index, self.mc.calls), (1, [("seek", 0)]))

    def test_back_early_goes_to_previous(self):
        self.at(1, 2)
        self.p.back()
        self.assertEqual(self.p.index, 0)

    def test_back_early_on_first_track_stays(self):
        self.at(0, 2)
        self.p.back()
        self.assertEqual(self.p.index, 0)

    def test_back_twice_goes_to_previous_despite_stale_status(self):
        self.at(2, 30)
        self.p.back()
        self.p.back()
        self.assertEqual(self.p.index, 1)

    def test_back_after_resume_mid_track_restarts(self):
        self.p.load(1, 60.0)
        self.p.back()
        self.assertEqual((self.p.index, self.mc.calls[-1]), (1, ("seek", 0)))

    def test_next(self):
        self.at(0, 30)
        self.p.next()
        self.assertEqual(self.p.index, 1)

    def test_next_on_last_does_nothing(self):
        self.at(2, 30)
        self.p.next()
        self.assertEqual((self.p.index, self.mc.calls), (2, []))

    def test_ignored_unless_playing(self):
        for state in ("idle", "paused", "finished"):
            self.at(1, 1)
            self.p.state = state
            self.p.back()
            self.p.next()
            self.assertEqual((self.p.index, self.mc.calls), (1, []))

    def test_failed_next_is_reloaded_on_resume(self):
        self.at(0, 30)
        self.sp.fail = True
        with self.assertRaises(RuntimeError):
            self.p.next()
        self.p.state = "paused"  # what CastWorker does
        self.sp.fail = False
        self.p.resume()
        self.assertEqual(self.mc.calls, [("load", "2.mp3", None)])


class Leds(unittest.TestCase):
    def setUp(self):
        self.panel = panel.Panel()

    def test_modes(self):
        p = self.panel
        self.assertEqual(p.mode(), "blink")
        p.online = True
        self.assertEqual(p.mode(), "starting")
        p.ready = True
        self.assertEqual(p.mode(), "glow")
        p.is_playing = lambda: True
        self.assertEqual(p.mode(), "playing")
        p.online = False
        self.assertEqual(p.mode(), "blink")

    def test_press_turns_leds_off_and_fires_once(self):
        p, low, duties, presses = self.panel, set(), [], []
        p.online = p.ready = True
        p.is_playing = lambda: True
        p.on_press = presses.append
        lg = panel.lgpio
        with mock.patch.object(p, "_watch_network"), \
                mock.patch.object(lg, "gpio_read", lambda h, pin: 0 if pin in low else 1), \
                mock.patch.object(lg, "tx_pwm", lambda h, pin, f, d: duties.append(d)):
            p.start()
            time.sleep(0.2)
            half = duties[-1]
            low.add(27)
            time.sleep(0.2)
            self.assertEqual(duties[-1], 0)
            low.clear()
            time.sleep(0.2)
            self.assertEqual(duties[-1], half)
            p.close()
        self.assertEqual(presses, [2])

    def test_led_pins_are_open_drain_only(self):
        lg = mock.MagicMock(SET_OPEN_DRAIN=4, SET_PULL_UP=32)
        with mock.patch.object(panel, "lgpio", lg):
            panel.Panel()
        for call in lg.gpio_claim_output.call_args_list:
            self.assertEqual(call.args[2:], (0, 36))


if __name__ == "__main__":
    unittest.main()
