"""Tag handling with a flaky reader, with the hardware faked. Run: python3 -m unittest discover tests"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for name in ("board", "busio", "pychromecast", "mutagen", "nfc_reader", "lgpio",
             "adafruit_pn532", "adafruit_pn532.adafruit_pn532", "adafruit_pn532.i2c"):
    sys.modules.setdefault(name, mock.MagicMock())

import nfc_player as np  # noqa: E402

# The real reader module, under another name so test_buttons.py can keep its fake one
spec = importlib.util.spec_from_file_location("real_nfc_reader", ROOT / "nfc_reader.py")
nfc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nfc)

UID, OTHER = bytes.fromhex("047c9342fb1290"), bytes.fromhex("04aaaaaaaaaaaa")


def tag_data(text):
    payload = b"\x02en" + text.encode()
    record = bytes([0xD1, 1, len(payload)]) + b"T" + payload
    data = bytes([3, len(record)]) + record + b"\xfe"
    return data + bytes(-len(data) % 16)


class Tags(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now, self.reads, self.lost = 1000.0, [], set()
        self.data = tag_data('{"id": 1, "title": "a tag that needs several reads"}')
        for target, attr, value in (
                (np, "nfc", nfc), (np, "TAG_CACHE", Path(tmp.name) / "known_tags.json"),
                (nfc, "read16", self.read16), (nfc, "poll", lambda _: None),
                (nfc.time, "sleep", lambda _: None), (np.time, "monotonic", lambda: self.now)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.worker = mock.MagicMock()
        self.w = np.TagWatcher(self.worker)

    def read16(self, _, page):
        self.reads.append(page)
        i = (page - 4) * 4
        return None if page in self.lost else self.data[i:i + 16]

    def sent(self):
        return [c.args for c in self.worker.send.call_args_list]

    def test_failed_read_carries_on_from_last_good_page(self):
        self.lost = {12}
        self.w.seen(None, UID)
        self.assertEqual(self.sent(), [])
        self.lost, self.reads = set(), []
        self.w.seen(None, UID)
        self.assertEqual(self.sent(), [("start", 1)])
        self.assertEqual(self.reads[0], 12)

    def test_pages_are_never_mixed_between_tags(self):
        self.lost = {12}
        self.w.seen(None, UID)
        self.lost, self.reads = set(), []
        self.data = tag_data('{"id": 2, "title": "a tag that needs several reads"}')
        self.w.seen(None, OTHER)
        self.assertEqual((self.reads[0], self.sent()), (4, [("start", 2)]))

    def test_known_tag_starts_after_restart_without_a_good_read(self):
        self.w.seen(None, UID)
        self.worker.reset_mock()
        self.lost = {4}
        again = np.TagWatcher(self.worker)
        again.seen(None, UID)
        again.seen(None, UID)
        self.assertEqual(self.sent(), [("start", 1)])

    def test_rewritten_tag_switches_album(self):
        self.w.seen(None, UID)
        self.worker.reset_mock()
        self.data = tag_data('{"id": 2}')
        again = np.TagWatcher(self.worker)
        for _ in range(3):
            again.seen(None, UID)
        self.assertEqual(self.sent(), [("start", 1), ("start", 2)])
        self.assertEqual(np.load_known(), {UID.hex(): 2})

    def test_only_a_long_absence_pauses(self):
        self.w.seen(None, UID)
        for _ in range(100):
            self.now += (np.REMOVE_GRACE - 1) / 100
            self.w.missed()
        self.w.seen(None, UID)
        self.assertEqual(self.sent(), [("start", 1)])
        for _ in range(5):
            self.now += np.REMOVE_GRACE / 4
            self.w.missed()
        self.w.seen(None, UID)
        self.assertEqual(self.sent(), [("start", 1), ("pause",), ("resume",)])

    def test_damaged_cache_is_ignored(self):
        np.TAG_CACHE.write_text("[broken")
        self.assertEqual(np.load_known(), {})


if __name__ == "__main__":
    unittest.main()
