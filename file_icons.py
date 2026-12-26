"""Color-coded vector file-format icons for instant visual scanning."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QWidget

from theme import ui_font


_EXT_GROUPS = {
    'iso':      {'iso', 'img', 'wim', 'vhd', 'vhdx', 'dmg', 'toast'},
    'video':    {'mp4', 'mkv', 'webm', 'mov', 'avi', 'wmv', 'm4v', 'ts', 'm3u8', 'mpg', 'mpeg', 'flv', 'm2ts', '3gp', 'ogv'},
    'audio':    {'mp3', 'flac', 'wav', 'm4a', 'aac', 'ogg', 'opus', 'wma'},
    'subtitle': {'srt', 'vtt', 'ass', 'ssa', 'sub', 'idx', 'sup', 'smi', 'sbv', 'lrc', 'ttml', 'dfxp'},
    'archive':  {'zip', '7z', 'rar', 'tar', 'gz', 'bz2', 'xz', 'tgz', 'tbz2', 'txz', 'zst', 'lz4', 'cab'},
    'doc':      {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'csv', 'tsv', 'md', 'epub', 'mobi', 'azw3', 'djvu', 'rtf', 'odt', 'ods', 'odp', 'json', 'xml', 'yaml', 'yml', 'log'},
    'binary':   {'exe', 'msi', 'msix', 'msixbundle', 'appx', 'appxbundle', 'bin', 'apk', 'ipa', 'deb', 'rpm', 'pkg', 'appimage', 'dll', 'so', 'fw', 'jar', 'whl', 'vsix', 'crx', 'xpi', 'wasm'},
    'image':    {'png', 'jpg', 'jpeg', 'webp', 'gif', 'svg', 'heic', 'heif', 'avif', 'psd', 'ai', 'ico', 'bmp', 'tif', 'tiff'},
    'site':     {'html', 'htm', 'mhtml'},
}

_PALETTE = {
    'iso':      ('#38bdf8', '#0284c7'),
    'video':    ('#c084fc', '#7c3aed'),
    'audio':    ('#2dd4bf', '#0d9488'),
    'subtitle': ('#f59e0b', '#d97706'),
    'archive':  ('#fbbf24', '#b45309'),
    'doc':      ('#fb7185', '#e11d48'),
    'binary':   ('#34d399', '#059669'),
    'image':    ('#818cf8', '#4f46e5'),
    'site':     ('#2dd4bf', '#0d9488'),
    'file':     ('#94a3b8', '#475569'),
}


def classify_file(name: str, url: str = '') -> tuple[str, str]:
    """Return (kind, badge_ext) such as ('iso', 'ISO') or ('video', 'HLS')."""
    url_path = ''
    if url:
        try:
            url_path = unquote(urlsplit(url).path)
        except ValueError:
            url_path = ''
    if url_path.lower().endswith('.m3u8'):
        return 'video', 'HLS'
    ext = Path(name).suffix.lstrip('.').lower()
    if not ext and url_path:
        ext = Path(url_path).suffix.lstrip('.').lower()
    for kind, members in _EXT_GROUPS.items():
        if ext in members:
            badge = 'HLS' if ext == 'm3u8' else ext.upper()[:4]
            return kind, badge
    badge = ext.upper()[:4] if 1 <= len(ext) <= 4 else 'FILE'
    return 'file', badge


def _draw_glyph(painter: QPainter, kind: str, rect: QRectF, fg: QColor) -> None:
    cx, cy = rect.center().x(), rect.center().y()
    u = min(rect.width(), rect.height()) / 24.0
    pen = QPen(fg, max(1.4, 1.8 * u), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if kind == 'iso':
        painter.drawEllipse(QPointF(cx, cy), 8.2 * u, 8.2 * u)
        painter.drawEllipse(QPointF(cx, cy), 2.5 * u, 2.5 * u)
        painter.drawArc(QRectF(cx - 5.5 * u, cy - 5.5 * u, 11 * u, 11 * u), 25 * 16, 70 * 16)
    elif kind == 'video':
        painter.drawRoundedRect(QRectF(cx - 8.5 * u, cy - 6.5 * u, 17 * u, 13 * u), 2.5 * u, 2.5 * u)
        painter.setBrush(fg)
        painter.setPen(Qt.PenStyle.NoPen)
        tri = QPolygonF([
            QPointF(cx - 2.2 * u, cy - 3.2 * u),
            QPointF(cx + 3.8 * u, cy),
            QPointF(cx - 2.2 * u, cy + 3.2 * u),
        ])
        painter.drawPolygon(tri)
    elif kind == 'audio':
        for dx, h in ((-6, 4), (-3, 9), (0, 13), (3, 8), (6, 5)):
            painter.drawLine(QPointF(cx + dx * u, cy - h * 0.5 * u), QPointF(cx + dx * u, cy + h * 0.5 * u))
    elif kind == 'subtitle':
        painter.drawRoundedRect(QRectF(cx - 8.5 * u, cy - 6.0 * u, 17 * u, 12 * u), 2.2 * u, 2.2 * u)
        painter.drawLine(QPointF(cx - 5.2 * u, cy - 1.2 * u), QPointF(cx + 5.2 * u, cy - 1.2 * u))
        painter.drawLine(QPointF(cx - 5.2 * u, cy + 2.2 * u), QPointF(cx + 2.5 * u, cy + 2.2 * u))
    elif kind == 'archive':
        painter.drawRoundedRect(QRectF(cx - 7.8 * u, cy - 6.8 * u, 15.6 * u, 13.6 * u), 2.2 * u, 2.2 * u)
        painter.drawLine(QPointF(cx, cy - 6.8 * u), QPointF(cx, cy + 6.8 * u))
        for dy in (-3.2, 0.0, 3.2):
            painter.drawLine(QPointF(cx - 1.8 * u, cy + dy * u), QPointF(cx + 1.8 * u, cy + dy * u))
    elif kind == 'doc':
        path = QPainterPath()
        path.moveTo(cx - 6 * u, cy - 8 * u)
        path.lineTo(cx + 2 * u, cy - 8 * u)
        path.lineTo(cx + 6.5 * u, cy - 3.5 * u)
        path.lineTo(cx + 6.5 * u, cy + 8 * u)
        path.lineTo(cx - 6 * u, cy + 8 * u)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(cx - 3.2 * u, cy + 0.5 * u), QPointF(cx + 3.5 * u, cy + 0.5 * u))
        painter.drawLine(QPointF(cx - 3.2 * u, cy + 4.0 * u), QPointF(cx + 1.8 * u, cy + 4.0 * u))
    elif kind == 'binary':
        painter.drawRoundedRect(QRectF(cx - 5.5 * u, cy - 5.5 * u, 11 * u, 11 * u), 1.8 * u, 1.8 * u)
        for off in (-2.5, 2.5):
            painter.drawLine(QPointF(cx + off * u, cy - 8.5 * u), QPointF(cx + off * u, cy - 5.5 * u))
            painter.drawLine(QPointF(cx + off * u, cy + 5.5 * u), QPointF(cx + off * u, cy + 8.5 * u))
            painter.drawLine(QPointF(cx - 8.5 * u, cy + off * u), QPointF(cx - 5.5 * u, cy + off * u))
            painter.drawLine(QPointF(cx + 5.5 * u, cy + off * u), QPointF(cx + 8.5 * u, cy + off * u))
    elif kind == 'image':
        painter.drawRoundedRect(QRectF(cx - 8 * u, cy - 6.5 * u, 16 * u, 13 * u), 2.2 * u, 2.2 * u)
        painter.drawEllipse(QPointF(cx - 3.5 * u, cy - 2.2 * u), 1.6 * u, 1.6 * u)
        path = QPainterPath()
        path.moveTo(cx - 6.5 * u, cy + 4.8 * u)
        path.lineTo(cx - 1.2 * u, cy - 0.5 * u)
        path.lineTo(cx + 2.2 * u, cy + 2.6 * u)
        path.lineTo(cx + 4.5 * u, cy + 0.5 * u)
        path.lineTo(cx + 6.8 * u, cy + 4.8 * u)
        painter.drawPath(path)
    elif kind == 'site':
        painter.drawEllipse(QPointF(cx, cy), 7.8 * u, 7.8 * u)
        painter.drawLine(QPointF(cx - 7.8 * u, cy), QPointF(cx + 7.8 * u, cy))
        painter.drawEllipse(QPointF(cx, cy), 3.6 * u, 7.8 * u)
    else:
        painter.drawRoundedRect(QRectF(cx - 6 * u, cy - 7.5 * u, 12 * u, 15 * u), 2 * u, 2 * u)
        painter.drawLine(QPointF(cx - 3 * u, cy - 2 * u), QPointF(cx + 3 * u, cy - 2 * u))
        painter.drawLine(QPointF(cx - 3 * u, cy + 2 * u), QPointF(cx + 2 * u, cy + 2 * u))


@lru_cache(maxsize=256)
def file_icon_pixmap(kind: str, ext: str, dark: bool, size: int = 34, show_badge: bool = True) -> QPixmap:
    """Render a crisp HiDPI color-coded file format icon."""
    dpr = 2
    px = QPixmap(size * dpr, size * dpr)
    px.setDevicePixelRatio(dpr)
    px.fill(Qt.GlobalColor.transparent)

    fg_hex = _PALETTE.get(kind, _PALETTE['file'])[0 if dark else 1]
    fg = QColor(fg_hex)
    bg = QColor(fg)
    bg.setAlpha(40 if dark else 28)
    rim = QColor(fg)
    rim.setAlpha(85 if dark else 75)

    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    box = QRectF(1.0, 1.0, size - 2.0, size - 2.0)
    painter.setBrush(bg)
    painter.setPen(QPen(rim, 1.0))
    painter.drawRoundedRect(box, max(6.0, size * 0.25), max(6.0, size * 0.25))

    glyph_rect = box.adjusted(3.5, 2.5, -3.5, -5.5 if show_badge and size >= 30 else -3.5)
    _draw_glyph(painter, kind, glyph_rect, fg)

    if show_badge and ext and size >= 30:
        painter.setFont(ui_font(6, QFont.Weight.Bold))
        badge_rect = QRectF(box.left() + 3, box.bottom() - 10.5, box.width() - 6, 9.5)
        pill = QColor('#141822' if dark else '#ffffff')
        pill.setAlpha(235)
        painter.setBrush(pill)
        painter.setPen(QPen(rim, 0.8))
        painter.drawRoundedRect(badge_rect, 3.0, 3.0)
        painter.setPen(fg)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, ext[:4])

    painter.end()
    return px


def file_qicon(name: str, url: str = '', *, dark: bool = False, size: int = 32, show_badge: bool = True) -> QIcon:
    kind, ext = classify_file(name, url)
    return QIcon(file_icon_pixmap(kind, ext, dark, size, show_badge))


class FileIconWidget(QWidget):
    """Display a color-coded vector icon for the current download."""

    def __init__(self, tones, size: int = 38, parent=None):
        super().__init__(parent)
        self.tones = tones
        self._size = size
        self._kind = 'file'
        self._ext = 'FILE'
        self.setFixedSize(size, size)

    def set_file(self, name: str, url: str = '') -> None:
        kind, ext = classify_file(name, url)
        if (kind, ext) != (self._kind, self._ext):
            self._kind, self._ext = kind, ext
            self.update()

    def paintEvent(self, event):
        p = self.tones()
        px = file_icon_pixmap(self._kind, self._ext, p['dark'], self._size, show_badge=self._size >= 30)
        painter = QPainter(self)
        painter.drawPixmap(0, 0, px)
        painter.end()
