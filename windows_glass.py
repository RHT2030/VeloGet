"""Enable live desktop acrylic on a standard Qt window."""

import ctypes
from ctypes import wintypes
from functools import cache
import sys

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFileDialog, QFrame, QListView, QMenu, QWidget


_WCA_ACCENT_POLICY = 19
_ACCENT_ENABLE_ACRYLICBLURBEHIND = 4
_ACCENT_USE_GRADIENT_COLOR = 2
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_SYSTEMBACKDROP_TYPE = 38
_DWMWA_REDIRECTIONBITMAP_ALPHA = 39
_DWMSBT_TRANSIENTWINDOW = 3

# The composition API expects tint colors in alpha-blue-green-red order.
_DAY_TINT = 0x36FFFFFF
_NIGHT_TINT = 0x63221C13


class _HighContrast(ctypes.Structure):
    _fields_ = [('size', wintypes.UINT), ('flags', wintypes.DWORD), ('scheme', wintypes.LPWSTR)]


class _AccentPolicy(ctypes.Structure):
    _fields_ = [
        ('state', ctypes.c_int),
        ('flags', ctypes.c_int),
        ('gradient_color', wintypes.DWORD),
        ('animation_id', ctypes.c_int),
    ]


class _CompositionAttribute(ctypes.Structure):
    _fields_ = [
        ('attribute', ctypes.c_int),
        ('data', ctypes.c_void_p),
        ('size', ctypes.c_size_t),
    ]


@cache
def _composition_functions():
    if sys.platform != 'win32':
        return None
    build = sys.getwindowsversion().build
    if build < 17134:
        return None
    try:
        set_composition = getattr(ctypes.WinDLL('user32'), 'SetWindowCompositionAttribute', None)
        set_dwm = ctypes.WinDLL('dwmapi').DwmSetWindowAttribute
    except (AttributeError, OSError):
        return None
    if set_composition is not None:
        set_composition.argtypes = (wintypes.HWND, ctypes.POINTER(_CompositionAttribute))
        set_composition.restype = wintypes.BOOL
    elif build < 26100:
        return None
    set_dwm.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    set_dwm.restype = ctypes.HRESULT
    return set_composition, set_dwm


def transparency_enabled():
    if sys.platform != 'win32':
        return False
    import winreg

    contrast = _HighContrast()
    contrast.size = ctypes.sizeof(contrast)
    if ctypes.windll.user32.SystemParametersInfoW(0x42, contrast.size, ctypes.byref(contrast), 0):
        if contrast.flags & 1:
            return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
        ) as settings:
            value, _ = winreg.QueryValueEx(settings, 'EnableTransparency')
    except OSError:
        return True
    return bool(value)


def prepare_system_glass(window) -> bool:
    """Set up the alpha channel before Qt creates the native window."""
    if QGuiApplication.platformName() != 'windows' or _composition_functions() is None:
        return False
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    return True


def configure_system_glass(window, *, dark=False) -> bool:
    """Apply the native blur and tint to the prepared window."""
    if (not window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            or QGuiApplication.platformName() != 'windows'):
        return False
    functions = _composition_functions()
    if functions is None:
        return False
    set_composition, set_dwm = functions
    hwnd = int(window.winId())
    dark_caption = wintypes.BOOL(dark)
    set_dwm(hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark_caption),
            ctypes.sizeof(dark_caption))
    if not transparency_enabled():
        backdrop = ctypes.c_int(1)
        set_dwm(hwnd, _DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(backdrop), ctypes.sizeof(backdrop))
        if set_composition is not None:
            accent = _AccentPolicy()
            composition = _CompositionAttribute(
                _WCA_ACCENT_POLICY, ctypes.addressof(accent), ctypes.sizeof(accent),
            )
            set_composition(hwnd, ctypes.byref(composition))
        return False
    # Windows 11 24H2 can use the alpha from Qt's raster backing store.
    if sys.getwindowsversion().build >= 26100:
        use_alpha = wintypes.BOOL(True)
        backdrop = ctypes.c_int(_DWMSBT_TRANSIENTWINDOW)
        if set_dwm(hwnd, _DWMWA_REDIRECTIONBITMAP_ALPHA, ctypes.byref(use_alpha),
                   ctypes.sizeof(use_alpha)) >= 0:
            if set_dwm(hwnd, _DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(backdrop),
                       ctypes.sizeof(backdrop)) >= 0:
                return True
            use_alpha.value = False
            set_dwm(hwnd, _DWMWA_REDIRECTIONBITMAP_ALPHA, ctypes.byref(use_alpha),
                    ctypes.sizeof(use_alpha))

    if set_composition is None:
        return False
    # On earlier Windows builds the accent policy can composite Qt's alpha.
    accent = _AccentPolicy(
        _ACCENT_ENABLE_ACRYLICBLURBEHIND,
        _ACCENT_USE_GRADIENT_COLOR,
        _NIGHT_TINT if dark else _DAY_TINT,
        0,
    )
    composition = _CompositionAttribute(
        _WCA_ACCENT_POLICY, ctypes.addressof(accent), ctypes.sizeof(accent),
    )
    return bool(set_composition(hwnd, ctypes.byref(composition)))


