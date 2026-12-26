"""Chronograph IV precision horology widgets: 360° 8-segment orbital dial & oscilloscope."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from manager import format_bytes
from theme import SPACE, TYPE, parse_color, ui_font


class ElidedLabel(QLabel):
    """Keep telemetry on one line while retaining its complete accessible text."""

    def __init__(self, text='', name='', *, middle=False):
        super().__init__(text)
        self.setObjectName(name)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.elide_mode = Qt.TextElideMode.ElideMiddle if middle else Qt.TextElideMode.ElideRight
        self.setToolTip(text)
        self.setAccessibleName(text)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)
        self.setAccessibleName(text)

    def display_text(self):
        return self.fontMetrics().elidedText(self.text(), self.elide_mode, self.contentsRect().width())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter, self.contentsRect(), self.alignment(), self.palette(),
            self.isEnabled(), self.display_text(), self.foregroundRole(),
        )


class DialActionLayout(QLayout):
    """Preserve button captions, using two balanced rows when one will not fit."""

    def __init__(self):
        super().__init__()
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(SPACE['sm'])

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < self.count() else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < self.count() else None

    def expandingDirections(self):
        return Qt.Orientation.Horizontal

    def hasHeightForWidth(self):
        return True

    def _rows(self, width):
        required = sum(item.sizeHint().width() for item in self._items)
        required += self.spacing() * max(0, self.count() - 1)
        columns = self.count() if required <= width else 2
        return [self._items[i:i + columns] for i in range(0, self.count(), max(1, columns))]

    def heightForWidth(self, width):
        rows = self._rows(width)
        return sum(max(item.sizeHint().height() for item in row) for row in rows) + self.spacing() * max(0, len(rows) - 1)

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def sizeHint(self):
        width = sum(item.sizeHint().width() for item in self._items) + self.spacing() * max(0, self.count() - 1)
        return QSize(width, self.heightForWidth(width))

    def setGeometry(self, rect):
        super().setGeometry(rect)
        y = rect.y()
        for row in self._rows(rect.width()):
            height = max(item.sizeHint().height() for item in row)
            extra = rect.width() - sum(item.sizeHint().width() for item in row) - self.spacing() * (len(row) - 1)
            x = rect.x()
            for index, item in enumerate(row):
                width = item.sizeHint().width() + extra // (len(row) - index)
                extra -= width - item.sizeHint().width()
                item.setGeometry(QRect(x, y, width, height))
                x += width + self.spacing()
            y += height + self.spacing()


class ChronographDial(QWidget):
    """360° 8-segment orbital bezel dial with rotating live sweep and worker hover inspection."""

    def __init__(self, tones, *, compact: bool = False, parent=None):
        super().__init__(parent)
        self.tones = tones
        self.compact = compact
        self.segments: list[int] = [0] * 8
        self.percent: int | None = None
        self.status: str = 'READY'
        self.speed_text: str = 'DROP LINK'
        self.sub_text: str = 'CTRL+N TO ADD'
        self.active: bool = False
        self.failed: bool = False
        self.completed: bool = False
        self.hovered_seg: int = -1
        self._sweep_deg: float = 0.0
        self._bezel_cache: tuple | None = None
        self._layout_cache: tuple | None = None

        dim = 136 if compact else 222
        self.setMinimumSize(dim, dim)
        self.setMaximumSize(dim + (10 if compact else 32), dim + (10 if compact else 32))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(not compact)

        self._sweep_timer = QTimer(self)
        self._sweep_timer.setInterval(16)
        self._sweep_timer.timeout.connect(self._advance_sweep)

    def sizeHint(self):
        dim = 136 if self.compact else 224
        return QSize(dim, dim)

    def set_state(
        self,
        *,
        segments: list[int],
        percent: int | None,
        status: str,
        speed_text: str,
        sub_text: str,
        active: bool = False,
        failed: bool = False,
        completed: bool = False,
    ) -> None:
        norm_segments = tuple(segments[:8]) + (0,) * max(0, 8 - len(segments))
        norm_status = status.upper()
        key = (norm_segments, percent, norm_status, speed_text, sub_text, active, failed, completed)
        if getattr(self, '_state_key', None) == key:
            return
        self._state_key = key
        self.segments = list(norm_segments)
        self.percent = percent
        self.status = norm_status
        self.speed_text = speed_text
        self.sub_text = sub_text
        self.active = active
        self._sync_sweep()
        self.failed = failed
        self.completed = completed
        telemetry = f'{norm_status}, {percent}%' if percent is not None else norm_status
        telemetry = f'{telemetry}, {speed_text}, {sub_text}'
        self.setToolTip(telemetry)
        self.setAccessibleName(telemetry)
        self.update()

    def _sync_sweep(self):
        running = self.active and self.isVisible() and not self.window().isMinimized()
        if running != self._sweep_timer.isActive():
            if running:
                self._sweep_timer.start()
            else:
                self._sweep_timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_sweep()

    def hideEvent(self, event):
        self._sweep_timer.stop()
        super().hideEvent(event)

    def _advance_sweep(self) -> None:
        if not self.isVisible() or self.window().isMinimized():
            self._sweep_timer.stop()
            return
        self._sweep_deg = (self._sweep_deg + 1.2) % 360.0
        self.update()

    def mouseMoveEvent(self, event):
        if self.compact:
            return
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        dx = event.position().x() - center.x()
        dy = event.position().y() - center.y()
        dist = math.hypot(dx, dy)
        radius = min(self.width(), self.height()) * 0.41
        if radius * 0.72 <= dist <= radius * 1.15:
            # Angle clockwise from 12 o'clock (-90 deg)
            angle = (math.degrees(math.atan2(dy, dx)) + 90.0) % 360.0
            seg = int(angle // 45.0) % 8
        else:
            seg = -1
        if seg != self.hovered_seg:
            self.hovered_seg = seg
            self.setCursor(Qt.CursorShape.PointingHandCursor if seg >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, event):
        if self.hovered_seg != -1:
            self.hovered_seg = -1
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()

    def _readout_text(self):
        if not self.compact and self.hovered_seg >= 0:
            idx = self.hovered_seg
            seg_pct = self.segments[idx]
            return (
                f'WORKER 0{idx + 1} / 08', f'{seg_pct}%',
                'DONE' if seg_pct >= 100 else ('ACTIVE' if self.active and seg_pct > 0 else self.status),
                f'Byte range #{idx + 1}',
            )
        return self.status, 'IDLE' if self.percent is None else f'{self.percent}%', self.speed_text, self.sub_text

    def _bezel_pixmap(self, p: dict) -> QPixmap:
        w, h = self.width(), self.height()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        key = (w, h, round(dpr, 2), p['edge'], p['muted'], p['ink'])
        if self._bezel_cache is not None and self._bezel_cache[0] == key:
            return self._bezel_cache[1]
        pixmap = QPixmap(max(1, round(w * dpr)), max(1, round(h * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.GlobalColor.transparent)
        bp = QPainter(pixmap)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(w, h)
        cx, cy = w / 2.0, h / 2.0
        scale = side / 240.0
        outer_r = 108.0 * scale
        outer_rect = QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2)
        dash_pen = QPen(parse_color(p['edge']), max(1.0, 1.0 * scale), Qt.PenStyle.CustomDashLine)
        dash_pen.setDashPattern([2.5, 4.5])
        bp.setPen(dash_pen)
        bp.drawEllipse(outer_rect)
        for i in range(40):
            rad = math.radians(i * 9.0)
            r1 = (72.0 if i % 5 == 0 else 76.0) * scale
            r2 = 81.0 * scale
            tick_col = QColor(p['muted'] if i % 5 == 0 else p['ink'])
            tick_col.setAlpha(135 if i % 5 == 0 else 55)
            bp.setPen(QPen(tick_col, (1.4 if i % 5 == 0 else 0.8) * scale))
            bp.drawLine(
                QPointF(cx + r1 * math.cos(rad), cy + r1 * math.sin(rad)),
                QPointF(cx + r2 * math.cos(rad), cy + r2 * math.sin(rad)),
            )
        bp.end()
        self._bezel_cache = (key, pixmap)
        return pixmap

    def _readout_layout(self):
        """Fit each line inside the chord clear of the inner graduation ticks."""
        texts = self._readout_text()
        cache_key = (self.width(), self.height(), self.compact, texts, self.font().key())
        if self._layout_cache is not None and self._layout_cache[0] == cache_key:
            return self._layout_cache[1]
        side = min(self.width(), self.height())
        scale = side / 240.0
        cx, cy = self.width() / 2.0, self.height() / 2.0
        radius = 72.0 * scale - 4.0
        if self.compact:
            specs = ((-27, 13, 'caption', False), (-12, 24, 'title', True), (14, 13, 'caption', False))
            reference = 136.0
        else:
            specs = ((-44, 16, 'caption', False), (-25, 38, 'display', True), (16, 18, 'sm', False), (36, 16, 'caption', False))
            reference = 224.0
        rows = []
        for index, (top, height, role, display) in enumerate(specs):
            top, height = top * side / reference, height * side / reference
            far_y = max(abs(top), abs(top + height))
            width = 2.0 * math.sqrt(max(0.0, radius * radius - far_y * far_y))
            rect = QRectF(cx - width / 2.0, cy + top, width, height)
            weight = QFont.Weight.Bold if index in (1, 2) else (QFont.Weight.DemiBold if index == 0 else QFont.Weight.Normal)
            font = ui_font(TYPE[role] * side / reference, weight, display=display)
            metrics = QFontMetricsF(font, self)
            ratio = min(1.0, (height - 1.0) / max(1.0, metrics.height()))
            if index == 1:
                ratio = min(ratio, (width - 2.0) / max(1.0, metrics.horizontalAdvance(texts[index])))
            if ratio < 1.0:
                font.setPointSizeF(max(1.0, font.pointSizeF() * ratio))
                metrics = QFontMetricsF(font, self)
            value = texts[index]
            if self.compact and index == 0 and metrics.horizontalAdvance(value) > width - 2.0:
                value = {'DOWNLOADING': 'ACTIVE', 'COMPLETED': 'DONE', 'CONNECTING': 'CONNECT'}.get(value, value)
            text = metrics.elidedText(value, Qt.TextElideMode.ElideRight, max(0.0, width - 2.0))
            rows.append((text, rect, font))
        self._layout_cache = (cache_key, rows)
        return rows

    def paintEvent(self, event):
        p = self.tones()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        side = min(self.width(), self.height())
        cx, cy = self.width() / 2.0, self.height() / 2.0
        scale = side / 240.0

        # Blit cached HiDPI outer dashed bezel + 40 graduation ticks
        painter.drawPixmap(0, 0, self._bezel_pixmap(p))

        outer_r = 108.0 * scale
        outer_rect = QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2)

        # Rotating active sweep arc on outer bezel
        if self.active:
            sweep_pen = QPen(QColor(p['accent']), max(1.8, 2.2 * scale))
            sweep_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(sweep_pen)
            qt_start = round((90.0 - self._sweep_deg) * 16)
            painter.drawArc(outer_rect, qt_start, -42 * 16)

        # 8 Orbital Byte-Range Worker Arcs (45 deg each, 7 deg gap => 38 deg arc)
        arc_r = 94.0 * scale
        arc_rect = QRectF(cx - arc_r, cy - arc_r, arc_r * 2, arc_r * 2)
        base_stroke = 8.5 * scale
        track_col = QColor(p['ink'])
        track_col.setAlpha(30 if p['dark'] else 24)

        for i in range(8):
            val = max(0, min(100, self.segments[i]))
            is_hover = (i == self.hovered_seg)
            stroke = base_stroke * (1.24 if is_hover else 1.0)
            # Clockwise from 12 o'clock: Qt angles are CCW from 3 o'clock (90 deg = 12 o'clock)
            start_qt = round((90.0 - (i * 45.0 + 3.5)) * 16)
            max_span_qt = round(-38.0 * 16)

            track_pen = QPen(track_col, stroke)
            track_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(track_pen)
            painter.drawArc(arc_rect, start_qt, max_span_qt)

            if val > 0:
                col_hex = p['error'] if self.failed else (p['success'] if val >= 100 else p['accent'])
                col = QColor(col_hex)
                if is_hover:
                    col = col.lighter(115)
                fill_pen = QPen(col, stroke)
                fill_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(fill_pen)
                fill_span_qt = round(-38.0 * (val / 100.0) * 16)
                painter.drawArc(arc_rect, start_qt, fill_span_qt)

        # Text stays within the inner ticks at every widget/font scale.
        mid_col = p['error'] if self.failed else (p['success'] if self.completed else p['accent'])
        text_colors = (p['error'] if self.failed else p['muted'], p['ink'], mid_col, p['muted'])
        for (text, rect, font), color in zip(self._readout_layout(), text_colors):
            painter.setFont(font)
            painter.setPen(QColor(color))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

        painter.end()


class OscilloscopeGraph(QWidget):
    """60-second live cubic-bezier throughput oscilloscope."""

    def __init__(self, tones, parent=None):
        super().__init__(parent)
        self.tones = tones
        self.samples: list[float] = [0.0] * 60
        self.setFixedHeight(48)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def push(self, bytes_per_sec: float) -> float:
        self.samples.append(max(0.0, float(bytes_per_sec)))
        if len(self.samples) > 60:
            self.samples.pop(0)
        self.update()
        return max(self.samples)

    def paintEvent(self, event):
        p = self.tones()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        if w < 10 or h < 10:
            painter.end()
            return

        grid = QColor(p['ink'])
        grid.setAlpha(24 if p['dark'] else 20)
        painter.setPen(QPen(grid, 1.0))
        painter.drawLine(QPointF(0, h * 0.5), QPointF(w, h * 0.5))

        peak = max(self.samples) if self.samples else 0.0
        scale_max = max(peak * 1.15, 1024.0)
        n = len(self.samples)
        step = w / max(1, n - 1)
        pts = [QPointF(i * step, h - 4.0 - (v / scale_max) * (h - 10.0)) for i, v in enumerate(self.samples)]

        stroke_path = QPainterPath(pts[0])
        for i in range(1, n):
            cx = (pts[i - 1].x() + pts[i].x()) / 2.0
            stroke_path.cubicTo(QPointF(cx, pts[i - 1].y()), QPointF(cx, pts[i].y()), pts[i])

        fill_path = QPainterPath(stroke_path)
        fill_path.lineTo(QPointF(pts[-1].x(), h))
        fill_path.lineTo(QPointF(pts[0].x(), h))
        fill_path.closeSubpath()

        accent = QColor(p['accent'])
        grad = QLinearGradient(0, 0, 0, h)
        top_c = QColor(accent)
        top_c.setAlpha(72 if p['dark'] else 52)
        bot_c = QColor(accent)
        bot_c.setAlpha(0)
        grad.setColorAt(0, top_c)
        grad.setColorAt(1, bot_c)

        painter.fillPath(fill_path, grad)
        painter.setPen(QPen(accent, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(stroke_path)
        painter.end()


class ThrottleBank(QWidget):
    """60s oscilloscope + mechanical hardware speed-cap switch bank (∞ / 25M / 10M / 2M / HOLD)."""

    cap_changed = Signal(int)      # KiB/s (0 = unlimited)
    hold_toggled = Signal(bool)

    PRESETS = (
        ('∞', 0),
        ('25M', 25 * 1024),
        ('10M', 10 * 1024),
        ('2M', 2 * 1024),
    )

    def __init__(self, tones, parent=None):
        super().__init__(parent)
        self.tones = tones
        root = QVBoxLayout(self)
        root.setContentsMargins(SPACE['md'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        root.setSpacing(SPACE['sm'])

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = QLabel('Throughput (60s)')
        title.setObjectName('chronoLabel')
        head.addWidget(title)
        head.addStretch(1)
        self.peak_label = QLabel('Peak 0 B/s')
        self.peak_label.setObjectName('chronoAccent')
        head.addWidget(self.peak_label)
        root.addLayout(head)

        self.graph = OscilloscopeGraph(tones)
        root.addWidget(self.graph)

        row = QHBoxLayout()
        row.setContentsMargins(0, SPACE['xs'], 0, 0)
        row.setSpacing(SPACE['xs'])
        lbl = QLabel('Speed cap')
        lbl.setObjectName('chronoLabel')
        row.addWidget(lbl)
        row.addStretch(1)

        self._cap_buttons: list[tuple[QPushButton, int]] = []
        for text, kib in self.PRESETS:
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setProperty('capSwitch', True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, value=kib: self._select_cap(value))
            row.addWidget(btn)
            self._cap_buttons.append((btn, kib))

        self.hold_btn = QPushButton('Hold')
        self.hold_btn.setCheckable(True)
        self.hold_btn.setProperty('capSwitch', True)
        self.hold_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hold_btn.clicked.connect(lambda checked: self.hold_toggled.emit(checked))
        row.addWidget(self.hold_btn)
        root.addLayout(row)

    def _select_cap(self, kib: int) -> None:
        self.sync_state(kib, False)
        self.cap_changed.emit(kib)

    def sync_state(self, global_limit_kib: int, queue_paused: bool, per_limit_kib: int = 0) -> None:
        self.hold_btn.setChecked(queue_paused)
        unlimited = (not queue_paused) and global_limit_kib == 0 and per_limit_kib == 0
        for btn, kib in self._cap_buttons:
            if kib == 0:
                btn.setChecked(unlimited)
                btn.setToolTip('Turn off speed limits (Unlimited)')
            else:
                btn.setChecked((not queue_paused) and global_limit_kib == kib)
                btn.setToolTip(f'Cap total download speed at {btn.text()}/s')

    def push_speed(self, bytes_per_sec: float) -> None:
        peak = self.graph.push(bytes_per_sec)
        self.peak_label.setText(f'Peak {format_bytes(peak)}/s' if peak > 0 else 'Peak 0 B/s')
