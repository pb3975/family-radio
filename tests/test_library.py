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

from host import dashboard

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


class ReimportTests(unittest.TestCase):
    """Import, change the library through the dashboard, then import again. All audio is synthetic."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'music'
        self.app = dashboard.Dashboard(self.root / 'data')
        for index, name in enumerate(('A/1.wav', 'A/2.wav', 'B/1.wav')):
            self.tone(name, 300 + index * 50)
        self.run_import()

    def tone(self, name, frequency=440):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'sine=frequency={frequency}:duration=0.1',
                        '-metadata', 'title=File ' + name, '-metadata', 'artist=File artist', str(path)],
                       check=True, capture_output=True, timeout=30)
        return path

    def run_import(self, **options):
        return library.import_library(self.source, self.app.library_path.parent, **options)

    def songs(self):
        return library.load(self.app.library_path)['songs']

    def names(self):
        return [song['source_filename'] for song in self.songs()]

    def change(self, action, name, **fields):
        identity = next(song['id'] for song in self.songs() if song['source_filename'] == name)
        self.app.change_library(dict(action=action, id=identity, revision=self.app.read_library()[1], **fields))

    def upload(self, path, name):
        self.app.upload_audio(path, name, self.app.read_library()[1])

    def test_dashboard_changes_survive_an_import_of_the_same_folder(self):
        self.upload(self.tone('../upload.wav', 900), 'upload.wav')
        self.change('edit', 'A/1.wav', title='Edited title', artist='Edited artist')
        self.change('edit', 'A/2.wav', title='File A/2.wav', artist='')
        self.change('move', 'B/1.wav', direction=-1)
        cover = self.root / 'cover.png'
        cover.write_bytes(dashboard.png(2, 2, b'\x40\x80\xc0' * 4))
        self.app.upload_cover(cover, self.songs()[0]['id'], self.app.read_library()[1])
        before = self.app.library_path.read_bytes()
        for _ in range(2):
            report = self.run_import()
            self.assertEqual(self.app.library_path.read_bytes(), before)
            self.assertEqual((report['songs'], report['no_longer_in_folder'], report['removed_in_dashboard']), (4, [], []))
        self.assertEqual([(s['source_filename'], s['title'], library.tagged_artist(s)) for s in self.songs()],
                         [('A/1.wav', 'Edited title', 'Edited artist'), ('B/1.wav', 'File B/1.wav', 'File artist'),
                          ('A/2.wav', 'File A/2.wav', ''), ('upload.wav', 'File ../upload.wav', 'File artist')])
        self.assertIsNotNone(self.app.state()['library']['songs'][0]['cover'])

    def test_removed_song_stays_out_until_it_is_added_again(self):
        top = self.tone('top.wav', 800)
        self.run_import()
        self.change('remove', 'top.wav')
        self.change('remove', 'A/2.wav')
        for _ in range(2):
            self.assertEqual(self.run_import()['removed_in_dashboard'], ['top.wav', 'A/2.wav'])
            self.assertEqual(self.names(), ['A/1.wav', 'B/1.wav'])
        self.upload(top, 'top.wav')
        self.assertEqual(self.run_import()['removed_in_dashboard'], ['A/2.wav'])
        self.assertEqual(self.names(), ['A/1.wav', 'B/1.wav', 'top.wav'])

    def test_removal_without_a_record_from_an_earlier_version_comes_back_once(self):
        self.change('remove', 'A/2.wav')
        manifest = json.loads(self.app.library_path.read_text())
        del manifest['removed']
        library.atomic(self.app.library_path, json.dumps(manifest).encode())
        self.run_import()
        self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'B/1.wav'])
        self.change('remove', 'A/2.wav')
        self.run_import()
        self.assertEqual(self.names(), ['A/1.wav', 'B/1.wav'])

    def test_new_files_join_their_album_and_the_chosen_order_stays(self):
        for _ in range(2):
            self.change('move', 'B/1.wav', direction=-1)
        for name in ('A/3.wav', 'B/2.wav', '0/first.wav'):
            self.tone(name, 700)
        self.assertEqual(self.run_import()['songs'], 6)
        self.assertEqual(self.names(), ['0/first.wav', 'B/1.wav', 'B/2.wav', 'A/1.wav', 'A/2.wav', 'A/3.wav'])

    def test_deleted_renamed_and_changed_files_follow_the_folder_and_are_reported(self):
        for name in ('A/1.wav', 'A/2.wav', 'B/1.wav'):
            self.change('edit', name, title='Edited ' + name, artist='')
        (self.source / 'A/1.wav').unlink()
        (self.source / 'A/2.wav').rename(self.source / 'A/two.wav')
        self.tone('B/1.wav', 999)
        self.assertEqual(self.run_import()['no_longer_in_folder'], ['A/1.wav', 'A/2.wav', 'B/1.wav'])
        self.assertEqual([(s['source_filename'], s['title']) for s in self.songs()],
                         [('A/two.wav', 'File A/2.wav'), ('B/1.wav', 'File B/1.wav')])

    @unittest.skipIf(os.geteuid() == 0, 'root can read every folder')
    def test_songs_whose_files_cannot_be_read_stay(self):
        self.change('edit', 'A/1.wav', title='Edited title', artist='')
        self.change('edit', 'B/1.wav', title='Edited damaged', artist='')
        before = self.songs()
        (self.source / 'B/1.wav').write_bytes(b'synthetic damage')
        self.tone('good.wav')
        (self.source / 'A').chmod(0)
        self.addCleanup((self.source / 'A').chmod, 0o700)
        report = self.run_import()
        self.assertEqual(report['no_longer_in_folder'], [])
        self.assertEqual([e['source_filename'] for e in report['errors']], ['B/1.wav', 'A'])
        self.assertEqual(self.songs()[1:], before)

    def add_both_formats(self):
        """A/song.mp3 and A/song.wav are one song. The first import takes the MP3."""
        self.tone('A/song.mp3', 800)
        self.tone('A/song.wav', 800)
        self.run_import()
        self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'A/song.mp3', 'B/1.wav'])

    def test_unreadable_mp3_keeps_its_song_without_adding_the_wav(self):
        self.add_both_formats()
        self.change('edit', 'A/song.mp3', title='Edited title', artist='')
        before = self.songs()
        (self.source / 'A/song.mp3').write_bytes(b'synthetic damage')
        with mock.patch.object(library, 'LIMIT', 4):
            report = self.run_import()
        self.assertEqual([e['source_filename'] for e in report['errors']], ['A/song.mp3'])
        self.assertEqual(self.songs(), before)

    def test_song_continues_with_the_other_format_when_its_file_is_deleted(self):
        self.add_both_formats()
        self.change('edit', 'A/song.mp3', title='Edited title', artist='')
        self.change('move', 'A/song.mp3', direction=-1)
        (self.source / 'A/song.mp3').unlink()
        self.assertEqual(self.run_import()['no_longer_in_folder'], [])
        self.assertEqual(self.names(), ['A/1.wav', 'A/song.wav', 'A/2.wav', 'B/1.wav'])
        song = self.songs()[1]
        self.assertEqual((song['title'], library.tagged_artist(song)), ('Edited title', ''))
        audio = (self.app.library_path.parent / song['path']).read_bytes()
        self.assertEqual(audio, (self.source / 'A/song.wav').read_bytes())
        before = self.songs()
        self.run_import()
        self.assertEqual(self.songs(), before)

    def test_deleted_mp3_does_not_repeat_a_wav_that_is_already_saved(self):
        self.tone('song.mp3', 800)
        wav = self.tone('song.wav', 800)
        self.run_import()
        self.upload(wav, 'song.wav')
        (self.source / 'song.mp3').unlink()
        self.assertEqual(self.run_import()['no_longer_in_folder'], ['song.mp3'])
        self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'B/1.wav', 'song.wav'])

    def test_removed_song_does_not_return_in_the_other_format(self):
        self.add_both_formats()
        self.change('remove', 'A/song.mp3')
        mp3 = self.source / 'A/song.mp3'
        for prepare in (lambda: None, lambda: mp3.write_bytes(b'synthetic damage'), mp3.unlink):
            prepare()
            self.assertEqual(len(self.run_import()['removed_in_dashboard']), 1)
            self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'B/1.wav'])

    def test_removed_song_with_a_mixed_case_extension_does_not_return_as_wav(self):
        mp3 = self.tone('A/song.Mp3', 800)
        self.tone('A/song.wav', 800)
        self.run_import()
        self.change('remove', 'A/song.Mp3')
        mp3.unlink()
        self.assertEqual(self.run_import()['removed_in_dashboard'], ['A/song.wav'])
        self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'B/1.wav'])

    def test_mp3_added_beside_a_removed_wav_stays_out(self):
        self.change('remove', 'A/1.wav')
        self.tone('A/1.mp3', 800)
        self.assertEqual(self.run_import()['removed_in_dashboard'], ['A/1.mp3'])
        self.assertEqual(self.names(), ['A/2.wav', 'B/1.wav'])

    def test_mp3_added_beside_a_saved_wav_does_not_replace_or_repeat_it(self):
        self.change('edit', 'A/1.wav', title='Edited title', artist='')
        before = self.songs()
        self.tone('A/1.mp3', 800)
        for _ in range(2):
            self.assertEqual(self.run_import()['no_longer_in_folder'], [])
            self.assertEqual(self.songs(), before)
        self.run_import(replace=True)
        self.assertEqual(self.names(), ['A/1.mp3', 'A/2.wav', 'B/1.wav'])

    def test_dashboard_change_made_during_an_import_is_kept(self):
        self.tone('C/1.wav', 800)
        copy_audio = library.copy_audio

        def copy_while_editing(source, target):
            if Path(source).match('C/1.wav'):
                self.change('edit', 'A/1.wav', title='Edited meanwhile', artist='')
            copy_audio(source, target)
        with mock.patch.object(library, 'copy_audio', copy_while_editing):
            self.run_import()
        self.assertEqual(self.songs()[0]['title'], 'Edited meanwhile')
        self.assertEqual(self.names()[-1], 'C/1.wav')

    def test_limit_includes_dashboard_songs_and_leaves_the_library_unchanged(self):
        self.upload(self.tone('../upload.wav', 900), 'upload.wav')
        self.tone('C/1.wav', 800)
        before = self.app.library_path.read_bytes()
        files = sorted(self.app.library_path.parent.iterdir())
        with mock.patch.object(library, 'LIMIT', 4):
            with self.assertRaisesRegex(ValueError, '5 songs.*up to 4'):
                self.run_import()
        self.assertEqual(self.app.library_path.read_bytes(), before)
        self.assertEqual(sorted(self.app.library_path.parent.iterdir()), files)

    def test_replace_takes_everything_from_the_files(self):
        fresh = self.app.library_path.read_bytes()
        self.upload(self.tone('../upload.wav', 900), 'upload.wav')
        self.change('edit', 'A/1.wav', title='Edited title', artist='')
        self.change('remove', 'B/1.wav')
        self.run_import(replace=True)
        self.assertEqual(self.app.library_path.read_bytes(), fresh)

    def test_unreadable_library_is_left_alone_unless_replaced(self):
        for damage in (b'{', b'{"version":1,"songs":[]}', self.app.library_path.read_bytes()[:-3] + b',"removed":["x"]}'):
            library.atomic(self.app.library_path, damage)
            with self.assertRaisesRegex(ValueError, 'left unchanged.*--replace'):
                self.run_import()
            self.assertEqual(self.app.library_path.read_bytes(), damage)
        errors = io.StringIO()
        command = [str(self.source), '--destination', str(self.app.library_path.parent)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            self.assertEqual(library.main(command), 2)
            self.assertEqual(library.main([*command, '--replace']), 0)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertEqual(self.names(), ['A/1.wav', 'A/2.wav', 'B/1.wav'])

    def test_folder_with_only_removed_songs_is_refused(self):
        self.upload(self.tone('../upload.wav', 900), 'upload.wav')
        for name in self.names()[:3]:
            self.change('remove', name)
        self.assertEqual(self.run_import()['songs'], 1)
        manifest = json.loads(self.app.library_path.read_text())
        other = self.source / 'B/1.wav'
        manifest['songs'] = [dict(manifest['songs'][0], source_path=str(other))]
        library.atomic(self.app.library_path, json.dumps(manifest).encode())
        with self.assertRaisesRegex(ValueError, 'removed in the dashboard'):
            self.run_import()
