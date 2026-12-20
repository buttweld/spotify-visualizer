from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from visualizer.settings import write_text


class AtomicWriteTests(unittest.TestCase):
    def test_failed_publication_preserves_previous_file_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'token.json'
            write_text(path, 'old')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with patch('visualizer.settings.os.replace', side_effect=OSError('disk error')):
                with self.assertRaises(OSError):
                    write_text(path, 'new')
            self.assertEqual(path.read_text(), 'old')
            self.assertEqual(list(path.parent.iterdir()), [path])
