import io
import os

from .base import EditorIO

__all__ = (
    'FileIO',
    'GZipFileIO',
    'DirectoryIO',
    'HttpIO',
    'expand_env_vars',
    'expand_location',
)


# Primary text encoding tried first on read; `FALLBACK_ENCODING` (`latin-1`)
# is a 1:1 byte-to-codepoint fallback that never raises `UnicodeDecodeError`.
# `ENCODINGS` is retained as the canonical `(primary, fallback)` tuple; see
# docs/bugs/070.md and docs/bugs/074.md for write-side UTF-8 promotion.
PRIMARY_ENCODING = 'utf-8'
FALLBACK_ENCODING = 'latin-1'
ENCODINGS = (PRIMARY_ENCODING, FALLBACK_ENCODING)


def expand_env_vars(location: str) -> str:
    """
    Expand environment variables (`$VAR`, `${VAR}`, and `%VAR%` on Windows)
    for local filesystem paths, leaving URLs (`scheme://...`) untouched.
    """
    if '://' in location:
        return location
    return os.path.expandvars(location)


def expand_location(location: str) -> str:
    """
    Expand environment variables (`$VAR`, `${VAR}`, and `%VAR%` on Windows)
    and leading `~` user-home prefixes for local filesystem locations.
    URLs (`scheme://...`) are returned untouched.
    """
    if '://' in location:
        return location
    return os.path.expanduser(os.path.expandvars(location))


# Backward-compatible internal alias.


class FileIO(EditorIO):
    """
    I/O backend for the native file system.
    """

    def can_open_location(self, location):
        # We can handle all local files.
        expanded = expand_location(location)
        return '://' not in expanded and not os.path.isdir(expanded)

    def exists(self, location):
        return os.path.exists(expand_location(location))

    def read(self, location):
        """
        Read file from disk.
        """
        location = expand_location(location)

        with open(location, 'rb') as f:
            data = f.read()
        return _auto_decode(data)

    def write(self, location, text, encoding='utf-8'):
        """
        Write file to disk without OS newline translation (docs/bugs/196.md).

        `EditorBuffer` already serializes line endings according to the
        buffer's `fileformat` (`\\n`, `\\r\\n`, or `\\r`). Leaving Python's
        default `newline=None` translates `\\n` to `\\r\\n` on Windows,
        converting LF files to CRLF and turning DOS `\\r\\n` into `\\r\\r\\n`
        (which then doubles newlines on every reload/save cycle).
        """
        location = expand_location(location)

        with io.open(location, 'w', encoding=encoding, newline='') as f:
            f.write(text)

    def append(self, location, text, encoding='utf-8'):
        """
        Append `text` natively in O(len(text)) without reading the file
        (docs/bugs/166.md). Encodes before opening so a `UnicodeEncodeError`
        never leaves a partially appended file on disk.
        """
        location = expand_location(location)
        encoded = text.encode(encoding)
        with open(location, 'ab') as f:
            f.write(encoded)


class GZipFileIO(FileIO):
    """
    I/O backend for gzip files.

    It is possible to edit this file as if it were not compressed.
    The read and write call will decompress and compress transparently.
    """

    def can_open_location(self, location):
        return super().can_open_location(location) and expand_location(location).endswith('.gz')

    def read(self, location):
        import gzip

        location = expand_location(location)

        with gzip.open(location, 'rb') as f:
            data = f.read()
        return _auto_decode(data)

    def write(self, location, text, encoding='utf-8'):
        """
        Write file to disk.
        """
        import gzip

        location = expand_location(location)

        with gzip.open(location, 'wb') as f:
            f.write(text.encode(encoding))

    def append(self, location, text, encoding='utf-8'):
        """Append to a gzip archive via read-concat-write (avoiding raw `FileIO.append`)."""
        EditorIO.append(self, location, text, encoding=encoding)


class DirectoryIO(EditorIO):
    """
    Create a textual listing of the directory content.
    """

    def can_open_location(self, location):
        # We can handle all local directories.
        expanded = expand_location(location)
        return '://' not in expanded and os.path.isdir(expanded)

    def exists(self, location):
        return os.path.isdir(expand_location(location))

    def read(self, directory):
        directory = expand_location(directory)
        # Read content via `os.scandir` to reuse dirent `d_type` without
        # per-entry `stat()` syscalls (docs/bugs/166.md).
        directories = []
        files = []

        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir():
                    directories.append(entry.name)
                else:
                    files.append(entry.name)

        directories.sort()
        files.sort()

        # Construct output.
        result = []
        result.append('" ==================================\n')
        result.append('" Directory Listing\n')
        result.append('"    %s\n' % os.path.abspath(directory))
        result.append('"    Quick help: -: go up dir\n')
        result.append('" ==================================\n')
        result.append('../\n')
        result.append('./\n')

        for d in directories:
            result.append('%s/\n' % d)

        for f in files:
            result.append('%s\n' % f)

        return ''.join(result), 'utf-8'

    def write(self, location, text, encoding='utf-8'):
        raise NotImplementedError('Cannot write to directory.')

    def isdir(self, location):
        return True


class HttpIO(EditorIO):
    """
    I/O backend that reads from HTTP.
    """

    def can_open_location(self, location):
        # True when the location is an http:// or https:// URL.
        return location.startswith(('http://', 'https://'))

    def exists(self, location):
        # HTTP existence is not probed (no HEAD request); treat the
        # location as potentially existing so the read path is attempted
        # instead of silently blanking the buffer.
        return True

    def read(self, location):
        # Deferred: `urllib.request` pulls in http.client, hashlib, email,
        # ipaddress, ... (~50 ms on riscv64) and is only needed for URLs.
        import urllib.error
        import urllib.request

        # Bounded fetch so a slow host cannot hang the TUI; failures surface
        # as IOError and are reported by EditorBuffer._read (docs/bugs/202.md).
        request = urllib.request.Request(location, headers={'User-Agent': 'vith'})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = response.read()
        except urllib.error.URLError as exc:
            raise IOError('Cannot fetch %r: %s' % (location, exc)) from exc

        # Return decoded.
        return _auto_decode(data)

    def write(self, location, text, encoding='utf-8'):
        raise NotImplementedError('Cannot write to HTTP.')


def _auto_decode(data: bytes) -> tuple[str, str]:
    """
    Decode bytes as UTF-8, falling back to `latin-1` (which maps every byte
    0x00..0xFF without raising). Returns a `(text, encoding)` tuple.
    """
    assert isinstance(data, bytes)

    try:
        return data.decode(PRIMARY_ENCODING), PRIMARY_ENCODING
    except UnicodeDecodeError:
        return data.decode(FALLBACK_ENCODING), FALLBACK_ENCODING
