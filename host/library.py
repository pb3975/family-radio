#!/usr/bin/env python3
"""Validate and import a private local audio library. Originals remain untouched."""
import argparse
import functools
import hashlib
import itertools
import json
import os
import math
import re
from pathlib import Path
import subprocess
import shutil
import stat
import sys
import tempfile

LIMIT = 1000
# Folders that macOS, Windows, Linux and Synology create beside the user's own files.
SYSTEM_FOLDERS = {'__macosx', '$recycle.bin', 'system volume information', 'lost+found', '@eadir'}


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def load(path):
    path = Path(path)
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('manifest too large')
    return checked_manifest(json.loads(path.read_text()), path.resolve().parent)


def checked_manifest(value, root):
    root = Path(root).resolve()
    if not isinstance(value, dict) or value.get('version') != 1 or not isinstance(value.get('songs'), list) or not 1 <= len(value['songs']) <= LIMIT:
        raise ValueError('invalid library version or size')
    ids, paths = set(), set()
    for song in value['songs']:
        if not isinstance(song, dict):
            raise ValueError('invalid song')
        name = song.get('path')
        identity = song.get('id')
        if not isinstance(name, str) or Path(name).name != name or name in ('.', '..') or (root / name).resolve().parent != root or Path(name).suffix.lower() not in ('.mp3', '.wav'):
            raise ValueError('invalid song path')
        if not isinstance(identity, str) or not re.fullmatch('[0-9a-f]{64}', identity) or identity in ids or name in paths:
            raise ValueError('duplicate or invalid identity')
        if not isinstance(song.get('title'), str) or not song['title'].strip() or len(song['title']) > 4096:
            raise ValueError('invalid title')
        if 'artist' in song and (not isinstance(song['artist'], str) or not song['artist'].strip() or len(song['artist']) > 4096):
            raise ValueError('invalid artist')
        duration = song.get('duration')
        if type(duration) not in (float, int) or not math.isfinite(duration) or not 0 < duration <= 604800:
            raise ValueError('invalid duration')
        if not isinstance(song.get('source_filename'), str) or not isinstance(song.get('source_sha256'), str) or not re.fullmatch('[0-9a-f]{64}', song['source_sha256']) or not isinstance(song.get('metadata'), dict):
            raise ValueError('invalid source metadata')
        ids.add(identity)
        paths.add(name)
    removed = value.get('removed', [])
    if not isinstance(removed, list) or not all(isinstance(i, str) and re.fullmatch('[0-9a-f]{64}', i) for i in removed):
        raise ValueError('invalid removed songs')
    return value


def tagged_artist(song):
    """The explicit artist, else the first artist tag; empty when none is present."""
    if isinstance(song.get('artist'), str) and song['artist'].strip():
        return song['artist'].strip()
    for metadata in [song.get('metadata', {}), *song.get('stream_metadata', [])]:
        if isinstance(metadata, dict):
            for key, value in metadata.items():
                if isinstance(key, str) and key.casefold() == 'artist' and isinstance(value, str) and value.strip():
                    return value.strip()
    return ''


def song_identity(source_filename, digest):
    return hashlib.sha256(source_filename.encode() + b'\0' + bytes.fromhex(digest)).hexdigest()


def probe_song(path, filename=None, folder=''):
    """Full decode and probe shared by the importer and HTTP uploads.

    The identity covers the folder inside the source, so equal files in two albums stay two songs.
    A file without a folder keeps the identity that earlier imports and uploads gave it.
    """
    path = Path(path)
    filename = filename or path.name
    if Path(filename).name != filename or Path(filename).suffix.lower() not in ('.mp3', '.wav'):
        raise ValueError('expected an MP3 or WAV filename')
    subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-protocol_whitelist', 'file,pipe',
                    '-f', Path(filename).suffix.lower()[1:], '-i', str(path), '-map', '0:a', '-f', 'null', '-'],
                   check=True, capture_output=True, timeout=1800)
    probe = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                     '-f', Path(filename).suffix.lower()[1:], '-show_format', '-show_streams', '-of', 'json', str(path)],
                    check=True, capture_output=True, timeout=30).stdout)
    streams = [stream.get('tags', {}) for stream in probe.get('streams', []) if stream.get('codec_type') == 'audio']
    if not streams:
        raise ValueError('file has no audio stream')
    with path.open('rb') as audio:
        digest = hashlib.file_digest(audio, 'sha256').hexdigest()
    source_filename = (Path(folder) / filename).as_posix()
    identity = song_identity(source_filename, digest)
    tags = probe['format'].get('tags', {})
    tags_lower = {k.lower(): v for k, v in tags.items()}
    song = dict(id=identity, path=identity + Path(filename).suffix.lower(), source_filename=source_filename,
                source_path=str(path.resolve()), source_sha256=digest, duration=float(probe['format']['duration']),
                title=tags_lower.get('title', '').strip() or Path(filename).stem,
                metadata=tags, stream_metadata=streams)
    checked_manifest(dict(version=1, songs=[song]), path.parent)
    return song


