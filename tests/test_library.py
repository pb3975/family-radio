import contextlib
import hashlib
import importlib.util
import io
import json
import os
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

    def tone(self, name, frequency=440):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'sine=frequency={frequency}:duration=0.1', str(path)],
                       check=True, capture_output=True, timeout=30)
        return path

    def imported(self):
        status, output, errors = self.run_import()
        self.assertEqual((status, errors), (0, ''))
        songs = library.load(self.destination / 'manifest.json')['songs']
        for song in songs:
            self.assertEqual(hashlib.sha256((self.destination / song['path']).read_bytes()).hexdigest(), song['source_sha256'])
        return songs, json.loads(output)['errors']

    def test_each_failed_import_names_its_own_cause(self):
        self.assert_refused(self.run_import(self.source / 'missing'), 'missing')
        (self.source / 'Synthetic album').mkdir()
        self.assert_refused(self.run_import(), 'No MP3 or WAV files', 'or its subfolders')
        (self.source / 'Synthetic album/broken.mp3').write_bytes(b'synthetic, not audio')
        self.assert_refused(self.run_import(), 'Synthetic album/broken.mp3', 'could not decode')
        with mock.patch.object(library.shutil, 'which', return_value=None):
            self.assert_refused(self.run_import(), 'FFmpeg is not installed')

    def test_limits_count_subfolders_and_are_checked_before_any_copy(self):
        self.tone('one.wav')
        self.tone('Synthetic album/two.wav')
        with mock.patch.object(library, 'LIMIT', 1):
            self.assert_refused(self.run_import(), '2 songs', 'up to 1')
            self.tone('Synthetic album/Disc 2/three.wav')
            with mock.patch.object(library, 'probe_song', side_effect=AssertionError('limit comes first')):
                self.assert_refused(self.run_import(), '3 MP3 and WAV files', 'up to 2')

    def test_good_songs_are_imported_when_another_file_is_broken(self):
        self.tone('good.wav')
        for name in ('broken.mp3', 'Synthetic album/broken.mp3'):
            (self.source / name).parent.mkdir(exist_ok=True)
            (self.source / name).write_bytes(b'synthetic, not audio')
        songs, errors = self.imported()
        self.assertEqual(errors, [dict(source_filename=name, error='FFmpeg could not decode this file')
                                  for name in ('broken.mp3', 'Synthetic album/broken.mp3')])
        self.assertEqual([s['title'] for s in songs], ['good'])

    def test_same_name_in_two_albums_stays_two_songs(self):
        self.tone('Album A/01 Intro.mp3', 440)
        self.tone('Album A/01 Intro.wav', 440)
        self.tone('Album B/01 Intro.mp3', 660)
        copy = self.source / 'Album C/01 Intro.mp3'
        copy.parent.mkdir()
        copy.write_bytes((self.source / 'Album B/01 Intro.mp3').read_bytes())
        self.tone('Album D/01 Intro.wav', 880)
        songs, errors = self.imported()
        self.assertEqual(errors, [])
        self.assertEqual([s['source_filename'] for s in songs],
                         ['Album A/01 Intro.mp3', 'Album B/01 Intro.mp3', 'Album C/01 Intro.mp3', 'Album D/01 Intro.wav'])
        self.assertEqual(len({s['id'] for s in songs}), 4)
        self.assertEqual(len({s['path'] for s in songs}), 4)
        self.assertEqual({s['title'] for s in songs}, {'01 Intro'})

    def test_a_file_with_the_same_name_and_format_is_reported(self):
        self.tone('Album/song.MP3')
        self.tone('Album/song.mp3', 660)
        self.tone('Album/song.wav')
        songs, errors = self.imported()
        self.assertEqual([s['source_filename'] for s in songs], ['Album/song.MP3'])
        self.assertEqual(errors, [dict(source_filename='Album/song.mp3', error='song.MP3 has the same name and format')])

    def test_top_level_songs_keep_identity_and_order_when_albums_are_added(self):
        for name in ('beta.wav', 'Alpha.mp3', 'alpha.wav', 'Gamma.mp3', 'Gamma.wav'):
            self.tone(name)
        flat, _ = self.imported()
        # The published identity: file name, zero byte, audio digest. Saved selections and covers depend on it.
        self.assertEqual([s['id'] for s in flat], [hashlib.sha256(name.encode() + b'\0' + hashlib.sha256(
            (self.source / name).read_bytes()).digest()).hexdigest() for name in ('Alpha.mp3', 'alpha.wav', 'beta.wav', 'Gamma.mp3')])
        for name in ('b album/2.wav', 'b album/Disc 1/1.wav', 'A album/3.wav'):
            self.tone(name)
        songs, _ = self.imported()
        self.assertEqual(songs[:4], flat)
        self.assertEqual([s['source_filename'] for s in songs[4:]], ['A album/3.wav', 'b album/2.wav', 'b album/Disc 1/1.wav'])
        self.assertEqual(self.imported()[0], songs)

    def test_links_cannot_leave_the_source_or_loop(self):
        real = self.tone('Album/real.wav')
        outside = self.source.parent / 'outside'
        outside.mkdir()
        (outside / 'private.wav').write_bytes(real.read_bytes())
        (self.source / 'inside link.wav').symlink_to(real)
        (self.source / 'outside link.wav').symlink_to(outside / 'private.wav')
        (self.source / 'missing link.wav').symlink_to(self.source / 'gone.wav')
        (self.source / 'self link.wav').symlink_to(self.source / 'self link.wav')
        (self.source / 'Linked').symlink_to(outside)
        (self.source / 'Album/Loop').symlink_to(self.source)
        songs, errors = self.imported()
        self.assertEqual([s['source_filename'] for s in songs], ['inside link.wav', 'Album/real.wav'])
        self.assertEqual({e['source_filename'] for e in errors}, {'outside link.wav', 'missing link.wav', 'self link.wav',
                                                                 'Linked', 'Album/Loop'})

    def test_hidden_system_and_library_folders_are_skipped(self):
        self.tone('song.wav')
        for name in ('.hidden/a.wav', '__MACOSX/b.wav', 'Album/@eaDir/c.wav'):
            self.tone(name)
        (self.source / 'Album/._song.mp3').write_bytes(b'synthetic attributes')
        self.destination = self.source / 'Library'
        for _ in range(2):
            songs, errors = self.imported()
            self.assertEqual(([s['source_filename'] for s in songs], errors), (['song.wav'], []))
        self.destination = self.source
        status, _, errors = self.run_import()
        self.assertEqual(status, 2)
        self.assertIn('must be different', errors)
        self.assertFalse((self.source / 'manifest.json').exists())

    @unittest.skipIf(os.geteuid() == 0, 'root can read every folder')
    def test_unreadable_folders_and_undecodable_names_are_reported(self):
        song = self.tone('song.wav')
        odd = os.fsdecode(b'caf\xe9')
        for name, mode in ((odd, 0o700), ('Listed only', 0o400), ('Locked', 0)):
            folder = self.source / name
            folder.mkdir()
            (folder / 'a.wav').write_bytes(song.read_bytes())
            folder.chmod(mode)
            self.addCleanup(folder.chmod, 0o700)
        songs, errors = self.imported()
        self.assertEqual([s['source_filename'] for s in songs], ['song.wav'])
        self.assertEqual([e['source_filename'] for e in errors], ['caf\\udce9/a.wav', 'Listed only/a.wav', 'Locked'])
