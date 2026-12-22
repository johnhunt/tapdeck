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
        self.lose_pauses = 0
        self.status = types.SimpleNamespace(content_id=None, player_state="IDLE",
                                            idle_reason=None, adjusted_current_time=0.0)

    def play_media(self, url, *_, current_time=None, **__):
        self.calls.append(("load", url, current_time))
        self.status.content_id, self.status.player_state = url, "PLAYING"
        self.status.adjusted_current_time = current_time or 0.0

    def block_until_active(self, timeout=None):
        pass

    def update_status(self):
        pass

    def play(self):
        self.calls.append(("play",))
        self.status.player_state = "PLAYING"

    def pause(self, timeout=None):
        self.calls.append(("pause",))
        if self.lose_pauses:
            self.lose_pauses -= 1
            raise RuntimeError("Execution of pause timed out")
        self.status.player_state = "PAUSED"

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


class PlayerCase(unittest.TestCase):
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


class Buttons(PlayerCase):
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


class Pausing(PlayerCase):
    """Through the real worker thread, with a speaker that drops commands."""

    def setUp(self):
        super().setUp()
        np.STOP.clear()
        self.w = np.CastWorker(self.p)
        self.addCleanup(self.stop)

    def stop(self):
        np.STOP.set()
        if self.w.is_alive():
            self.w.join(3)

    def until(self, check, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not check():
            time.sleep(0.05)
        self.assertTrue(check())

    def test_lost_pauses_are_retried_until_music_stops(self):
        self.at(0, 30)
        self.mc.lose_pauses = 2
        self.w.start()
        self.w.send("pause")
        self.until(lambda: self.p.state == "paused")
        self.assertEqual(self.mc.status.player_state, "PAUSED")
        self.assertEqual(self.mc.calls, [("pause",)] * 3)

    def test_tag_back_before_pause_worked_keeps_playing(self):
        self.at(0, 30)
        self.mc.lose_pauses = 1
        with self.assertRaises(RuntimeError):
            self.p.pause()
        self.p.resume()
        self.assertEqual((self.p.state, self.mc.calls), ("playing", [("pause",)]))

    def test_pause_while_loading_waits_for_the_track(self):
        self.at(0, 0)
        self.mc.status.content_id = None
        self.w.start()
        self.w.send("pause")
        time.sleep(0.6)
        self.assertEqual(self.p.state, "pausing")
        self.mc.status.content_id = self.p.url
        self.until(lambda: self.mc.status.player_state == "PAUSED")

    def test_someone_elses_music_is_not_paused(self):
        self.at(0, 30)
        self.p.load_time -= 100
        self.mc.status.content_id = "other"
        self.p.pause()
        self.assertEqual((self.p.state, self.mc.calls), ("paused", []))

    def test_start_waits_for_wifi(self):
        online, started = [], []
        self.p.start_album = started.append
        self.p.resume = lambda: started.append(self.p.pending_album)
        self.w.online = lambda: bool(online)
        self.w.tag_present.set()
        self.w.start()
        self.w.send("start", 1)
        time.sleep(1.5)
        self.assertEqual(started, [])
        online.append(1)
        self.until(lambda: started == [1])


class Leds(unittest.TestCase):
    def setUp(self):
        self.panel = panel.Panel()

    def test_modes(self):
        p = self.panel
        both, off, second = (True, True), (False, False), (False, True)
        self.assertEqual([panel.leds_for(p.mode(), t) for t in (0, 0.13)], [both, off])
        p.online = True
        self.assertEqual(panel.leds_for(p.mode(), 0), both)
        p.ready = True
        self.assertEqual(panel.leds_for(p.mode(), 0), off)
        p.is_playing = lambda: True
        self.assertEqual(panel.leds_for(p.mode(), 0), second)

    def test_press_turns_leds_off_and_fires_once(self):
        p, low, led, presses = self.panel, set(), {}, []
        p.online = p.ready = True
        p.is_playing = lambda: True
        p.on_press = presses.append
        lg = panel.lgpio
        with mock.patch.object(p, "_watch_network"), \
                mock.patch.object(lg, "gpio_read", lambda h, pin: 0 if pin in low else 1), \
                mock.patch.object(lg, "gpio_write", lambda h, pin, v: led.update({pin: v})):
            p.start()
            time.sleep(0.2)
            self.assertEqual(led, {4: 0, 5: 1})
            low.add(27)
            time.sleep(0.2)
            self.assertEqual(led, {4: 0, 5: 0})
            low.clear()
            time.sleep(0.2)
            self.assertEqual(led, {4: 0, 5: 1})
            p.close()
        self.assertEqual(presses, [2])

    def hold(self, pins, seconds):
        """Hold buttons with a 0.3s threshold; returns (nmcli calls, presses)."""
        p, low, runs, presses = self.panel, set(), [], []
        p.online = p.ready = True
        p.on_press = presses.append
        ok = mock.MagicMock(returncode=0)
        with mock.patch.object(p, "_watch_network"), \
                mock.patch.object(panel, "HOLD_SECONDS", 0.3), \
                mock.patch.object(panel, "FALLBACK_WIFI", "garage"), \
                mock.patch.object(panel.subprocess, "run", lambda a, **k: runs.append(a) or ok), \
                mock.patch.object(panel.lgpio, "gpio_read", lambda h, pin: 0 if pin in low else 1):
            p.start()
            low.update(pins)
            time.sleep(seconds)
            low.clear()
            time.sleep(0.15)
            p.close()
        return runs, presses

    def test_long_hold_of_both_switches_wifi_once(self):
        runs, presses = self.hold({17, 27}, 1.2)
        self.assertEqual([r[-1] for r in runs], ["garage"])
        self.assertLessEqual(len(presses), 1)

    def test_short_hold_of_both_does_not_switch(self):
        self.assertEqual(self.hold({17, 27}, 0.2)[0], [])

    def test_long_hold_of_one_does_not_switch(self):
        self.assertEqual(self.hold({27}, 1.0), ([], [2]))

    def test_led_pins_are_open_drain_only(self):
        lg = mock.MagicMock(SET_OPEN_DRAIN=4, SET_PULL_UP=32)
        with mock.patch.object(panel, "lgpio", lg):
            panel.Panel()
        for call in lg.gpio_claim_output.call_args_list:
            self.assertEqual(call.args[2:], (0, 36))


if __name__ == "__main__":
    unittest.main()