def copy_audio(source, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as output, Path(source).open('rb') as audio:
            shutil.copyfileobj(audio, output, 1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def shown(path):
    """A path for reports. Undecodable bytes in old file names stay printable."""
    return path.as_posix().encode(errors='backslashreplace').decode()


def find_audio(source, destination):
    """List audio paths relative to the source in play order, and report what was left out."""
    root, excluded = Path(source).resolve(strict=True), destination.resolve()
    if root == excluded:
        raise ValueError('The library folder must be different from the music folder.')
    inputs, skipped = [], []

    def skip(path, reason):
        skipped.append(dict(source_filename=shown(path.relative_to(root)), error=reason))

    def unreadable(exc):
        if Path(exc.filename) == root:
            raise exc
        skip(Path(exc.filename), f'This folder could not be read: {exc.strerror}')

    # os.walk does not enter linked folders, so a link cannot leave the source or loop.
    for directory, folders, files in os.walk(root, onerror=unreadable):
        directory = Path(directory)
        folders[:] = [name for name in sorted(folders) if not name.startswith('.')
                      and name.casefold() not in SYSTEM_FOLDERS and directory / name != excluded]
        for name in folders:
            if os.path.islink(directory / name):
                skip(directory / name, 'Linked folders are not imported')
        for name in sorted(files):
            path = directory / name
            if path.suffix.lower() not in ('.mp3', '.wav') or name.startswith('._'):
                continue  # macOS stores file attributes, not audio, in ._ files.
            if os.path.islink(path):
                target = Path(os.path.realpath(path))
                if not target.is_relative_to(root) or target.is_relative_to(excluded) or not os.path.isfile(target):
                    skip(path, 'A link must lead to a file inside the music folder')
                    continue
            try:
                if stat.S_ISREG(path.stat().st_mode):
                    inputs.append(path.relative_to(root))
            except OSError as exc:
                skip(path, f'This file could not be read: {exc.strerror}')
    # Songs in a folder come before its subfolders. A flat folder keeps its earlier order.
    inputs.sort(key=lambda p: ([(part.casefold(), part) for part in p.parent.parts], p.stem.casefold(), p.stem, p.name))
    return root, inputs, skipped


def saved_library(path):
    """The current song list. Refuse to replace one that cannot be read, because it may hold dashboard changes."""
    if not path.exists():
        return dict(version=1, songs=[])
    try:
        return load(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f'The saved library could not be read ({exc}), so it was left unchanged. '
                         'Use --replace to build a new one from the files.') from None


def merge_library(saved, found, unread, copy_digest):
    """Combine the saved list with the songs found in the folder, given in folder order.

    Each item in found lists one song's readable formats, the preferred one first. One folder and name is one song,
    so at most one format is in the library, and a saved song goes before another format of it.

    The identity covers the path and the audio, so a file that is found again has the same tags as before.
    Any difference in its saved entry is a dashboard change, and the saved entry is kept. Only imported songs
    have a source_path, so a song without one was added in the dashboard and does not depend on the folder.
    """
    def slot(song):
        name = Path(song['source_filename'])
        return name.parent, name.stem

    by_id = {song['id']: song for formats in found for song in formats}
    by_slot = {slot(formats[0]): formats for formats in found}
    saved_ids = {song['id'] for song in saved['songs']}
    songs, gone, taken = [], [], {}
    for song in saved['songs']:
        name = Path(song['source_filename'])
        formats = by_slot.get(slot(song), [])
        if song['id'] in by_id:
            if 'source_path' in song:
                song = dict(song, source_path=by_id[song['id']]['source_path'])
        elif not unread.isdisjoint(map(str, (name, *name.parents))):
            pass  # The file is there but cannot be read now. Keep its song.
        elif 'source_path' not in song:
            songs.append(song)
            continue
        elif (formats and slot(song) not in taken and formats[0]['id'] not in saved_ids
              and song['source_filename'] not in [other['source_filename'] for other in formats]):
            # Only the other format is left. Continue the song with that file.
            song = dict(song, **{key: formats[0][key] for key in
                                 ('id', 'path', 'source_filename', 'source_path', 'source_sha256', 'duration')})
            song.pop('cover_sha256', None)
        else:
            gone.append(song['source_filename'])
            continue
        songs.append(song)
        taken[slot(song)] = song['id']

    removed = set(saved.get('removed', []))

    def was_removed(formats):
        if any(song['id'] in removed for song in formats):
            return True
        # The other format may be gone from the folder, but the library keeps the audio of a removed song.
        name = Path(formats[0]['source_filename'])
        other_format = '.wav' if name.suffix.lower() == '.mp3' else '.mp3'
        names = [name.with_suffix(''.join(letters)).as_posix()
                 for letters in itertools.product(*({c, c.upper()} for c in other_format))]
        return any(song_identity(other, digest) == identity for identity in removed - by_id.keys()
                   if (digest := copy_digest(identity)) for other in names)

    order, position, left_out = [song['id'] for song in songs], 0, []
    for formats in found:
        song = formats[0]
        if slot(song) in taken:
            position = order.index(taken[slot(song)]) + 1
        elif was_removed(formats):
            left_out.append(song['source_filename'])
        else:  # A new song goes after the song before it in the folder.
            order.insert(position, song['id'])
            songs.insert(position, song)
            position += 1
    return dict(saved, songs=songs), gone, left_out


def import_library(source, destination, replace=False):
    destination = Path(destination).expanduser()
    path = destination / 'manifest.json'

    def saved():
        return dict(version=1, songs=[]) if replace else saved_library(path)

    saved()  # Report an unreadable library before the slow work.
    root, inputs, skipped = find_audio(source, destination)
    if not inputs:
        reason = f' {skipped[0]["source_filename"]}: {skipped[0]["error"]}' if skipped else ''
        raise ValueError(f'No MP3 or WAV files in {source} or its subfolders.{reason}')
    if len(inputs) > LIMIT * 2:
        raise ValueError(f'This folder has {len(inputs)} MP3 and WAV files. The importer accepts up to {LIMIT * 2}.')
    if not all(map(shutil.which, ('ffmpeg', 'ffprobe'))):
        raise ValueError('FFmpeg is not installed. Install ffmpeg and ffprobe, then try again.')
    good, errors = {}, []
    for relative in inputs:
        audio = root / relative
        try:
            song = probe_song(audio, folder=relative.parent)
            # The same name in one folder is one song in two formats. In two folders it is two songs.
            good.setdefault((relative.parent, relative.stem), []).append((audio, song))
        except subprocess.CalledProcessError:
            errors.append(dict(source_filename=shown(relative), error='FFmpeg could not decode this file'))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            errors.append(dict(source_filename=shown(relative), error=str(exc)))
    unread = {entry['source_filename'] for entry in [*errors, *skipped]}
    for versions in good.values():
        versions.sort(key=lambda item: (item[0].suffix.lower() != '.mp3', item[0].name))
    errors += skipped
    if not good:
        raise ValueError(f'No files could be imported. {errors[0]["source_filename"]}: {errors[0]["error"]}')
    found = [[song for _, song in versions] for versions in good.values()]

    @functools.cache
    def copy_digest(identity):
        for suffix in ('.mp3', '.wav'):
            copy = destination / (identity + suffix)
            if copy.is_file():
                with copy.open('rb') as audio:
                    return hashlib.file_digest(audio, 'sha256').hexdigest()

    def merged():
        manifest, gone, left_out = merge_library(saved(), found, unread, copy_digest)
        if not manifest['songs']:
            raise ValueError('Every song in this folder was removed in the dashboard. Use --replace to import them again.')
        if len(manifest['songs']) > LIMIT:
            raise ValueError(f'The library would have {len(manifest["songs"])} songs. The radio supports up to {LIMIT}.')
        return manifest, gone, left_out

    wanted = {song['id'] for song in merged()[0]['songs']}
    for audio, song in (version for versions in good.values() for version in versions):
        if song['id'] not in wanted:
            continue
        target = destination / song['path']
        copy_audio(audio, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != song['source_sha256']:
            raise ValueError('copy hash mismatch')
    # Reading and copying can take minutes. Merge again so that dashboard changes made meanwhile are kept.
    manifest, gone, left_out = merged()
    used = {song['id'] for song in manifest['songs']}
    for versions in good.values():
        chosen = next((audio for audio, song in versions if song['id'] in used), versions[0][0])
        errors += [dict(source_filename=shown(audio.relative_to(root)), error=f'{chosen.name} has the same name and format')
                   for audio, song in versions if audio != chosen and audio.suffix.lower() == chosen.suffix.lower()
                   and song['id'] not in used]
    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode()
    atomic(path, data)
    return dict(inputs=len(inputs), songs=len(manifest['songs']), errors=errors, no_longer_in_folder=gone,
                removed_in_dashboard=left_out, manifest=str(path), sha256=hashlib.sha256(data).hexdigest())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--destination', type=Path, default=Path.home() / '.local/share/family-radio/library')
    parser.add_argument('--replace', action='store_true',
                        help='build the song list from the files only and discard every change made in the dashboard')
    args = parser.parse_args(argv)
    try:
        result = import_library(args.source, args.destination, args.replace)
    except (OSError, ValueError) as exc:
        print(f'Import error: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
