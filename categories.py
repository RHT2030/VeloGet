"""User-defined download categories matched by file suffix and site."""

from dataclasses import dataclass
import ntpath
import os
from pathlib import Path
import re
from urllib.parse import urlsplit


BUILTIN_CATEGORIES = ('Media', 'Subtitles', 'Images', 'Archives', 'Documents', 'Programs', 'Other')


@dataclass(frozen=True)
class CategoryRule:
    name: str
    extensions: tuple[str, ...] = ()
    host: str = ''
    folder: str = ''

    def __post_init__(self):
        name = self.name.strip()
        if not name or len(name) > 48 or any(ord(character) < 32 for character in name):
            raise ValueError('Enter a category name with 1 to 48 characters.')
        source = re.split(r'[\s,;]+', self.extensions.strip()) if isinstance(self.extensions, str) else self.extensions
        extensions = tuple(dict.fromkeys(('.' + item.lower().lstrip('.')) for item in source if item))
        if any(not re.fullmatch(r'\.[a-z0-9][a-z0-9.\-]{0,23}', item) for item in extensions):
            raise ValueError('Enter file extensions such as .pdf or .tar.gz.')
        host = self.host.strip().lower().rstrip('.')
        if host:
            try:
                host = host.encode('idna').decode('ascii')
            except UnicodeError as error:
                raise ValueError('Enter a website hostname such as example.org.') from error
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)*', host):
                raise ValueError('Enter a website hostname without the protocol or path.')
        if not extensions and not host:
            raise ValueError('Enter at least one file extension or hostname.')
        folder = self.folder.strip()
        if folder:
            if (len(folder) > 8_192 or folder.startswith('\\\\')
                    or any(ord(character) < 32 or ord(character) == 127 for character in folder)
                    or not Path(folder).expanduser().is_absolute()):
                raise ValueError('Enter a full local destination folder path, or leave it blank.')
            if os.name == 'nt':
                drive, _ = ntpath.splitdrive(str(Path(folder).expanduser()))
                if not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ':'):
                    raise ValueError('Enter a full local destination folder path, or leave it blank.')
        for name_of_field, value in (('name', name), ('extensions', extensions), ('host', host), ('folder', folder)):
            object.__setattr__(self, name_of_field, value)

    def matches(self, url, filename):
        host = (urlsplit(url).hostname or '').lower().rstrip('.')
        try:
            host = host.encode('idna').decode('ascii')
        except UnicodeError:
            return False
        return ((not self.host or host == self.host or host.endswith('.' + self.host))
                and (not self.extensions or filename.lower().endswith(self.extensions)))


def load_category_rules(value):
    result = []
    if isinstance(value, list):
        for entry in value[:100]:
            try:
                result.append(CategoryRule(**entry))
            except (AttributeError, TypeError, ValueError):
                continue
    return result
