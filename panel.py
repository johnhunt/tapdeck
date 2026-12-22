"""Front panel: two push buttons, each with its own LED.

LED wiring (see docs/veroboard-layout.png): GPIO -> base of an NPN transistor with NO base
resistor. So the LED pins must NEVER be driven high. They are open-drain with the Pi's
internal pull-up: "1" releases the pin (the ~50k pull-up feeds the base, LED on) and "0"
pulls it low (LED off).

This module only imports light things, so the LEDs can start before the slow imports.
"""
import logging
import os
import socket
import subprocess
import threading
import time

import lgpio

BUTTON_PINS = (17, 27)     # button 1 (back), button 2 (next); pressed = connected to GND
LED_PINS = (4, 5)
TICK = 0.02                # seconds between button checks
DEBOUNCE_TICKS = 2         # a change must hold for this many checks to count
BLINK_PERIOD = 0.25        # fast blink while there's no network
NETWORK_GRACE = 5.0        # ignore network drop-outs shorter than this
HOLD_SECONDS = 5.0         # hold both buttons this long to switch to the fallback Wi-Fi
FALLBACK_WIFI = os.environ.get("FALLBACK_WIFI", "").strip()  # NetworkManager connection name
WIFI_IFACE = os.environ.get("WIFI_IFACE", "wlan0")

log = logging.getLogger("panel")


def network_up():
    """True once Wi-Fi is associated and has a route out. Sends no packets."""
    try:
        with open(f"/sys/class/net/{WIFI_IFACE}/operstate") as fh:
            if fh.read().strip() != "up":
                return False
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # UDP connect only does a route lookup
        return True
    except OSError:
        return False


def signal_dbm():
    """Wi-Fi signal strength in dBm (about -50 is strong, -80 and below is poor), or None."""
    try:
        with open("/proc/net/wireless") as fh:
            for line in fh:
                if line.strip().startswith(WIFI_IFACE + ":"):
                    return int(float(line.split()[3]))
    except (OSError, ValueError, IndexError):
        pass
    return None


def leds_for(mode, t):
    """(LED 1 on, LED 2 on) for a mode at time t."""
    if mode == "blink":
        on = t % BLINK_PERIOD < BLINK_PERIOD / 2
        return on, on
    if mode == "playing":
        return False, True
    if mode == "ready":
        return False, False
    return True, True  # starting up: same as while the Pi boots


class Panel(threading.Thread):
    """Runs the LEDs and buttons. Set `ready`, `is_playing` and `on_press` from outside."""

    def __init__(self):
        super().__init__(daemon=True)
        self.ready = False                  # reader is open, tags will be noticed
        self.is_playing = lambda: False
        self.on_press = lambda button: None  # called with 1 or 2, must return quickly
        self.signal = signal_dbm
        self.online = False
        self.switching = False              # changing to the fallback Wi-Fi
        self._last_online = float("-inf")
        self._halt = threading.Event()
        self._lit = None
        self._h = lgpio.gpiochip_open(0)
        for pin in LED_PINS:
            lgpio.gpio_claim_output(self._h, pin, 0, lgpio.SET_OPEN_DRAIN | lgpio.SET_PULL_UP)
        for pin in BUTTON_PINS:
            lgpio.gpio_claim_input(self._h, pin, lgpio.SET_PULL_UP)

    def mode(self):
        if self.switching or not self.online:
            return "blink"
        if self.is_playing():
            return "playing"
        return "ready" if self.ready else "starting"

    def _set_leds(self, lit):
        if lit == self._lit:
            return
        for pin, on in zip(LED_PINS, lit):
            lgpio.gpio_write(self._h, pin, int(on))  # open-drain: 1 = released, not driven
        self._lit = lit

    def _use_fallback_wifi(self):
        """Join the fallback network. Lasts until it drops or the Pi restarts, because that
        connection has autoconnect off, so NetworkManager only ever picks the main one."""
        log.info("both buttons held: switching to Wi-Fi %r", FALLBACK_WIFI)
        try:
            r = subprocess.run(["nmcli", "--wait", "45", "connection", "up", "id", FALLBACK_WIFI],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                log.info("joined %r (signal %s dBm)", FALLBACK_WIFI, signal_dbm())
            else:
                log.warning("couldn't join %r: %s", FALLBACK_WIFI, r.stderr.strip())
        except Exception as exc:
            log.warning("couldn't join %r: %s", FALLBACK_WIFI, exc)
        finally:
            self.switching = False

    def _watch_network(self):
        while not self._halt.is_set():
            now = time.monotonic()
            if network_up():
                self._last_online = now
            online = now - self._last_online < NETWORK_GRACE
            if online != self.online:
                log.info("network %s (signal %s dBm)", "up" if online else "down", signal_dbm())
                self.online = online
            self._halt.wait(1)

    def run(self):
        threading.Thread(target=self._watch_network, daemon=True).start()
        pressed = [False] * len(BUTTON_PINS)
        changed = [0] * len(BUTTON_PINS)
        both_since = None  # when both buttons went down; inf once that hold has been used
        while not self._halt.is_set():
            try:
                for i, pin in enumerate(BUTTON_PINS):
                    down = lgpio.gpio_read(self._h, pin) == 0
                    changed[i] = changed[i] + 1 if down != pressed[i] else 0
                    if changed[i] >= DEBOUNCE_TICKS:
                        pressed[i], changed[i] = down, 0
                        if down and not all(pressed):  # second of a two-button hold: no skip
                            log.info("button %d pressed", i + 1)
                            self.on_press(i + 1)
                now = time.monotonic()
                if not all(pressed):
                    both_since = None
                elif both_since is None:
                    both_since = now
                elif now - both_since > HOLD_SECONDS and FALLBACK_WIFI and not self.switching:
                    both_since = float("inf")
                    self.switching = True  # blinks straight away, so you know to let go
                    threading.Thread(target=self._use_fallback_wifi, daemon=True).start()
                self._set_leds((False, False) if any(pressed) and not self.switching
                               else leds_for(self.mode(), now))
            except Exception:  # a panel fault must never stop the music
                log.exception("panel error")
                self._halt.wait(1)
            self._halt.wait(TICK)

    def close(self):
        """LEDs off, pins released."""
        self._halt.set()
        if self.is_alive():
            self.join(timeout=2)
        for pin in LED_PINS:
            lgpio.gpio_write(self._h, pin, 0)
        lgpio.gpiochip_close(self._h)
