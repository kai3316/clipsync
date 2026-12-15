import logging

logger = logging.getLogger(__name__)


class NotificationManager:
    """The one desktop-notification behaviour still in use: the alert sound.

    Tray icons, the macOS tray pipe and ``notify-send`` belong to the legacy
    Tk shell and have no caller in the sidecar.  Keeping them here made this
    class look like a live delivery path and carried a whole sender thread and
    pipe protocol that no production code could reach.  The desktop host owns
    its own notifications now; this object is only the sound hook the LAN
    runtime calls (and the tests patch).
    """

    @staticmethod
    def play_sound():
        """Play a short system notification sound (per platform).

        The caller gates this on the user's ``sound_enabled`` setting. This
        only ever fails silently — a missing sound tool must not break the
        notification flow.
        """
        import subprocess
        import sys

        try:
            if sys.platform == "win32":
                import winsound

                # SystemNotification is the Windows "you got something" sound;
                # async so it doesn't block the caller.
                winsound.PlaySound("SystemNotification", winsound.SND_ALIAS | winsound.SND_ASYNC)
            elif sys.platform == "darwin":
                subprocess.run(
                    ["afplay", "/System/Library/Sounds/Ping.aiff"], capture_output=True, timeout=5
                )
            else:
                # Linux: try the freedesktop complete sound via a few tools.
                # Only stop at the first tool that actually succeeds — a tool
                # may exist yet fail (missing sound file, no audio server), in
                # which case the next one should get a chance.
                for cmd in (
                    ["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
                    ["canberra-gtk-play", "-i", "complete"],
                    ["aplay", "/usr/share/sounds/alsa/Front_Center.wav"],
                ):
                    try:
                        r = subprocess.run(cmd, capture_output=True, timeout=5)
                        if r.returncode == 0:
                            break
                    except Exception:
                        continue
        except Exception:
            logger.debug("play_sound failed", exc_info=True)


notification_mgr = NotificationManager()
