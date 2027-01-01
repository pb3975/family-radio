import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('library', Path(__file__).resolve().parents[1] / 'host/library.py')
library = importlib.util.module_from_spec(spec)
spec.loader.exec_module(library)


class LibraryTests(unittest.TestCase):
    def test_atomic_replace(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            library.atomic(path, b'first')
            library.atomic(path, b'second')
            self.assertEqual(path.read_bytes(), b'second')
            self.assertEqual(list(Path(root).iterdir()), [path])

    def test_reject_traversal(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'manifest.json'
            library.atomic(path, b'{"version":1,"songs":[{"id":"a","path":"../outside"}]}')
            with self.assertRaises(ValueError):
                library.load(path)

    def test_optional_artist_override_validation_preserves_existing_manifest(self):
        song=dict(id='a'*64,path='a.wav',title='Synthetic',duration=1,source_filename='a.wav',source_sha256='b'*64,metadata={'artist':'Other'})
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'manifest.json'
            for artist in ('Demo Artist',None,'','x'*4097):
                data=dict(version=1,songs=[dict(song,artist=artist)])
                path.write_text(json.dumps(data))
                if artist=='Demo Artist':self.assertEqual(library.load(path)['songs'][0]['artist'],'Demo Artist')
                else:
                    with self.assertRaises(ValueError):library.load(path)
            path.write_text(json.dumps(dict(version=1,songs=[song])))
            self.assertEqual(library.load(path)['songs'][0]['metadata']['artist'],'Other')

    def test_library_size_boundary_accepts_1000_and_rejects_empty_or_1001(self):
        song=dict(title='Synthetic',duration=1,source_filename='synthetic.wav',source_sha256='b'*64,metadata={})
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'manifest.json'
            for count in (0,1000,1001):
                songs=[dict(song,id=f'{i:064x}',path=f'{i}.wav') for i in range(count)]
                path.write_text(json.dumps(dict(version=1,songs=songs)))
                if count==1000:self.assertEqual(len(library.load(path)['songs']),1000)
                else:
                    with self.assertRaises(ValueError):library.load(path)


class ImportCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / 'music'
        self.destination = Path(temp.name) / 'library'
        self.source.mkdir()

    def run_import(self, source=None):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = library.main([str(source or self.source), '--destination', str(self.destination)])
        return status, output.getvalue(), errors.getvalue()

    def assert_refused(self, result, *reasons):
        status, output, errors = result
        self.assertEqual((status, output), (2, ''))
        self.assertEqual(len(errors.splitlines()), 1, errors)
        for reason in reasons:
            self.assertIn(reason, errors)
        self.assertFalse(self.destination.exists())

    def tone(self, name):
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=0.1', str(self.source / name)],
                       check=True, capture_output=True, timeout=30)

    def test_each_failed_import_names_its_own_cause(self):
        self.assert_refused(self.run_import(self.source / 'missing'), 'missing')
        (self.source / 'Synthetic album').mkdir()
        (self.source / 'Synthetic album/nested.mp3').write_bytes(b'synthetic')
        self.assert_refused(self.run_import(), 'No MP3 or WAV files', 'subfolders')
        (self.source / 'broken.mp3').write_bytes(b'synthetic, not audio')
        self.assert_refused(self.run_import(), 'broken.mp3', 'could not decode')
        with mock.patch.object(library.shutil, 'which', return_value=None):
            self.assert_refused(self.run_import(), 'FFmpeg is not installed')

    def test_too_many_songs_are_refused_before_any_copy(self):
        self.tone('one.wav')
        self.tone('two.wav')
        with mock.patch.object(library, 'LIMIT', 1):
            self.assert_refused(self.run_import(), '2 songs', 'up to 1')

    def test_good_songs_are_imported_when_another_file_is_broken(self):
        self.tone('good.wav')
        (self.source / 'broken.mp3').write_bytes(b'synthetic, not audio')
        status, output, errors = self.run_import()
        self.assertEqual((status, errors), (0, ''))
        self.assertEqual(json.loads(output)['errors'],
                         [dict(source_filename='broken.mp3', error='FFmpeg could not decode this file')])
        self.assertEqual([s['title'] for s in library.load(self.destination / 'manifest.json')['songs']], ['good'])
