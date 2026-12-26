"""Package the publishable project sources without local user data or build caches."""
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile


def package(version):
    root = Path(__file__).resolve().parents[1]
    files = {root / name for name in ('.gitignore', 'LICENSE', 'requirements-build.txt', 'windows-version.txt')}
    for pattern in ('*.py', '*.ps1', '*.cjs', '*.md', '*.wxs'):
        files.update(root.glob(pattern))
    for folder in ('assets', 'browser-extension', 'licenses', 'tools', 'tests'):
        for path in (root / folder).rglob('*'):
            if path.is_file() and not path.is_symlink() and '__pycache__' not in path.parts and path.suffix != '.pyc':
                files.add(path)
    dest = root / 'release' / f'VeloGet-{version}-source.zip'
    with ZipFile(dest, 'w', compression=ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, f'VeloGet-{version}/{path.relative_to(root).as_posix()}')
    return dest


if __name__ == '__main__':
    print(package(sys.argv[1]))
