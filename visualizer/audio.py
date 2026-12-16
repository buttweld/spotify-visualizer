"""PCM transport helpers for a continuously available shared HDMI audio sink."""
import os
import select
import time


def read_live_pcm(fd, pending, size, stop, channels):
    """Drain Spotify without starving other audio sources when it is silent."""
    deadline = time.monotonic() + .005
    while len(pending) < size and not stop.is_set():
        try:
            data = os.read(fd, size - len(pending))
        except BlockingIOError:
            data = b""
        if data:
            pending.extend(data)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        select.select([fd], [], [], remaining)
    alignment = channels * 2
    count = min(size, len(pending)) // alignment * alignment
    pcm = bytes(pending[:count])
    del pending[:count]
    return pcm + bytes(size - count)


class PCMInput:
    """File-like Spotify FIFO reader that supplies silence between connections.

    The read/write descriptor avoids repeated EOF wakeups without a Spotify
    writer. The existing ALSA sink paces the returned PCM, including silence.
    """
    def __init__(self, path, stop, channels):
        self.path, self.stop, self.channels = path, stop, channels
        self._fd = None
        self._pending = bytearray()

    def __enter__(self):
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        return self

    def read(self, size):
        return read_live_pcm(self._fd, self._pending, size, self.stop, self.channels)

    def __exit__(self, *_):
        os.close(self._fd)
        self._fd = None
        self._pending.clear()


def write_pcm(sink, pcm, stop, enabled=None):
    """Forward a complete PCM chunk, handling partial pipe writes."""
    outgoing = memoryview(pcm)
    while outgoing and not stop.is_set():
        if enabled is not None and not enabled.is_set():
            return False
        try:
            written = sink.write(outgoing)
        except BlockingIOError:
            written = None
        if written is None and enabled is not None:
            select.select([], [sink.fileno()], [], .02)
            continue
        if not written:
            raise BrokenPipeError("HDMI audio pipe closed")
        outgoing = outgoing[written:]
    return not outgoing
