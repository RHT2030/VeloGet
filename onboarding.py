"""Interactive step-by-step browser & extension onboarding wizard with live sync status and visual flashes."""

from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from theme import SPACE, parse_color, ui_font


class VisualGuideCanvas(QWidget):
    """Animated step illustration with pulsing callout highlights."""

    def __init__(self, tones_fn: Callable[[], dict], parent=None):
        super().__init__(parent)
        self._tones = tones_fn
        self._step = 0
        self._browser = 'chromium'
        self._synced = False
        self._phase = 0.0
        self.setFixedHeight(148)
        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._tick)

    def configure(self, *, step: int, browser: str, synced: bool) -> None:
        self._step = step
        self._browser = browser
        self._synced = synced
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self):
        if not self.isVisible():
            self._timer.stop()
            return
        self._phase = (self._phase + 0.16) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event):
        p = self._tones()
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = float(self.width()), float(self.height())
            pulse = 0.5 + 0.5 * math.sin(self._phase)  # 0..1 smooth flash wave

            card_bg = parse_color(p['material'])
            border = parse_color(p['edge'])
            accent = parse_color(p['accent'])
            ok_col = parse_color(p['success'])
            ink = parse_color(p['ink'])
            muted = parse_color(p['muted'])

            outer = QRectF(4, 4, w - 8, h - 8)
            painter.setPen(QPen(border, 1.2))
            painter.setBrush(card_bg)
            painter.drawRoundedRect(outer, 12, 12)

            # Simulated browser toolbar header strip
            bar_rect = QRectF(14, 14, w - 28, 28)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_color(p['field_base']))
            painter.drawRoundedRect(bar_rect, 7, 7)

            # Window dots
            for i in range(3):
                dot_c = QColor(muted)
                dot_c.setAlpha(110)
                painter.setBrush(dot_c)
                painter.drawEllipse(QPointF(26 + i * 11, 28), 3.2, 3.2)

            addr_rect = QRectF(66, 18, w - 90, 20)
            painter.setBrush(parse_color(p['raised']))
            painter.drawRoundedRect(addr_rect, 5, 5)
            painter.setPen(ink)
            painter.setFont(ui_font(9, QFont.Weight.DemiBold))
            if self._browser == 'firefox':
                addr_text = 'about:debugging#/runtime/this-firefox'
            else:
                addr_text = 'chrome://extensions'
            painter.drawText(addr_rect.adjusted(10, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, addr_text)

            if self._step == 0:
                # Welcome & zero-config IDM takeover diagram
                box_w = min(215.0, max(150.0, (w - 96.0) * 0.5))
                left = QRectF(24, 56, box_w, 72)
                right = QRectF(w - 24 - box_w, 56, box_w, 72)
                self._draw_box(painter, left, p, 'Browser Link Click', 'Subtitles, ISOs, Video', False, pulse, accent)
                self._draw_box(painter, right, p, 'VeloGet Desktop', 'Parallel + Strictly Owned', True, pulse, ok_col)
                mid_y = 92.0
                painter.setPen(QPen(accent, 2.2))
                painter.drawLine(QPointF(left.right() + 10, mid_y), QPointF(right.left() - 14, mid_y))
                arrow = QPainterPath(QPointF(right.left() - 18, mid_y - 5))
                arrow.lineTo(QPointF(right.left() - 10, mid_y))
                arrow.lineTo(QPointF(right.left() - 18, mid_y + 5))
                painter.drawPath(arrow)
            elif self._step == 1:
                # Visual highlight with flashing ring on Developer mode + Load unpacked
                if self._browser == 'firefox':
                    btn1 = QRectF(26, 58, w - 52, 68)
                    self._draw_box(
                        painter, btn1, p,
                        '1. Click "Load Temporary Add-on…"',
                        'Select manifest.json inside Browser Extensions\\Firefox',
                        True, pulse, accent,
                    )
                else:
                    left = QRectF(24, 58, (w - 64) * 0.48, 68)
                    right = QRectF(left.right() + 16, 58, (w - 64) * 0.52, 68)
                    self._draw_box(painter, left, p, '1. Developer mode  [ON]', 'Top-right switch in chrome://extensions', True, pulse, accent)
                    self._draw_box(painter, right, p, '2. Load unpacked', 'Choose Browser Extensions\\Chromium', True, pulse, accent)
            elif self._step == 2:
                # Live auto-sync visual pulse
                cx, cy = w / 2.0, 86.0
                glow_col = QColor(ok_col if self._synced else accent)
                ring_r = 20.0 + (7.0 * pulse if not self._synced else 3.0)
                ring_col = QColor(glow_col)
                ring_col.setAlpha(round(190 - 110 * pulse))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(ring_col, 2.6))
                painter.drawEllipse(QPointF(cx, cy), ring_r, ring_r)

                core_col = QColor(glow_col)
                core_col.setAlpha(45 if self._synced else 30)
                painter.setBrush(core_col)
                painter.setPen(QPen(glow_col, 2.0))
                painter.drawEllipse(QPointF(cx, cy), 16.0, 16.0)

                painter.setPen(glow_col)
                painter.setFont(ui_font(10.5, QFont.Weight.Bold))
                painter.drawText(
                    QRectF(cx - 20, cy - 12, 40, 24),
                    Qt.AlignmentFlag.AlignCenter,
                    'OK' if self._synced else '...',
                )
                painter.setPen(ink if self._synced else muted)
                painter.setFont(ui_font(9, QFont.Weight.DemiBold))
                msg = (
                    'Synced automatically! Extension connected to VeloGet 2.0.2'
                    if self._synced else
                    'Listening on 127.0.0.1:8769 — load the extension to auto-sync…'
                )
                painter.drawText(QRectF(18, 118, w - 36, 20), Qt.AlignmentFlag.AlignCenter, msg)
            else:
                # Ready & strict cancel guarantee
                left = QRectF(24, 58, (w - 64) * 0.48, 68)
                right = QRectF(left.right() + 16, 58, (w - 64) * 0.52, 68)
                self._draw_box(painter, left, p, 'Download Clicked → VeloGet', 'Prompt pops cleanly; Chrome stays clear', True, pulse, ok_col)
                self._draw_box(painter, right, p, 'Cancel → Stopped Everywhere', 'Never leaks back to browser downloads', False, pulse, accent)
        finally:
            painter.end()

    @staticmethod
    def _draw_box(painter, rect: QRectF, p: dict, title: str, sub: str, highlighted: bool, pulse: float, hi_col: QColor):
        bg = parse_color(p['raised'])
        if highlighted:
            ring = QColor(hi_col)
            ring.setAlpha(round(110 + 135 * pulse))
            painter.setPen(QPen(ring, 2.2))
        else:
            painter.setPen(QPen(parse_color(p['edge']), 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 9, 9)
        title_font = ui_font(9.5, QFont.Weight.Bold)
        sub_font = ui_font(8.5, QFont.Weight.Normal)
        title_rect = rect.adjusted(10, 8, -10, -28)
        sub_rect = rect.adjusted(10, 32, -10, -8)
        painter.setPen(parse_color(p['ink']))
        painter.setFont(title_font)
        title_text = QFontMetricsF(title_font).elidedText(title, Qt.TextElideMode.ElideRight, max(20.0, title_rect.width()))
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignVCenter, title_text)
        painter.setPen(parse_color(p['muted']))
        painter.setFont(sub_font)
        sub_text = QFontMetricsF(sub_font).elidedText(sub, Qt.TextElideMode.ElideRight, max(20.0, sub_rect.width()))
        painter.drawText(sub_rect, Qt.AlignmentFlag.AlignVCenter, sub_text)