class _DialogScrim(QWidget):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.tint = QColor()
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(event.rect(), self.tint)
        painter.end()


class DialogMaterial(QObject):
    """Give Wayline-owned dialogs the same Windows backdrop and caption."""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self._installed = False
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._installed = True
        owner.destroyed.connect(self.detach)

    def detach(self):
        if self._installed:
            self._installed = False
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)

    def _owns(self, widget):
        while widget is not None:
            if widget is self.owner or getattr(widget, '_orbit_owner', None) is self.owner:
                return True
            widget = widget.parentWidget()
        return False

    def _tones(self, widget):
        while widget is not None:
            preview = getattr(widget, 'preview_tones', None)
            if preview is not None:
                return preview
            widget = widget.parentWidget()
        return self.owner.surface.tones

    def _prepare_combo(self, combo):
        from theme import ComboPopupDelegate, control_palette

        view = combo.view()
        if not isinstance(combo.itemDelegate(), ComboPopupDelegate):
            combo.setItemDelegate(ComboPopupDelegate(combo, lambda: self._tones(combo)))
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        if isinstance(view, QListView):
            view.setUniformItemSizes(True)
            view.setSpacing(0)
        view.setPalette(control_palette(self._tones(combo)))
        view.viewport().setAutoFillBackground(False)
        popup = view.window()
        if popup.objectName() != 'orbitPopup':
            popup.setObjectName('orbitPopup')
            popup._orbit_source = combo
            popup.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            if isinstance(popup, QFrame):
                popup.setFrameShape(QFrame.Shape.NoFrame)
        self._sync_popup(popup)

    def _sync_popup(self, widget):
        from theme import control_palette, popup_styles

        source = getattr(widget, '_orbit_source', widget)
        tones = self._tones(source)
        widget.setPalette(control_palette(tones))
        # A Windows combo owns a separate popup HWND. Compositing a second
        # backdrop here can erase its fill and reveal the transfer text below.
        sheet = popup_styles(tones)
        if widget.styleSheet() != sheet:
            widget.setStyleSheet(sheet)

    def _sync(self, widget):
        from theme import control_palette

        tones = self._tones(widget)
        widget.setPalette(control_palette(tones))
        active = configure_system_glass(widget, dark=tones['dark'])
        scrim = getattr(widget, '_orbit_scrim', None)
        if scrim is None:
            scrim = widget._orbit_scrim = _DialogScrim(widget)
            scrim.lower()
        scrim.setGeometry(widget.rect())
        scrim.tint = QColor(tones['material'] if active else tones['base'])
        if active:
            scrim.tint.setAlpha(194 + round(tones['frost'] * .47))
        scrim.show()
        scrim.update()
        if widget.property('orbitGlass') != active:
            widget.setProperty('orbitGlass', active)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        widget.update()

    def sync_visible(self):
        from theme import control_palette

        self.owner.setPalette(control_palette(self.owner.surface.tones))
        for combo in self.owner.findChildren(QComboBox):
            self._prepare_combo(combo)
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QDialog) and not isinstance(widget, QFileDialog) and widget.isVisible() and self._owns(widget):
                self._sync(widget)
            elif isinstance(widget, QMenu) and widget.isVisible() and self._owns(widget):
                self._sync_popup(widget)

    _WATCHED_EVENTS = frozenset({
        QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.Show,
        QEvent.Type.Resize, QEvent.Type.DynamicPropertyChange, QEvent.Type.WindowActivate,
    })

    def eventFilter(self, target, event):
        kind = event.type()
        if kind not in self._WATCHED_EVENTS:
            return False
        if isinstance(target, QComboBox) and kind in {QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.Show}:
            if self._owns(target):
                self._prepare_combo(target)
        elif isinstance(target, QMenu) and self._owns(target):
            if kind in {QEvent.Type.Polish, QEvent.Type.Show}:
                self._sync_popup(target)
        elif (isinstance(target, QWidget) and target.objectName() == 'orbitPopup'
              and kind == QEvent.Type.Show and self._owns(target)):
            self._sync_popup(target)
        if event.type() in {QEvent.Type.Polish, QEvent.Type.Show, QEvent.Type.Resize, QEvent.Type.DynamicPropertyChange} and isinstance(target, QDialog):
            if not isinstance(target, QFileDialog) and self._owns(target):
                if event.type() == QEvent.Type.Polish:
                    if prepare_system_glass(target):
                        target.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
                elif event.type() == QEvent.Type.Show:
                    self._sync(target)
                elif event.type() == QEvent.Type.Resize:
                    scrim = getattr(target, '_orbit_scrim', None)
                    if scrim is not None:
                        scrim.setGeometry(target.rect())
                elif event.propertyName() == b'orbitPreviewMode' and target.isVisible():
                    self._sync(target)
        return False
