#!/usr/bin/env python3
"""Service entry point. Lights the front panel first, because importing the player
takes a while on a Pi Zero, then runs the player."""
import logging


def start_panel():
    try:
        from panel import Panel
        panel = Panel()
        panel.start()
        return panel
    except Exception as exc:  # no buttons/LEDs fitted, or lgpio missing: still play music
        logging.basicConfig(level=logging.INFO)
        logging.warning("front panel unavailable: %s", exc)
        return None


if __name__ == "__main__":
    front_panel = start_panel()
    import nfc_player
    nfc_player.main(front_panel)
