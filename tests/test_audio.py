import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from visualizer.audio import PCMInput, read_live_pcm, write_pcm


class PCMTransportTests(unittest.TestCase):
    def test_fifo_silence_and_partial_samples(self):
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        stop = threading.Event()
        pending = bytearray()
        try:
            self.assertEqual(read_live_pcm(read_fd, pending, 8, stop, 2), bytes(8))
            os.write(write_fd, b'\x11' * 6)
            self.assertEqual(read_live_pcm(read_fd, pending, 8, stop, 2), b'\x11' * 4 + bytes(4))
            os.write(write_fd, b'\x22' * 2)
            self.assertEqual(read_live_pcm(read_fd, pending, 8, stop, 2), b'\x11' * 2 + b'\x22' * 2 + bytes(4))
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_file_interface_survives_writer_disconnect_and_closes_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, 'audio.pcm')
            os.mkfifo(path)
            reader = PCMInput(path, threading.Event(), 2)
            with self.assertRaisesRegex(ValueError, 'render failed'):
                with reader as fifo:
                    fd = fifo._fd
                    self.assertEqual(fifo.read(8), bytes(8))
                    with open(path, 'wb', buffering=0) as writer:
                        writer.write(b'\x11' * 8)
                    self.assertEqual(fifo.read(8), b'\x11' * 8)
                    self.assertEqual(fifo.read(8), bytes(8))
                    raise ValueError('render failed')
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_partial_writes_forward_every_byte_and_closed_sink_raises(self):
        output = bytearray()
        sink = Mock()
        def write(data):
            count = min(3, len(data))
            output.extend(data[:count])
            return count
        sink.write.side_effect = write
        write_pcm(sink, b'0123456789', threading.Event())
        self.assertEqual(output, b'0123456789')
        sink.write.side_effect = None
        sink.write.return_value = 0
        with self.assertRaises(BrokenPipeError):
            write_pcm(sink, b'audio', threading.Event())


if __name__ == '__main__':
    unittest.main()
