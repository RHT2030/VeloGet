# Third-party components

VeloGet's own source is distributed under the [MIT license](LICENSE). Its Windows releases also include separately licensed libraries.

| Component | License and source |
| --- | --- |
| libtorrent-rasterbar 2.1.3 and native dependencies | [BSD license](licenses/libtorrent.txt) · [source](https://github.com/arvidn/libtorrent/tree/v2.1.3) · [Boost Software License](licenses/Boost.txt) · [OpenSSL Apache 2.0 license](licenses/Apache-2.0.txt) |
| CPython and its standard library | [Python license and bundled notices](licenses/Python.txt) · [CPython source](https://github.com/python/cpython) |
| Qt, PySide6 and Shiboken6 | The desktop app uses dynamically loaded Qt libraries. The open-source licensing options for the bindings include [LGPL v3](licenses/LGPL-3.0.txt) and [GPL v3](licenses/GPL-3.0.txt). See the [Qt source archive](https://download.qt.io/archive/qt/) and [Qt for Python source](https://code.qt.io/cgit/pyside/pyside-setup.git/). The build dependency versions are in requirements-build.txt. |
| tinycss2 and webencodings | [tinycss2 license](licenses/tinycss2.txt) · [webencodings license](licenses/webencodings.txt) |
| PyInstaller bootloader | [PyInstaller license and bootloader exception](licenses/pyinstaller.txt) · [PyInstaller source](https://github.com/pyinstaller/pyinstaller) |

The installed application keeps its DLLs and Qt plugins under `_internal`. Build instructions are in [README.md](README.md).
