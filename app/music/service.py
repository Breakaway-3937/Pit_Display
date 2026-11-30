"""
Music service singleton — transport, queue, library and EQ in one place.

`music` is a lazy proxy: safe to import at module level anywhere. Call
`init_music()` once in main() after `init_db()` (it reads and seeds tables).

The service polls the engine on a QTimer rather than subscribing to libVLC
events, deliberately: libVLC fires its callbacks on its own threads, and
touching Qt widgets from there is a crash waiting for an audience. A 250ms
poll on the GUI thread is plenty for a progress bar and end-of-track.
"""

import threading
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from app.config import config
from app.lazy_proxy import LazyProxy
from app.music import eq as eq_module
from app.music import library
from app.music.engine import StartingEngine, make_engine
from app.music.library import Track
from app.music.sources import LocalSource, SpotifySource

_POLL_MS = 250

# Music can only get so loud regardless of where the slider is. Pit noise is
# capped at events, and an amp is easier to damage than to replace.
DEFAULT_VOLUME_CAP = 85


class _MusicService(QObject):

    now_playing_changed = pyqtSignal(object)   # Track | None
    state_changed = pyqtSignal()               # playing/paused/volume/duck
    queue_changed = pyqtSignal()
    library_changed = pyqtSignal()
    eq_changed = pyqtSignal()
    error = pyqtSignal(str)
    engine_changed = pyqtSignal()              # libVLC finished starting (or failed to)
    _engine_made = pyqtSignal(object)          # from the starter thread, queued to this one

    def __init__(self):
        super().__init__()
        # libVLC starts on its own thread. On a Windows pit it took 11.0 of a
        # 12.6 s boot (Central_Home, 2026-10-24): it opens every plugin DLL
        # when it has no plugin cache (`vlc_cache.py`). The app comes up
        # without waiting; a stand-in answers until the real engine arrives.
        self._engine = StartingEngine()
        self._closed = False
        self._pending: Track | None = None     # pressed play before it was ready
        self._ready = threading.Event()
        self._engine_made.connect(self._adopt_engine)
        threading.Thread(target=self._start_engine, name="music-engine",
                         daemon=True).start()
        # The EQ's live band display. Built lazily and only while somebody is
        # looking at it — see `set_analyser_enabled()`.
        self._analyser = None
        self._analyser_sync = None
        self._sources = {s.key: s for s in (LocalSource(), SpotifySource())}
        self._source_key = "local"

        self._queue: list[Track] = []
        self._index = -1
        self._current: Track | None = None

        self._volume = 60
        self._volume_cap = DEFAULT_VOLUME_CAP
        self._ducked = False
        self._duck_level = 20
        self._follow_mode = True
        self._repeat = False
        self._shuffle = False

        self._eq_preset = "Pit Default"
        self._eq_preamp = 0.0
        self._eq_gains = [0.0] * eq_module.N_BANDS

        self.apply_eq_preset(self._eq_preset, manual=False)
        self._engine.set_volume(self._effective_volume())

        self._timer = QTimer(self)
        self._timer.setInterval(_POLL_MS)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

        config.mode_changed.connect(self._on_mode_changed)

    # ── Engine status ─────────────────────────────────────────────────────

    @property
    def engine_available(self) -> bool:
        return getattr(self._engine, "available", False)

    @property
    def engine_note(self) -> str:
        return getattr(self._engine, "reason", "")

    @property
    def source(self):
        return self._sources[self._source_key]

    def sources(self) -> list:
        return list(self._sources.values())

    # ── Transport ─────────────────────────────────────────────────────────

    @property
    def current(self) -> Track | None:
        return self._current

    @property
    def playing(self) -> bool:
        return self._engine.is_playing()

    def play_track(self, track: Track) -> None:
        path = self.source.resolve(track)
        if path is None:
            self.error.emit(f"File is missing: {Path(track.path).name}")
            return
        if getattr(self._engine, "starting", False):
            self._pending = track              # plays the moment libVLC is up
            return
        if not self.engine_available:
            self.error.emit(self.engine_note)
            return
        self._current = track
        self._engine.play(path)
        self._engine.set_volume(self._effective_volume())
        self.now_playing_changed.emit(track)
        self.state_changed.emit()

    def play_queue_at(self, index: int) -> None:
        if not (0 <= index < len(self._queue)):
            return
        self._index = index
        self.play_track(self._queue[index])
        self.queue_changed.emit()

    def toggle_play(self) -> None:
        if self._current is None:
            if self._queue:
                self.play_queue_at(max(0, self._index))
            return
        if self._engine.is_playing():
            self._engine.pause()
        else:
            self._engine.resume()
        self.state_changed.emit()

    def stop(self) -> None:
        self._engine.stop()
        self._current = None
        self.now_playing_changed.emit(None)
        self.state_changed.emit()

    def next_track(self) -> None:
        if not self._queue:
            return
        if self._shuffle and len(self._queue) > 1:
            import random
            choices = [i for i in range(len(self._queue)) if i != self._index]
            self.play_queue_at(random.choice(choices))
            return
        nxt = self._index + 1
        if nxt >= len(self._queue):
            if not self._repeat:
                self.stop()
                return
            nxt = 0
        self.play_queue_at(nxt)

    def previous_track(self) -> None:
        if not self._queue:
            return
        # Standard behaviour: restart the track unless we are near its start.
        if self._engine.position() > 3.0:
            self._engine.seek(0)
            return
        self.play_queue_at(self._index - 1 if self._index > 0 else len(self._queue) - 1)

    def seek(self, seconds: float) -> None:
        self._engine.seek(seconds)
        self.state_changed.emit()

    def position(self) -> float:
        return self._engine.position()

    def duration(self) -> float:
        d = self._engine.duration()
        if d <= 0 and self._current is not None:
            return self._current.duration
        return d

    # ── Volume, cap and duck ──────────────────────────────────────────────

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def volume_cap(self) -> int:
        return self._volume_cap

    @property
    def ducked(self) -> bool:
        return self._ducked

    # ── The EQ's live band display ────────────────────────────────────────

    def analyser(self):
        """The band analyser, or None while the display is off."""
        return self._analyser

    def set_analyser_enabled(self, on: bool):
        """
        Turn the EQ's live band display on or off.

        **On costs a second decode of the same file and nothing else.** The
        player the pit is listening to is never reconfigured: libVLC's audio
        callbacks replace the output, so the analyser is fed by a separate,
        output-less decoder running alongside. If it fails to start there is
        simply no display — there is no path by which this stops the music.
        """
        if not on:
            self._analyser = None
            if self._analyser_sync is not None:
                self._analyser_sync.stop()
                self._analyser_sync = None
            setter = getattr(self._engine, "set_analyser", None)
            if setter:
                setter(None)
            return self._analyser

        if self._analyser is None:
            from app.music.analyser import BandAnalyser
            self._analyser = BandAnalyser()
        setter = getattr(self._engine, "set_analyser", None)
        if setter:
            setter(self._analyser)
            # Two decoders of one file drift apart by a couple of hundred
            # milliseconds. Invisible on a level meter, so this nudges rarely
            # rather than correcting constantly — every correction is a seek.
            self._analyser_sync = QTimer(self)
            # **Measured: the two decoders stay within ±200 ms on their own.**
            # An earlier reading of nearly a second turned out to be the two
            # players diverging as one reached the end of the file, not drift
            # — so this is a safety net for a genuine stall or a track change,
            # not a correction that has to keep up with anything. Checking
            # every second seeked four times in fourteen, and each seek is a
            # gap in the shadow's audio, which is a hole in the display.
            self._analyser_sync.setInterval(2000)
            self._analyser_sync.timeout.connect(self._resync_analyser)
            self._analyser_sync.start()
        return self._analyser

    def _resync_analyser(self):
        resync = getattr(self._engine, "resync_analyser", None)
        if resync:
            resync()

    def _effective_volume(self) -> int:
        base = min(self._volume, self._volume_cap)
        return int(base * self._duck_level / 100) if self._ducked else base

    def set_volume(self, pct: int) -> None:
        self._volume = max(0, min(100, int(pct)))
        self._engine.set_volume(self._effective_volume())
        self.state_changed.emit()

    def set_volume_cap(self, pct: int) -> None:
        self._volume_cap = max(0, min(100, int(pct)))
        self._engine.set_volume(self._effective_volume())
        self.state_changed.emit()

    def set_ducked(self, on: bool) -> None:
        """One tap for when a judge or a queuer walks up mid-song."""
        if on == self._ducked:
            return
        self._ducked = on
        self._engine.set_volume(self._effective_volume())
        self.state_changed.emit()

    def toggle_duck(self) -> None:
        self.set_ducked(not self._ducked)

    # ── Queue ─────────────────────────────────────────────────────────────

    @property
    def queue(self) -> list[Track]:
        return list(self._queue)

    @property
    def queue_index(self) -> int:
        return self._index

    def set_queue(self, tracks: list[Track], start: int = 0) -> None:
        self._queue = list(tracks)
        self._index = -1
        self.queue_changed.emit()
        if self._queue:
            self.play_queue_at(max(0, min(start, len(self._queue) - 1)))

    def enqueue(self, track: Track) -> None:
        self._queue.append(track)
        self.queue_changed.emit()

    def remove_from_queue(self, index: int) -> None:
        if not (0 <= index < len(self._queue)):
            return
        self._queue.pop(index)
        if index < self._index:
            self._index -= 1
        elif index == self._index:
            self._index = min(self._index, len(self._queue) - 1)
        self.queue_changed.emit()

    def clear_queue(self) -> None:
        self._queue.clear()
        self._index = -1
        self.queue_changed.emit()

    @property
    def repeat(self) -> bool:
        return self._repeat

    def set_repeat(self, on: bool) -> None:
        self._repeat = on
        self.state_changed.emit()

    @property
    def shuffle(self) -> bool:
        return self._shuffle

    def set_shuffle(self, on: bool) -> None:
        self._shuffle = on
        self.state_changed.emit()

    # ── Library ───────────────────────────────────────────────────────────

    def tracks(self, search: str = "") -> list[Track]:
        return self.source.tracks(search=search)

    def team_delete(self, track_id: int) -> None:
        """Admin only (the panel hides the button while locked)."""
        library.team_delete(track_id)
        self.library_changed.emit()

    def scan_folder(self, folder: Path) -> tuple[int, int]:
        found, added = library.scan(Path(folder))
        self.library_changed.emit()
        return found, added

    # ── Equaliser ─────────────────────────────────────────────────────────

    @property
    def eq_preset(self) -> str:
        return self._eq_preset

    @property
    def eq_gains(self) -> list[float]:
        return list(self._eq_gains)

    @property
    def eq_preamp(self) -> float:
        return self._eq_preamp

    @property
    def follow_mode(self) -> bool:
        return self._follow_mode

    def set_follow_mode(self, on: bool) -> None:
        self._follow_mode = on
        if on:
            self.apply_eq_preset(
                eq_module.MODE_PRESETS.get(config.mode, "Pit Default"), manual=False
            )
        self.state_changed.emit()

    def apply_eq_preset(self, name: str, *, manual: bool = True) -> None:
        preset = eq_module.get_preset(name)
        if preset is None:
            return
        if manual:
            self._follow_mode = False
        self._eq_preset = preset.name
        self._eq_preamp = preset.preamp
        self._eq_gains = preset.clamped()
        self._push_eq()
        self.eq_changed.emit()

    def set_band(self, index: int, gain: float) -> None:
        if not (0 <= index < eq_module.N_BANDS):
            return
        self._eq_gains[index] = max(eq_module.GAIN_MIN,
                                    min(eq_module.GAIN_MAX, float(gain)))
        self._push_eq()
        self.eq_changed.emit()

    def set_preamp(self, value: float) -> None:
        self._eq_preamp = max(eq_module.GAIN_MIN,
                              min(eq_module.GAIN_MAX, float(value)))
        self._push_eq()
        self.eq_changed.emit()

    def save_eq_as(self, name: str) -> str:
        """Save the live curve; an existing saved preset of that name is overwritten."""
        self._eq_preset = eq_module.save_preset(
            eq_module.EQPreset(name, self._eq_preamp, list(self._eq_gains))
        )
        self.eq_changed.emit()
        return self._eq_preset

    def delete_eq_preset(self, name: str) -> bool:
        """Remove a saved preset. Built-ins can't be. The live curve keeps playing."""
        if not eq_module.delete_preset(name):
            return False
        if self._eq_preset == name:
            self._eq_preset = ""
        self.eq_changed.emit()
        return True

    def _push_eq(self) -> bool:
        return self._engine.set_equalizer(self._eq_preamp, self._eq_gains)

    # ── Polling ───────────────────────────────────────────────────────────

    def _poll(self) -> None:
        if self._current is not None and self._engine.finished():
            self.next_track()
        elif self._current is not None:
            self.state_changed.emit()

    # ── App integration ───────────────────────────────────────────────────

    def _on_mode_changed(self, mode: str) -> None:
        """Judges mode ducks the pit automatically — nobody has to remember."""
        self.set_ducked(mode == "judges")
        if self._follow_mode:
            self.apply_eq_preset(eq_module.MODE_PRESETS.get(mode, "Pit Default"),
                                 manual=False)

    def shutdown(self) -> None:
        self._closed = True
        self._timer.stop()
        self._engine.release()

    # ── the engine's start, off the GUI thread ────────────────────────────

    def _start_engine(self) -> None:
        engine = make_engine()                 # never raises: NullEngine on failure
        self._engine_made.emit(engine)

    def _adopt_engine(self, engine) -> None:
        """On the GUI thread: put the started engine in and give it everything
        the stand-in was told (volume, EQ, the band display, a pressed play)."""
        if self._closed:
            engine.release()
            self._ready.set()
            return
        self._engine = engine
        self._engine.set_volume(self._effective_volume())
        self._push_eq()
        if self._analyser is not None:
            setter = getattr(self._engine, "set_analyser", None)
            if setter:
                setter(self._analyser)
        self._ready.set()
        self.engine_changed.emit()
        pending, self._pending = self._pending, None
        if pending is not None:
            self.play_track(pending)
        self.state_changed.emit()

    def wait_ready(self, timeout: float = 30.0) -> bool:
        """For checks and tools: block until libVLC has started (or failed).
        The GUI thread must also process events for the swap to land."""
        from PyQt6.QtCore import QCoreApplication, QEventLoop
        import time
        end = time.monotonic() + timeout
        while not self._ready.is_set() and time.monotonic() < end:
            app = QCoreApplication.instance()
            if app is not None:
                app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
            else:
                time.sleep(0.05)
        return self._ready.is_set()


music: _MusicService = LazyProxy("music", "init_music")  # type: ignore[assignment]


def init_music() -> _MusicService:
    """Call once in main(), after init_config() and init_db()."""
    real = _MusicService()
    music._install(real)
    return real
