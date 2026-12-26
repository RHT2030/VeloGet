"""Scope and path filters shared by manual and scheduled site captures."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
import posixpath
from urllib.parse import unquote, urlsplit

from sources import DEFAULT_EXTENSIONS, _PAGE_EXTENSIONS


MAX_PATTERNS = 24
MAX_PATTERN_LENGTH = 160


def url_path(url):
    raw = unquote(urlsplit(url).path).replace('\\', '/')
    path = posixpath.normpath('/' + raw.lstrip('/'))
    return path + ('/' if raw.endswith('/') and path != '/' else '')


def _matches(path, patterns):
    return any(fnmatchcase(path if pattern.startswith('/') else
                           path.lstrip('/') if '/' in pattern else posixpath.basename(path.rstrip('/')),
                           pattern) for pattern in patterns)


@dataclass(frozen=True)
class GrabRules:
    page_include: tuple[str, ...] = ()
    page_exclude: tuple[str, ...] = ()
    file_include: tuple[str, ...] = ()
    file_exclude: tuple[str, ...] = ()
    folder_only: bool = False

    def __post_init__(self):
        if type(self.folder_only) is not bool:
            raise ValueError('Choose a valid crawl scope.')
        for key in ('page_include', 'page_exclude', 'file_include', 'file_exclude'):
            values = getattr(self, key)
            if (not isinstance(values, (list, tuple)) or len(values) > MAX_PATTERNS
                    or any(not isinstance(value, str) or not value.strip() or len(value) > MAX_PATTERN_LENGTH
                           or any(ord(char) < 32 or ord(char) == 127 for char in value) for value in values)):
                raise ValueError(f'Use up to {MAX_PATTERNS} patterns of {MAX_PATTERN_LENGTH} characters per filter.')
            object.__setattr__(self, key, tuple(dict.fromkeys(value.strip() for value in values)))

    def allows(self, url, start, *, page, seed=False):
        path = url_path(url)
        if self.folder_only:
            root = url_path(start)
            folder = root if root.endswith('/') else posixpath.dirname(root).rstrip('/') + '/'
            if not (path == folder.rstrip('/') or path.startswith(folder)):
                return False
        if seed:
            return True
        includes, excludes = (self.page_include, self.page_exclude) if page else (self.file_include, self.file_exclude)
        return not _matches(path, excludes) and (not includes or _matches(path, includes))

    def is_linked_file(self, url):
        path = url_path(url)
        suffix = posixpath.splitext(path)[1].lstrip('.').lower()
        return (suffix in DEFAULT_EXTENSIONS or
                suffix not in _PAGE_EXTENSIONS and _matches(path, self.file_include))


RULE_PRESETS = {
    'Whole site': GrabRules(),
    'Starting folder': GrabRules(folder_only=True),
    'Documents in starting folder': GrabRules(file_include=('*.pdf', '*.doc', '*.docx', '*.txt', '*.epub'),
                                               folder_only=True),
}
