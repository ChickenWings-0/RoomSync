"""Linux capture backend: PipeWire/PulseAudio sink monitor via `soundcard`.

On Linux "the audio that is playing" is a *monitor source*: every sink
(speakers, headphones, a Bluetooth headset) has a matching
`<sink-name>.monitor` source that replays whatever is being sent to it.
`soundcard` talks the PulseAudio client protocol, which pipewire-pulse serves
natively, so a monitor recorder here is an ordinary PipeWire capture stream —
visible in pavucontrol's Recording tab and re-routable from there like any
other recording app.

The device is chosen once at `open()`: the monitor of whatever sink is the
default at that moment. Switching outputs afterwards does not follow
automatically; the stream can be moved in pavucontrol, or the mode restarted.
"""

import numpy as np
import structlog

from .base import BackendUnavailable, CaptureError

logger = structlog.get_logger()

# What the capture stream is called in pavucontrol / `pactl list clients`.
# Set explicitly because soundcard otherwise infers it from sys.argv[0], which
# under the systemd unit is a bare "main.py".
CLIENT_NAME = "RoomSync"

# Fragment size requested from the server. Matches the analyser's default
# chunk (settings.audio.chunk_size = 1024) so each `read()` is one fragment,
# ~21 ms at 48 kHz, rather than waiting on a much larger default buffer.
BLOCKSIZE = 1024


class SoundcardLoopback:
    """Monitor-source capture through the `soundcard` library."""

    name = "pipewire-monitor"

    def __init__(self):
        self.sample_rate = 48000
        self.channels = 2
        self._recorder = None
        self._device_id = ""

    @staticmethod
    def _import():
        try:
            import soundcard as sc
        except ImportError as exc:
            raise BackendUnavailable(
                "The 'soundcard' library is not installed (pip install soundcard)."
            ) from exc
        except Exception as exc:
            # cffi could not load libpulse — the library imports but has no
            # server to talk to. Under PipeWire that means pipewire-pulse.
            raise BackendUnavailable(
                "soundcard could not reach PulseAudio/PipeWire (%s). Is "
                "pipewire-pulse running?" % exc
            ) from exc
        return sc

    @classmethod
    def _find_monitor(cls, sc):
        """The monitor source of the default sink, else any monitor at all."""
        try:
            monitors = [m for m in sc.all_microphones(include_loopback=True)
                        if getattr(m, "isloopback", False)]
        except Exception as exc:
            raise BackendUnavailable(
                "Could not enumerate audio sources (%s)." % exc
            ) from exc
        if not monitors:
            raise BackendUnavailable(
                "No sink monitor source found. Every PipeWire/PulseAudio output "
                "has a '<sink>.monitor' source; none is present."
            )

        try:
            speaker = sc.default_speaker()
        except Exception:
            speaker = None
        if speaker is not None:
            want = speaker.id + ".monitor"
            for m in monitors:
                if m.id == want:
                    return m
            logger.warning("Default sink has no matching monitor; using first monitor",
                           default_sink=speaker.id, using=monitors[0].id)
        return monitors[0]

    @classmethod
    def probe(cls) -> None:
        """Is there a monitor source to record from? Raises BackendUnavailable."""
        sc = cls._import()
        cls._find_monitor(sc)

    def open(self) -> None:
        sc = self._import()
        try:
            sc.set_name(CLIENT_NAME)
        except Exception:
            pass   # cosmetic — the stream just shows up under "main.py"

        monitor = self._find_monitor(sc)
        try:
            # Ask for stereo and mix down in read(): the server remixes any
            # sink layout to 2ch, so this is the same code path for every sink.
            self._recorder = monitor.recorder(
                samplerate=self.sample_rate,
                channels=self.channels,
                blocksize=BLOCKSIZE,
            )
            self._recorder.__enter__()
        except Exception as exc:
            self.close()
            raise BackendUnavailable(
                "Could not open monitor source '%s': %s" % (monitor.id, exc)
            ) from exc

        self._device_id = monitor.id
        logger.info("PipeWire monitor opened", device=monitor.name, id=monitor.id,
                    sample_rate=self.sample_rate, channels=self.channels,
                    client=CLIENT_NAME)

    def read(self, frames: int) -> np.ndarray:
        if self._recorder is None:
            raise CaptureError("recorder is not open")
        try:
            data = self._recorder.record(numframes=frames)
        except Exception as exc:
            raise CaptureError("monitor read failed on %s: %s" % (self._device_id, exc)) from exc

        # soundcard returns float32 (frames, channels) in [-1, 1]. Mixdown is
        # the backend's job — see LoopbackSource.
        if data.ndim == 2:
            data = data.mean(axis=1)
        return np.ascontiguousarray(data, dtype=np.float32)

    def close(self) -> None:
        if self._recorder is not None:
            try:
                self._recorder.__exit__(None, None, None)
            except Exception:
                pass
            self._recorder = None