class OnboardingDialog(QDialog):
    """Step-by-step first-run guide for installing, syncing, and using VeloGet with your browser."""

    def __init__(
        self,
        tones_fn: Callable[[], dict],
        icon_path,
        *,
        is_synced_fn: Callable[[], bool],
        open_extension_fn: Callable[[str], None],
        token_provider: Callable[[], str],
        on_start_bridge_fn: Callable[[], None] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._tones = tones_fn
        self._is_synced = is_synced_fn
        self._open_extension = open_extension_fn
        self._token_provider = token_provider
        self._on_start_bridge = on_start_bridge_fn
        self._browser = 'chromium'
        self._step = 0
        self._flash_phase = 0

        self.setWindowTitle('Welcome to VeloGet 2.0 — Browser Setup Guide')
        self.setWindowIcon(QIcon(str(icon_path)))
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACE['xxl'], SPACE['xl'], SPACE['xxl'], SPACE['xl'])
        root.setSpacing(SPACE['md'])

        header = QHBoxLayout()
        header.setSpacing(SPACE['md'])
        icon_lbl = QLabel()
        icon_lbl.setPixmap(QIcon(str(icon_path)).pixmap(44, 44))
        icon_lbl.setFixedSize(44, 44)
        header.addWidget(icon_lbl)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_lbl = QLabel('Quick Browser Setup (1 Minute)')
        title_lbl.setObjectName('dialogTitle')
        sub_lbl = QLabel('Keep this guide open to pair one browser within five minutes. Reopen it to pair again.')
        sub_lbl.setObjectName('dialogNote')
        sub_lbl.setWordWrap(True)
        title_col.addWidget(title_lbl)
        title_col.addWidget(sub_lbl)
        header.addLayout(title_col, 1)
        root.addLayout(header)

        # Step indicator row
        step_row = QHBoxLayout()
        step_row.setSpacing(SPACE['xs'])
        self._step_pills: list[QLabel] = []
        for idx, text in enumerate(('1. Browser', '2. Install Extension', '3. Auto-Sync', '4. Ready')):
            pill = QLabel(text)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setMargin(5)
            step_row.addWidget(pill, 1)
            self._step_pills.append(pill)
        root.addLayout(step_row)

        self.visual = VisualGuideCanvas(tones_fn, self)
        root.addWidget(self.visual)

        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)

        # Page 0: Choose Browser
        p0 = QWidget()
        l0 = QVBoxLayout(p0)
        l0.setContentsMargins(0, SPACE['xs'], 0, SPACE['xs'])
        l0.setSpacing(SPACE['sm'])
        intro = QLabel(
            'Choose your browser below. VeloGet captures movies, subtitles (.srt/.vtt), ISOs, '
            'archives, and documents directly from your browser — and cancelling stops it completely.'
        )
        intro.setWordWrap(True)
        l0.addWidget(intro)
        b_row = QHBoxLayout()
        self._browser_group = QButtonGroup(self)
        self.chrome_btn = QPushButton('Chrome / Edge / Brave (Recommended)')
        self.chrome_btn.setCheckable(True)
        self.chrome_btn.setChecked(True)
        self.firefox_btn = QPushButton('Mozilla Firefox')
        self.firefox_btn.setCheckable(True)
        for bid, btn in ((0, self.chrome_btn), (1, self.firefox_btn)):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._browser_group.addButton(btn, bid)
            b_row.addWidget(btn, 1)
        self.chrome_btn.clicked.connect(lambda: self._select_browser('chromium'))
        self.firefox_btn.clicked.connect(lambda: self._select_browser('firefox'))
        l0.addLayout(b_row)
        self.pages.addWidget(p0)

        # Page 1: Install Extension (flashing action buttons!)
        p1 = QWidget()
        l1 = QVBoxLayout(p1)
        l1.setContentsMargins(0, SPACE['xs'], 0, SPACE['xs'])
        l1.setSpacing(SPACE['sm'])
        self.install_text = QLabel('')
        self.install_text.setWordWrap(True)
        l1.addWidget(self.install_text)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(SPACE['sm'])
        self.copy_ext_url_btn = QPushButton('1. Copy chrome://extensions')
        self.copy_ext_url_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_ext_url_btn.clicked.connect(self._copy_browser_extensions_url)
        self.open_folder_btn = QPushButton('2. Open Chromium Extension Folder')
        self.open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_folder_btn.clicked.connect(self._open_target_extension_folder)
        btn_row.addWidget(self.copy_ext_url_btn, 1)
        btn_row.addWidget(self.open_folder_btn, 1)
        l1.addLayout(btn_row)
        self.copy_feedback = QLabel('')
        self.copy_feedback.setObjectName('chronoOk')
        self.copy_feedback.hide()
        l1.addWidget(self.copy_feedback)
        self.pages.addWidget(p1)

        # Page 2: Auto-Sync Check
        p2 = QWidget()
        l2 = QVBoxLayout(p2)
        l2.setContentsMargins(0, SPACE['xs'], 0, SPACE['xs'])
        l2.setSpacing(SPACE['sm'])
        self.sync_status_lbl = QLabel('')
        self.sync_status_lbl.setWordWrap(True)
        l2.addWidget(self.sync_status_lbl)

        sync_actions = QHBoxLayout()
        self.recheck_btn = QPushButton('Check connection now')
        self.recheck_btn.clicked.connect(self._poll_sync)
        self.manual_toggle_btn = QPushButton('Manual token (advanced)…')
        self.manual_toggle_btn.setCheckable(True)
        self.manual_toggle_btn.toggled.connect(self._toggle_manual_token)
        sync_actions.addWidget(self.recheck_btn)
        sync_actions.addWidget(self.manual_toggle_btn)
        l2.addLayout(sync_actions)

        self.manual_box = QWidget()
        ml = QHBoxLayout(self.manual_box)
        ml.setContentsMargins(0, 0, 0, 0)
        self.token_edit = QLineEdit(token_provider())
        self.token_edit.setReadOnly(True)
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        copy_tok_btn = QPushButton('Copy token')
        copy_tok_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.token_edit.text()))
        ml.addWidget(self.token_edit, 1)
        ml.addWidget(copy_tok_btn)
        self.manual_box.hide()
        l2.addWidget(self.manual_box)
        self.pages.addWidget(p2)

        # Page 3: Ready
        p3 = QWidget()
        l3 = QVBoxLayout(p3)
        l3.setContentsMargins(0, SPACE['xs'], 0, SPACE['xs'])
        l3.setSpacing(SPACE['sm'])
        ready = QLabel(
            'You are all set!\n\n'
            '• Clicking any download (.srt, .vtt, .iso, .zip, .mp4, .exe) automatically hands it to VeloGet.\n'
            '• VeloGet opens Download File Info cleanly. Cancelling cancels it everywhere (never drops to Chrome).\n'
            '• For video sites, click the VeloGet extension icon -> Enable video picker to pick qualities & subtitles.'
        )
        ready.setWordWrap(True)
        l3.addWidget(ready)
        self.pages.addWidget(p3)

        # Navigation buttons
        nav = QHBoxLayout()
        self.skip_btn = QPushButton('Skip guide')
        self.skip_btn.clicked.connect(self.accept)
        self.back_btn = QPushButton('Back')
        self.back_btn.clicked.connect(lambda: self._go(self._step - 1))
        self.next_btn = QPushButton('Next  →')
        self.next_btn.setObjectName('primary')
        self.next_btn.setDefault(True)
        self.next_btn.clicked.connect(self._advance)
        nav.addWidget(self.skip_btn)
        nav.addStretch(1)
        nav.addWidget(self.back_btn)
        nav.addWidget(self.next_btn)
        root.addLayout(nav)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(400)
        self._poll_timer.timeout.connect(self._poll_sync)

        self._select_browser('chromium')
        self._go(0)

    def _select_browser(self, family: str) -> None:
        self._browser = family
        self.chrome_btn.setChecked(family == 'chromium')
        self.firefox_btn.setChecked(family == 'firefox')
        if family == 'firefox':
            self.install_text.setText(
                '1. Open Firefox and paste  about:debugging#/runtime/this-firefox  in the address bar.\n'
                '2. Click "This Firefox" -> "Load Temporary Add-on…".\n'
                '3. Open the Firefox extension folder below and choose manifest.json.\n'
                '   VeloGet pairs automatically as soon as it loads!'
            )
            self.copy_ext_url_btn.setText('1. Copy about:debugging link')
            self.open_folder_btn.setText('2. Open Firefox Extension Folder')
        else:
            self.install_text.setText(
                '1. Open Chrome / Edge and paste  chrome://extensions  in the address bar.\n'
                '2. Turn ON  Developer mode  in the top-right corner.\n'
                '3. Click  Load unpacked  and select the Chromium folder opened below.\n'
                '   VeloGet syncs automatically with zero token copy-paste!'
            )
            self.copy_ext_url_btn.setText('1. Copy chrome://extensions')
            self.open_folder_btn.setText('2. Open Chromium Extension Folder')
        self._refresh_visual()

    def _copy_browser_extensions_url(self) -> None:
        url = 'about:debugging#/runtime/this-firefox' if self._browser == 'firefox' else 'chrome://extensions'
        QApplication.clipboard().setText(url)
        self.copy_feedback.setText(f'Copied "{url}" to clipboard — paste it in your browser address bar and press Enter.')
        self.copy_feedback.show()

    def _open_target_extension_folder(self) -> None:
        family = 'Firefox' if self._browser == 'firefox' else 'Chromium'
        self._open_extension(family)

    def _toggle_manual_token(self, checked: bool) -> None:
        if checked:
            self.token_edit.setText(self._token_provider())
        self.manual_box.setVisible(checked)

    def _poll_sync(self) -> None:
        if self._on_start_bridge is not None and not self._is_synced():
            self._on_start_bridge()
        synced = self._is_synced()
        self._flash_phase = (self._flash_phase + 1) % 2
        if synced:
            self.sync_status_lbl.setText(
                'Connected & synced! Your browser extension paired automatically with VeloGet 2.0.2.'
            )
            self.sync_status_lbl.setStyleSheet(f'color: {self._tones()["success"]}; font-weight: 700;')
        else:
            self.sync_status_lbl.setText(
                'Waiting for your browser extension to connect… Once you click Load unpacked in Step 2, '
                'VeloGet detects and syncs it here automatically.'
            )
            self.sync_status_lbl.setStyleSheet('')
        self._refresh_action_flash(synced)
        self._refresh_visual()

    def _refresh_action_flash(self, synced: bool) -> None:
        p = self._tones()
        accent = p['accent']
        success = p['success']
        pulse_border = f'2px solid {accent}' if self._flash_phase == 0 else f'2px solid {p["ink"]}'
        self.copy_ext_url_btn.setStyleSheet(
            f'border: {pulse_border};' if self._step == 1 and not self.copy_feedback.isVisible() else ''
        )
        self.open_folder_btn.setStyleSheet(
            f'border: {pulse_border};' if self._step == 1 and self.copy_feedback.isVisible() else ''
        )
        self.recheck_btn.setStyleSheet(
            f'border: 2px solid {success};' if self._step == 2 and synced else ''
        )

    def _refresh_visual(self) -> None:
        self.visual.configure(step=self._step, browser=self._browser, synced=self._is_synced())

    def _go(self, index: int) -> None:
        self._step = max(0, min(3, index))
        self.pages.setCurrentIndex(self._step)
        self.back_btn.setEnabled(self._step > 0)
        self.next_btn.setText('Finish && Start Using VeloGet' if self._step == 3 else 'Next  →')
        p = self._tones()
        for i, pill in enumerate(self._step_pills):
            if i == self._step:
                pill.setStyleSheet(
                    f'background: {p["selected"]}; border: 1px solid {p["accent"]}; '
                    f'color: {p["ink"]}; border-radius: 6px; font-weight: 700;'
                )
            elif i < self._step:
                pill.setStyleSheet(
                    f'background: transparent; border: 1px solid {p["success"]}; '
                    f'color: {p["success"]}; border-radius: 6px; font-weight: 600;'
                )
            else:
                pill.setStyleSheet(
                    f'background: transparent; border: 1px solid {p["edge"]}; '
                    f'color: {p["muted"]}; border-radius: 6px;'
                )
        if self._step == 2 and not self._poll_timer.isActive():
            self._poll_timer.start()
        elif self._step != 2 and self._poll_timer.isActive():
            self._poll_timer.stop()
        self._poll_sync()

    def _advance(self) -> None:
        if self._step < 3:
            self._go(self._step + 1)
        else:
            self.accept()

    def closeEvent(self, event):
        self._poll_timer.stop()
        self.visual._timer.stop()
        super().closeEvent(event)

    def done(self, result):
        self._poll_timer.stop()
        self.visual._timer.stop()
        super().done(result)
