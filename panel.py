"""Front panel: two push buttons, each with its own LED.

LED wiring (see docs/veroboard-layout.png): GPIO -> base of an NPN transistor with NO base
resistor. So the LED pins must NEVER be driven high. They are open-drain with the Pi's
internal pull-up: "1" releases the pin (the ~50k pull-up feeds the base, LED on) and "0"
pulls it low (LED off). PWM between those two states does the dimming.

This module only imports light things, so the LEDs can start before the slow imports.
"""
import logging
import math
import os
import socket
import threading
import time

import lgpio

BUTTON_PINS = (17, 27)     # button 1 (back), button 2 (next); pressed = connected to GND
LED_PINS = (4, 5)
PWM_HZ = 200
TICK = 0.02                # seconds between button checks
DEBOUNCE_TICKS = 2         # a change must hold for this many checks to count
GLOW_PERIOD = 4.0          # seconds for one fade up + down
BLINK_PERIOD = 0.25        # fast blink while there's no network
GAMMA = 2.2                # eyes aren't linear: perceived brightness -> PWM duty
PLAYING_LEVEL = float(os.environ.get("LED_PLAYING", "0.5"))  # perceived, 0-1
NETWORK_GRACE = 5.0        # ignore network drop-outs shorter than this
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


def level_for(mode, t):
    """Perceived brightness 0-1 for a mode at time t."""
    if mode == "blink":
        return 1.0 if t % BLINK_PERIOD < BLINK_PERIOD / 2 else 0.0
    if mode == "playing":
        return PLAYING_LEVEL
    if mode == "glow":
        return 0.08 + 0.92 * (0.5 - 0.5 * math.cos(2 * math.pi * t / GLOW_PERIOD))
    return 1.0  # starting up: solid, same as while the Pi boots


def duty_for(level):
    return round(100 * max(0.0, min(1.0, level)) ** GAMMA, 1)


class Panel(threading.Thread):
    """Runs the LEDs and buttons. Set `ready`, `is_playing` and `on_press` from outside."""

    def __init__(self):
        super().__init__(daemon=True)
        self.ready = False                  # reader is open, tags will be noticed
        self.is_playing = lambda: False
        self.on_press = lambda button: None  # called with 1 or 2, must return quickly
        self.online = False
        self._last_online = float("-inf")
        self._halt = threading.Event()
        self._duty = None
        self._h = lgpio.gpiochip_open(0)
        for pin in LED_PINS:
            lgpio.gpio_claim_output(self._h, pin, 0, lgpio.SET_OPEN_DRAIN | lgpio.SET_PULL_UP)
        for pin in BUTTON_PINS:
            lgpio.gpio_claim_input(self._h, pin, lgpio.SET_PULL_UP)

    def mode(self):
        if not self.online:
            return "blink"
        if self.is_playing():
            return "playing"
        return "glow" if self.ready else "starting"

    def _set_leds(self, duty):
        if duty == self._duty:
            return
        self._duty = duty
        for pin in LED_PINS:
            lgpio.tx_pwm(self._h, pin, PWM_HZ, duty)

    def _watch_network(self):
        while not self._halt.is_set():
            now = time.monotonic()
            if network_up():
                self._last_online = now
            online = now - self._last_online < NETWORK_GRACE
            if online != self.online:
                log.info("network %s", "up" if online else "down")
                self.online = online
            self._halt.wait(1)

    def run(self):
        threading.Thread(target=self._watch_network, daemon=True).start()
        pressed = [False] * len(BUTTON_PINS)
        changed = [0] * len(BUTTON_PINS)
        while not self._halt.is_set():
            try:
                for i, pin in enumerate(BUTTON_PINS):
                    down = lgpio.gpio_read(self._h, pin) == 0
                    changed[i] = changed[i] + 1 if down != pressed[i] else 0
                    if changed[i] >= DEBOUNCE_TICKS:
                        pressed[i], changed[i] = down, 0
                        if down:
                            log.info("button %d pressed", i + 1)
                            self.on_press(i + 1)
                level = 0.0 if any(pressed) else level_for(self.mode(), time.monotonic())
                self._set_leds(duty_for(level))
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
            lgpio.tx_pwm(self._h, pin, 0, 0)
            lgpio.gpio_write(self._h, pin, 0)
        lgpio.gpiochip_close(self._h)
