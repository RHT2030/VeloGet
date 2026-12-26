"""Transfer counters, recent throughput, and line icons for the desktop UI."""

from collections import deque
from math import isfinite
from time import monotonic

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from manager import format_bytes


HISTORY_SECONDS = 60


def _stroke(path, *points):
    start, *rest = points
    path.moveTo(*start)
    for point in rest:
        path.lineTo(*point)


def line_icon(key, color, size=18):
    """Draw a line icon on a 24-unit grid at double raster resolution."""
    path = QPainterPath()
    if key == 'plus':
        _stroke(path, (5, 12), (19, 12))
        _stroke(path, (12, 5), (12, 19))
    elif key == 'links':
        path.moveTo(14, 9)
        path.cubicTo(11.8, 6.8, 9.1, 7, 7.6, 8.5)
        path.lineTo(4.3, 11.8)
        path.cubicTo(2.3, 13.8, 2.4, 16.1, 4.2, 17.9)
        path.cubicTo(6, 19.7, 8.4, 19.7, 10.3, 17.8)
        path.lineTo(12.2, 15.9)
        path.moveTo(10, 15)
        path.cubicTo(12.2, 17.2, 14.9, 17, 16.4, 15.5)
        path.lineTo(19.7, 12.2)
        path.cubicTo(21.7, 10.2, 21.6, 7.9, 19.8, 6.1)
        path.cubicTo(18, 4.3, 15.6, 4.3, 13.7, 6.2)
        path.lineTo(11.8, 8.1)
    elif key == 'search':
        path.addEllipse(QRectF(4, 4, 11.8, 11.8))
        _stroke(path, (14.2, 14.2), (20, 20))
    elif key == 'all':
        for x, y in ((4, 4), (13.3, 4), (4, 13.3), (13.3, 13.3)):
            path.addRoundedRect(QRectF(x, y, 6.7, 6.7), 1.5, 1.5)
    elif key == 'active':
        _stroke(path, (12, 3.5), (12, 14))
        _stroke(path, (7.5, 9.6), (12, 14), (16.5, 9.6))
        _stroke(path, (4.5, 15), (4.5, 19.5), (19.5, 19.5), (19.5, 15))
    elif key == 'queue':
        for y in (6, 12, 18):
            _stroke(path, (4, y), (5.5, y))
            _stroke(path, (9, y), (20, y))
    elif key == 'check':
        path.addEllipse(QRectF(3.9, 3.9, 16.2, 16.2))
        _stroke(path, (8.3, 12.1), (10.8, 14.6), (15.9, 9.4))
    elif key == 'attention':
        path.addEllipse(QRectF(3.9, 3.9, 16.2, 16.2))
        _stroke(path, (12, 7.5), (12, 12.3))
        _stroke(path, (12, 15.8), (12, 16))
    elif key == 'moon':
        path.moveTo(20, 15.3)
        path.cubicTo(12, 17.2, 7, 11.6, 9.1, 4.4)
        path.cubicTo(3.9, 5.8, 1.9, 12.8, 5.7, 17.2)
        path.cubicTo(9.6, 21.7, 16.7, 20.9, 20, 15.3)
        path.closeSubpath()
    elif key == 'sun':
        path.addEllipse(QRectF(8, 8, 8, 8))
        for inner, outer in (((12, 5.5), (12, 3)), ((12, 18.5), (12, 21)),
                             ((5.5, 12), (3, 12)), ((18.5, 12), (21, 12)),
                             ((7.4, 7.4), (5.7, 5.7)), ((16.6, 16.6), (18.3, 18.3)),
                             ((7.4, 16.6), (5.7, 18.3)), ((16.6, 7.4), (18.3, 5.7))):
            _stroke(path, inner, outer)
    elif key == 'menu':
        for x in (5, 12, 19):
            _stroke(path, (x, 11.9), (x, 12.1))
    elif key == 'clock':
        path.addEllipse(QRectF(4, 4, 16, 16))
        _stroke(path, (12, 7.5), (12, 12), (15.5, 13.7))
    elif key == 'globe':
        path.addEllipse(QRectF(4, 4, 16, 16))
        path.addEllipse(QRectF(8.5, 4, 7, 16))
        _stroke(path, (4, 12), (20, 12))
    elif key == 'speed':
        path.arcMoveTo(QRectF(3, 5, 18, 18), 180)
        path.arcTo(QRectF(3, 5, 18, 18), 180, -180)
        _stroke(path, (12, 14), (16, 9))
        path.addEllipse(QRectF(10.8, 12.8, 2.4, 2.4))
    elif key == 'settings':
        for y, x in ((6, 9), (12, 15), (18, 10)):
            _stroke(path, (4, y), (x - 1.8, y))
            _stroke(path, (x + 1.8, y), (20, y))
            path.addEllipse(QRectF(x - 1.8, y - 1.8, 3.6, 3.6))
    else:
        return QIcon()

    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 12, size / 12)
    painter.setPen(QPen(QColor(color), 2.4 if key == 'menu' else 1.75,
                        Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.drawPath(path)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def _alpha(color, opacity):
    translucent = QColor(color)
    translucent.setAlpha(opacity)
    return translucent


def _rate(value):
    return value if isfinite(value) and value > 0 else 0.0


class _GlassWell(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.accent = QColor()
        self.dark = False

    def set_tones(self, tones, accent):
        self.accent = QColor(tones[accent])
        self.dark = tones['dark']
        self.update()

    def paintEvent(self, _event):
        if not self.accent.isValid():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        bounds = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        wash = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        wash.setColorAt(0.0, _alpha(self.accent, 21 if self.dark else 23))
        wash.setColorAt(.65, QColor(255, 255, 255, 8 if self.dark else 38))
        wash.setColorAt(1.0, QColor(255, 255, 255, 5 if self.dark else 26))
        painter.setBrush(wash)

        edge = QLinearGradient(bounds.topLeft(), bounds.bottomLeft())
        edge.setColorAt(0.0, QColor(255, 255, 255, 52 if self.dark else 91))
        edge.setColorAt(1.0, _alpha(self.accent, 43 if self.dark else 45))
        painter.setPen(QPen(edge, 1.0))
        painter.drawRoundedRect(bounds, 12, 12)


class _Counter(_GlassWell):
    def __init__(self, title, glyph, accent, parent=None):
        super().__init__(parent)
        self.title = title
        self.glyph = glyph
        self.tone = accent

        body = QVBoxLayout(self)
        body.setContentsMargins(13, 11, 10, 10)
        body.setSpacing(3)
        heading = QHBoxLayout()
        heading.setSpacing(7)
        self.icon = QLabel()
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon.setFixedSize(24, 24)
        self.caption = QLabel(title)
        heading.addWidget(self.icon)
        heading.addWidget(self.caption, 1)
        body.addLayout(heading)

        self.value = QLabel()
        body.addWidget(self.value, 1)
        self.set_value(0)

    def set_value(self, value):
        display = f'{value:,}'
        if self.value.text() != display:
            self.value.setText(display)
            self.value.setAccessibleName(f'{self.title} downloads: {display}')

    def apply_tones(self, tones):
        self.set_tones(tones, self.tone)
        self.icon.setPixmap(line_icon(self.glyph, self.accent, 15).pixmap(QSize(15, 15), self.devicePixelRatioF()))
        self.icon.setStyleSheet(f'background: { _alpha(self.accent, 34).name(QColor.NameFormat.HexArgb) };'
                                'border-radius: 7px;')
        self.caption.setStyleSheet(f'font-size: 12px; font-weight: 600; color: {tones["muted"]};')
        self.value.setStyleSheet(f'font-size: 25px; font-weight: 700; color: {tones["ink"]};')


class _SpeedPlot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName('Download speed history')
        self.setAccessibleDescription('No speed samples yet.')
        self.setToolTip('Combined download speed over the last 60 seconds.')
        self.setMinimumHeight(39)
        self.samples = deque(maxlen=HISTORY_SECONDS)
        self.accent = QColor()
        self.muted = QColor()
        self.peak = 0.0

    def set_tones(self, tones):
        self.accent = QColor(tones['accent'])
        self.muted = QColor(tones['muted'])
        self.update()

    def _update_history(self):
        self.peak = max((rate for _, rate in self.samples), default=0.0)
        if self.samples:
            summary = f'Peak during the last 60 seconds: {format_bytes(self.peak)}/s.'
        else:
            summary = 'No speed samples yet.'
        if self.accessibleDescription() != summary:
            self.setAccessibleDescription(summary)
        self.update()

    def set_history(self, values):
        """Set a static, evenly spaced series of preview readings."""
        values = deque(values, maxlen=HISTORY_SECONDS)
        start = int(monotonic()) - len(values) + 1
        self.samples.clear()
        self.samples.extend((second, _rate(value)) for second, value in enumerate(values, start))
        self._update_history()

    def record(self, rate):
        second = int(monotonic())
        if self.samples and second <= self.samples[-1][0]:
            return
        self.samples.append((second, rate))
        while self.samples[0][0] <= second - HISTORY_SECONDS:
            self.samples.popleft()
        self._update_history()

    def _draw_segment(self, painter, points, plot):
        if len(points) < 2:
            return
        path = QPainterPath(points[0])
        for point in points[1:]:
            path.lineTo(point)

        fill = QPainterPath(path)
        fill.lineTo(points[-1].x(), plot.bottom())
        fill.lineTo(points[0].x(), plot.bottom())
        fill.closeSubpath()
        fade = QLinearGradient(plot.topLeft(), plot.bottomLeft())
        fade.setColorAt(0.0, _alpha(self.accent, 70))
        fade.setColorAt(1.0, _alpha(self.accent, 4))
        painter.fillPath(fill, fade)
        painter.setPen(QPen(_alpha(self.accent, 229 if self.peak else 115), 1.6,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPath(path)

    def paintEvent(self, _event):
        if not self.accent.isValid():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = QRectF(self.rect()).adjusted(1, 4, -4, -16)

        painter.setPen(QPen(_alpha(self.muted, 47), 1.0))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        painter.setPen(QPen(_alpha(self.muted, 40), 1.0, Qt.PenStyle.DotLine))
        for height in (0.0, .5):
            y = plot.top() + height * plot.height()
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))

        if self.samples:
            first_second = self.samples[-1][0] - HISTORY_SECONDS + 1
            scale = self.peak or 1.0
            segment = []
            previous = self.samples[0][0] - 1
            for second, rate in self.samples:
                if second != previous + 1:
                    self._draw_segment(painter, segment, plot)
                    segment = []
                x = plot.left() + (second - first_second) * plot.width() / (HISTORY_SECONDS - 1)
                y = plot.bottom() - rate / scale * plot.height()
                segment.append(QPointF(x, y))
                previous = second
            self._draw_segment(painter, segment, plot)
            if self.peak:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_alpha(self.accent, 43))
                painter.drawEllipse(segment[-1], 4, 4)
                painter.setBrush(self.accent)
                painter.drawEllipse(segment[-1], 2.1, 2.1)

        font = painter.font()
        font.setPixelSize(10)
        painter.setFont(font)
        painter.setPen(self.muted)
        axis = QRectF(1, plot.bottom() + 3, self.width() - 4, 13)
        painter.drawText(axis, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, '60 s ago')
        painter.drawText(axis, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, 'Now')


class ActivityStrip(QWidget):
    """Display queue counts and one sampled second of throughput per live tick."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName('Transfer activity')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(92)
        self._tones = {}

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self._counters = (
            _Counter('Active', 'active', 'accent'),
            _Counter('Waiting', 'queue', 'warning'),
            _Counter('Completed', 'check', 'success'),
        )
        for counter in self._counters:
            row.addWidget(counter, 1)

        self._rate_well = _GlassWell()
        self._rate_well.setMinimumWidth(190)
        row.addWidget(self._rate_well, 2)
        rate_layout = QVBoxLayout(self._rate_well)
        rate_layout.setContentsMargins(12, 7, 11, 5)
        rate_layout.setSpacing(1)
        heading = QHBoxLayout()
        heading.setSpacing(9)
        self._rate_caption = QLabel('Download speed')
        self._rate_value = QLabel()
        heading.addWidget(self._rate_caption)
        heading.addStretch(1)
        heading.addWidget(self._rate_value)
        rate_layout.addLayout(heading)
        self._plot = _SpeedPlot()
        rate_layout.addWidget(self._plot, 1)

    def set_history(self, samples):
        self._plot.set_history(samples)

    def update_stats(self, active: int, waiting: int, complete: int, rate: float, tones: dict, *, record: bool = True):
        if self._tones != tones:
            self._tones = tones.copy()
            for counter in self._counters:
                counter.apply_tones(tones)
            self._rate_well.set_tones(tones, 'accent')
            self._plot.set_tones(tones)
            self._rate_caption.setStyleSheet(f'font-size: 12px; font-weight: 600; color: {tones["muted"]};')
            self._rate_value.setStyleSheet(f'font-size: 19px; font-weight: 700; color: {tones["ink"]};')

        for counter, count in zip(self._counters, (active, waiting, complete)):
            counter.set_value(count)
        rate = _rate(rate)
        display = f'{format_bytes(rate)}/s'
        if self._rate_value.text() != display:
            self._rate_value.setText(display)
            self._rate_value.setAccessibleName(f'Current download speed: {display}')
        if record:
            self._plot.record(rate)
