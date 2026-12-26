"""Chronograph IV glass surfaces, 4 Calibre Editions, controls, and transfer delegates."""

from pathlib import Path
import re

from PySide6.QtCore import QLineF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QFrame, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QWidget


SPACE = {'xs': 4, 'sm': 8, 'md': 12, 'lg': 16, 'xl': 20, 'xxl': 24}
RADIUS = {'sm': 6, 'md': 8, 'lg': 12, 'xl': 16}
TYPE = {'caption': 8.5, 'sm': 9, 'body': 10, 'subhead': 11, 'title': 14, 'display': 22}

UI_FONT_FAMILIES = ('Segoe UI Variable Text', 'Segoe UI')
DISPLAY_FONT_FAMILIES = ('Segoe UI Variable Display', 'Segoe UI')
UI_FONT_CSS = '"Segoe UI Variable Text", "Segoe UI", sans-serif'
DISPLAY_FONT_CSS = '"Segoe UI Variable Display", "Segoe UI", sans-serif'


def ui_font(size: float, weight=QFont.Weight.Normal, *, display: bool = False) -> QFont:
    """Return the modern UI or display QFont configured for VeloGet."""
    font = QFont()
    font.setFamilies(list(DISPLAY_FONT_FAMILIES if display else UI_FONT_FAMILIES))
    font.setPointSizeF(size)
    font.setWeight(weight)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


CALIBRE_EDITIONS = {
    'ObsidianVermilion': {
        'label': 'Obsidian Vermilion',
        'dark': {
            'base': '#0d0f16', 'material': '#151923', 'popup': '#161b26', 'raised': '#1c2230',
            'field_base': '#121620', 'button_base': '#1d2433', 'ink': '#f2f6f8', 'muted': '#a7b2c4',
            'disabled': '#6c778b', 'accent': '#ff5a36', 'accent2': '#f5b041', 'on_accent': '#ffffff',
            'primary_hover': '#ff7354', 'primary_pressed': '#e04523', 'row_selected': '#2b2429',
        },
        'light': {
            'base': '#f3f2f5', 'material': '#f9f8fb', 'popup': '#fdfbff', 'raised': '#ffffff',
            'field_base': '#ffffff', 'button_base': '#ffffff', 'ink': '#12141a', 'muted': '#50586a',
            'disabled': '#8890a0', 'accent': '#d93818', 'accent2': '#d97706', 'on_accent': '#ffffff',
            'primary_hover': '#ea4828', 'primary_pressed': '#b82c10', 'row_selected': '#fce8e4',
        },
    },
    'WarmBrass': {
        'label': 'Warm Brass',
        'dark': {
            'base': '#14100d', 'material': '#1f1914', 'popup': '#221c17', 'raised': '#29221c',
            'field_base': '#191410', 'button_base': '#2b231d', 'ink': '#fdf6ee', 'muted': '#cbb79f',
            'disabled': '#857463', 'accent': '#e69d45', 'accent2': '#f4c97e', 'on_accent': '#1b140d',
            'primary_hover': '#f0ae5d', 'primary_pressed': '#cb8430', 'row_selected': '#33281d',
        },
        'light': {
            'base': '#f7f2ea', 'material': '#fbf7f0', 'popup': '#fdfbff', 'raised': '#fffdf9',
            'field_base': '#ffffff', 'button_base': '#fffdf9', 'ink': '#211a14', 'muted': '#635445',
            'disabled': '#968777', 'accent': '#b86410', 'accent2': '#d97706', 'on_accent': '#ffffff',
            'primary_hover': '#cc731a', 'primary_pressed': '#9a520b', 'row_selected': '#f5e7d5',
        },
    },
    'TitaniumIce': {
        'label': 'Titanium Ice',
        'dark': {
            'base': '#0b111c', 'material': '#121a2a', 'popup': '#141e30', 'raised': '#19253b',
            'field_base': '#0f1624', 'button_base': '#1a2740', 'ink': '#f2f6f8', 'muted': '#9cb5d1',
            'disabled': '#667a94', 'accent': '#38bdf8', 'accent2': '#818cf8', 'on_accent': '#071320',
            'primary_hover': '#5ccbfa', 'primary_pressed': '#1ea3df', 'row_selected': '#1b2f49',
        },
        'light': {
            'base': '#eef4fb', 'material': '#f5f9fe', 'popup': '#fdfbff', 'raised': '#ffffff',
            'field_base': '#ffffff', 'button_base': '#ffffff', 'ink': '#0f172a', 'muted': '#475569',
            'disabled': '#8190a4', 'accent': '#0284c7', 'accent2': '#4f46e5', 'on_accent': '#ffffff',
            'primary_hover': '#0ea5e9', 'primary_pressed': '#0369a1', 'row_selected': '#dfeefc',
        },
    },
    'EmeraldCalibre': {
        'label': 'Emerald Calibre',
        'dark': {
            'base': '#0a1413', 'material': '#101e1c', 'popup': '#122220', 'raised': '#172b28',
            'field_base': '#0d1918', 'button_base': '#182e2b', 'ink': '#f2f6f8', 'muted': '#96cbbd',
            'disabled': '#60867d', 'accent': '#10b981', 'accent2': '#2dd4bf', 'on_accent': '#032219',
            'primary_hover': '#34d399', 'primary_pressed': '#059669', 'row_selected': '#16352e',
        },
        'light': {
            'base': '#edf7f4', 'material': '#f4fbf8', 'popup': '#fdfbff', 'raised': '#ffffff',
            'field_base': '#ffffff', 'button_base': '#ffffff', 'ink': '#052e27', 'muted': '#2a5f55',
            'disabled': '#749890', 'accent': '#059669', 'accent2': '#0d9488', 'on_accent': '#ffffff',
            'primary_hover': '#10b981', 'primary_pressed': '#047857', 'row_selected': '#dbf3ea',
        },
    },
}


_RGBA_RE = re.compile(r'rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)\Z', re.I)


def parse_color(value) -> QColor:
    """Parse hex strings, QColors, or CSS rgba(r, g, b, a) strings into a valid QColor."""
    if isinstance(value, QColor):
        return QColor(value)
    if isinstance(value, str):
        match = _RGBA_RE.fullmatch(value.strip())
        if match:
            r, g, b = int(match[1]), int(match[2]), int(match[3])
            raw_a = float(match[4])
            a = round(raw_a * 255) if raw_a <= 1.0 and '.' in match[4] else round(raw_a)
            return QColor(r, g, b, max(0, min(255, a)))
    return QColor(value)


def _tint(color, alpha):
    tint = parse_color(color)
    tint.setAlpha(alpha)
    return tint


def rgba(color, alpha):
    c = parse_color(color)
    return f'rgba({c.red()}, {c.green()}, {c.blue()}, {alpha})'


def colors(appearance, frost=72, edition='ObsidianVermilion'):
    dark = appearance in ('dark', 'night') or (
        appearance == 'system' and QGuiApplication.instance() is not None
        and QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    )
    ed_key = edition if edition in CALIBRE_EDITIONS else 'ObsidianVermilion'
    spec = CALIBRE_EDITIONS[ed_key]['dark' if dark else 'light']
    ink = spec['ink']
    material = spec['material']
    accent = spec['accent']
    return {
        'dark': dark,
        'edition': ed_key,
        'frost': max(0, min(100, frost)),
        'base': spec['base'],
        'popup': spec['popup'],
        'raised': spec['raised'],
        'field_base': spec['field_base'],
        'button_base': spec['button_base'],
        'material': material,
        'ink': ink,
        'muted': spec['muted'],
        'disabled': spec['disabled'],
        'accent': accent,
        'accent2': spec['accent2'],
        'on_accent': spec['on_accent'],
        'primary': accent,
        'primary_ink': spec['on_accent'],
        'primary_hover': spec['primary_hover'],
        'primary_pressed': spec['primary_pressed'],
        'focus': accent,
        'field': rgba(spec['field_base'], 224 if dark else 235),
        'button': rgba(spec['button_base'], 212 if dark else 205),
        'button_hover': rgba(spec['raised'], 240 if dark else 248),
        'button_pressed': rgba(spec['row_selected'], 245),
        'stepper': rgba('#a9bbc6' if dark else '#e2e6ee', 24 if dark else 145),
        'stepper_hover': rgba('#c0cbd7' if dark else '#d2d8e4', 46 if dark else 225),
        'disabled_surface': rgba(material, 145),
        'edge': rgba(ink, 42 if dark else 48),
        'line': rgba(ink, 24 if dark else 28),
        'hover': rgba(ink, 20 if dark else 14),
        'selected': rgba(accent, 52 if dark else 34),
        'row_selected': spec['row_selected'],
        'success': '#34d399' if dark else '#059669',
        'error': '#fb7185' if dark else '#dc2626',
        'warning': '#fbbf24' if dark else '#b45309',
    }


def control_palette(p):
    """Keep native subcontrols and transient editors in the chosen appearance."""
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: p['base'], QPalette.ColorRole.WindowText: p['ink'],
        QPalette.ColorRole.Base: p['field_base'], QPalette.ColorRole.AlternateBase: p['raised'],
        QPalette.ColorRole.Text: p['ink'], QPalette.ColorRole.PlaceholderText: p['muted'],
        QPalette.ColorRole.Button: p['button_base'], QPalette.ColorRole.ButtonText: p['ink'],
        QPalette.ColorRole.Highlight: p['row_selected'], QPalette.ColorRole.HighlightedText: p['ink'],
        QPalette.ColorRole.ToolTipBase: p['popup'], QPalette.ColorRole.ToolTipText: p['ink'],
        QPalette.ColorRole.Link: p['accent'], QPalette.ColorRole.Accent: p['accent'],
        QPalette.ColorRole.Light: p['raised'], QPalette.ColorRole.Midlight: p['button_base'],
        QPalette.ColorRole.Mid: p['material'], QPalette.ColorRole.Dark: p['base'],
        QPalette.ColorRole.Shadow: p['base'],
    }
    for role, color in roles.items():
        palette.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text,
                 QPalette.ColorRole.ButtonText, QPalette.ColorRole.PlaceholderText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(p['disabled']))
    return palette


def _glyph(p, name):
    mode = 'night' if p['dark'] else 'day'
    return (Path(__file__).resolve().parent / 'assets' / 'controls' / f'{name}-{mode}.svg').as_posix()


def popup_styles(p, *, system_glass=False):
    background = rgba(p['popup'], 242) if system_glass else p['popup']
    return f'''
        QMenu, QFrame#orbitPopup {{ background: {background}; color: {p['ink']};
            border: 1px solid {p['edge']}; border-radius: 10px; padding: 5px; }}
        QFrame#orbitPopup QAbstractItemView {{ background: transparent; border: 0; padding: 0;
            outline: 0; selection-background-color: {p['row_selected']}; selection-color: {p['ink']}; }}
        QFrame#orbitPopup QAbstractItemView::item {{ border: 0; padding: 0; background: transparent; }}
        QMenu::item {{ min-height: 22px; padding: 6px 28px 6px 29px; border-radius: 6px; }}
        QMenu::item:selected {{ background: {p['row_selected']}; color: {p['ink']}; }}
        QMenu::item:disabled {{ color: {p['disabled']}; background: transparent; }}
        QMenu::separator {{ height: 1px; background: {p['line']}; margin: 5px 8px; }}
        QMenu::indicator {{ width: 14px; height: 14px; margin-left: 6px; }}
        QMenu::indicator:checked {{ image: url("{_glyph(p, 'check')}"); }}
        QMenu::indicator:unchecked {{ image: none; }}
        QMenu::right-arrow {{ image: url("{_glyph(p, 'right')}"); width: 12px; height: 12px; margin-right: 5px; }}
        QMenu::scroller {{ height: 14px; background: {p['button']}; }}
    '''


def styles(p, *, system_glass=False):
    window_background = 'transparent' if system_glass else p['base']
    t_cap = TYPE['caption']
    t_sm = TYPE['sm']
    t_body = TYPE['body']
    t_sub = TYPE['subhead']
    t_title = TYPE['title']
    t_disp = TYPE['display']
    r_sm = RADIUS['sm']
    r_md = RADIUS['md']
    r_lg = RADIUS['lg']
    return f'''
        QWidget {{ color: {p['ink']}; font-family: {UI_FONT_CSS}; font-size: {t_body}pt; font-weight: 400; }}
        QWidget:disabled {{ color: {p['disabled']}; }}
        QMainWindow {{ background: {window_background}; }}
        QDialog, QMessageBox {{ background: {p['base']}; }}
        QDialog[orbitGlass="true"] {{ background: transparent; }}
        QLabel {{ background: transparent; }}
        QLabel#hero {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_disp}pt; font-weight: 700; }}
        QLabel#brand {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 700; }}
        QLabel#brandBadge {{ font-family: {UI_FONT_CSS}; font-size: {t_cap}pt; font-weight: 600;
                             color: {p['muted']}; background: {p['hover']}; border: 1px solid {p['line']};
                             border-radius: {r_sm}px; padding: 2px 8px; }}
        QLabel#liveSpeedPill {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sm}pt; font-weight: 700;
                                color: {p['accent']}; background: {p['hover']}; border: 1px solid {p['edge']};
                                border-radius: {r_md}px; padding: 4px 12px; }}
        QLabel#heading {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 600; }}
        QLabel#dialogTitle {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_title}pt; font-weight: 700; }}
        QLabel#dialogNote {{ color: {p['muted']}; font-size: {t_sm}pt; font-weight: 400; }}
        QLabel#dialogSectionTitle, QLabel#sectionHeading {{ font-size: {t_body}pt; font-weight: 600; }}
        QLabel#chronoLabel {{ font-family: {UI_FONT_CSS}; font-size: {t_cap}pt; font-weight: 600;
                              color: {p['muted']}; letter-spacing: 0.1px; }}
        QLabel#chronoValue {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 700;
                              color: {p['ink']}; }}
        QLabel#chronoAccent {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 700;
                               color: {p['accent']}; }}
        QLabel#chronoOk {{ font-family: {UI_FONT_CSS}; font-size: {t_sm}pt; font-weight: 600;
                           color: {p['success']}; }}
        QLabel#orbitTitle {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 700; }}
        QLabel#orbitName, QLabel#orbitMetrics {{ font-weight: 600; }}
        QLabel#orbitMetrics {{ color: {p['ink']}; font-family: {UI_FONT_CSS}; font-size: {t_sm}pt; }}
        QLabel#orbitType {{ background: {p['hover']}; color: {p['muted']};
                             border: 1px solid {p['line']}; border-radius: {r_sm}px; font-size: {t_cap}pt; font-weight: 700; }}
        QLabel#muted, QLabel#hint {{ color: {p['muted']}; }}
        QLabel#hint, QLabel#shortcut, QLabel#downloadMeta {{ color: {p['muted']}; font-size: {t_cap}pt; }}
        QLabel#downloadName {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_title}pt; font-weight: 700; }}
        QLabel#downloadState {{ color: {p['muted']}; font-size: {t_sm}pt; font-weight: 500; }}
        QLabel#downloadValue {{ font-family: {DISPLAY_FONT_CSS}; font-size: {t_sub}pt; font-weight: 700; }}
        QLabel#banner {{ color: {p['ink']}; background: {p['field']}; border: 1px solid {p['accent']};
                         border-radius: {r_md}px; padding: 8px 12px; font-size: {t_sm}pt; }}

        QPushButton, QToolButton, QLineEdit, QComboBox, QSpinBox, QDateTimeEdit, QTimeEdit {{
            border: 1px solid {p['edge']}; border-radius: {r_md}px; min-height: 22px; padding: 6px 12px;
        }}
        QPushButton, QToolButton {{ background: {p['button']}; font-weight: 600; }}
        QPushButton:hover, QToolButton:hover {{ background: {p['button_hover']}; }}
        QPushButton:pressed, QToolButton:pressed {{ background: {p['button_pressed']}; }}
        QPushButton:default {{ border-color: {p['focus']}; }}
        QPushButton::menu-indicator {{ subcontrol-origin: padding; subcontrol-position: right center; right: 8px; }}
        QPushButton#primary {{ background: {p['primary']}; color: {p['primary_ink']}; border-color: transparent;
                              border-radius: {r_md}px; padding: 8px 16px; font-weight: 700; }}
        QPushButton#primary:hover {{ background: {p['primary_hover']}; }}
        QPushButton#primary:pressed {{ background: {p['primary_pressed']}; }}
        QPushButton#primary:focus {{ border-color: {p['primary_ink']}; outline: 1px solid {p['focus']}; }}
        QPushButton#sectionLink {{ background: transparent; color: {p['accent']}; border-color: transparent;
                                  border-radius: {r_sm}px; min-height: 20px; padding: 4px 8px; font-size: {t_sm}pt; font-weight: 600; }}
        QPushButton#sectionLink:hover, QPushButton#sectionLink:checked {{ background: {p['selected']}; }}
        QPushButton#sectionLink:pressed {{ background: {p['button_pressed']}; }}
        QPushButton#sectionLink:focus {{ border-color: {p['focus']}; }}
        QPushButton#speedLimiter, QPushButton#themeToggle {{ background: {p['hover']}; border-color: {p['edge']}; }}
        QPushButton#speedLimiter:hover, QPushButton#themeToggle:hover {{ background: {p['button_hover']}; }}
        QPushButton#speedLimiter:pressed, QPushButton#themeToggle:pressed {{ background: {p['button_pressed']}; }}
        QPushButton#speedLimiter:checked {{ background: {p['selected']}; border-color: {p['accent']}; color: {p['accent']}; }}
        QPushButton#speedLimiter:focus, QPushButton#themeToggle:focus {{ border-color: {p['focus']}; }}
        QPushButton#speedOffPill {{ font-family: {UI_FONT_CSS}; font-size: {t_cap}pt;
                                    font-weight: 700; min-height: 20px; padding: 4px 10px; border-radius: {r_sm}px;
                                    background: {p['selected']}; border: 1px solid {p['accent']}; color: {p['accent']}; }}
        QPushButton#speedOffPill:hover {{ background: {p['button_hover']}; }}
        QPushButton[guardSwitch="true"] {{ font-family: {UI_FONT_CSS}; font-size: {t_cap}pt;
                                           font-weight: 600; min-height: 20px; padding: 4px 8px; border-radius: {r_sm}px;
                                           background: {p['field']}; border: 1px solid {p['edge']}; color: {p['muted']}; }}
        QPushButton[guardSwitch="true"]:hover {{ background: {p['button_hover']}; color: {p['ink']}; }}
        QPushButton[guardSwitch="true"]:checked {{ background: {p['selected']}; border-color: {p['success']};
                                                   color: {p['success']}; font-weight: 700; }}

        QPushButton[capSwitch="true"] {{ font-family: {UI_FONT_CSS}; font-size: {t_cap}pt;
                                        font-weight: 600; min-height: 20px; padding: 4px 8px; border-radius: {r_sm}px;
                                        background: {p['field']}; border: 1px solid {p['edge']}; }}
        QPushButton[capSwitch="true"]:checked {{ background: {p['accent']}; color: {p['on_accent']};
                                                border-color: {p['accent']}; font-weight: 700; }}
        QPushButton[filterChip="true"] {{ font-family: {UI_FONT_CSS}; font-size: {t_sm}pt;
                                         font-weight: 600; min-height: 20px; padding: 4px 12px; border-radius: {r_md}px;
                                         background: {p['hover']}; border: 1px solid {p['edge']}; }}
        QPushButton[filterChip="true"]:checked {{ background: {p['accent']}; color: {p['on_accent']};
                                                 border-color: {p['accent']}; font-weight: 700; }}

        QPushButton[nav="true"] {{ background: transparent; border-color: transparent; border-radius: {r_md}px;
                                  font-family: {UI_FONT_CSS}; font-size: {t_sm}pt; font-weight: 600;
                                  padding: 6px 12px; }}
        QPushButton[nav="true"]:hover {{ background: {p['hover']}; }}
        QPushButton[nav="true"]:checked {{ background: {p['accent']}; color: {p['on_accent']};
                                          border-color: {p['accent']}; font-weight: 700; }}
        QPushButton[nav="true"]:focus {{ border-color: {p['focus']}; }}

        QPushButton[dock="true"] {{ background: transparent; border-color: transparent; border-radius: {r_md}px;
                                   min-height: 22px; padding-left: 12px; padding-right: 12px; }}
        QPushButton[dock="true"]:hover {{ background: {p['hover']}; }}
        QPushButton[dock="true"]:pressed {{ background: {p['selected']}; }}
        QPushButton[dock="true"]:focus {{ border-color: {p['focus']}; }}
        QPushButton#primary[dock="true"] {{ background: {p['primary']}; color: {p['primary_ink']}; border-color: transparent; }}
        QPushButton#primary[dock="true"]:hover {{ background: {p['primary_hover']}; }}
        QPushButton#primary[dock="true"]:pressed {{ background: {p['primary_pressed']}; }}
        QPushButton#orbitRow, QPushButton#orbitFile {{ background: transparent; border: 1px solid transparent;
                                                      border-radius: {r_md}px; min-height: 0; padding: 0; }}
        QPushButton#orbitRow:hover, QPushButton#orbitFile:hover {{ background: {p['hover']}; }}
        QPushButton#orbitRow:pressed, QPushButton#orbitFile:pressed {{ background: {p['selected']}; }}
        QPushButton#orbitRow:focus, QPushButton#orbitFile:focus {{ border-color: {p['focus']}; }}

        QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QDateTimeEdit, QTimeEdit, QListWidget, QTreeWidget {{
            background: {p['field']}; selection-background-color: {p['accent']}; selection-color: {p['on_accent']};
            placeholder-text-color: {p['muted']};
        }}
        QPlainTextEdit, QListWidget, QTreeWidget {{ border: 1px solid {p['edge']}; border-radius: {r_md}px; padding: 6px 8px; }}
        QComboBox {{ combobox-popup: 0; padding-right: 30px;
            selection-background-color: {p['row_selected']}; selection-color: {p['ink']}; }}
        QComboBox:on {{ background: {p['button_hover']}; border-color: {p['focus']}; }}
        QComboBox QLineEdit {{ background: transparent; border: 0; border-radius: 0; padding: 0; min-height: 0; }}
        QComboBox::drop-down, QDateTimeEdit::drop-down {{ subcontrol-origin: border; subcontrol-position: top right;
            width: 28px; background: transparent; border-left: 0;
            border-top-right-radius: {r_md}px; border-bottom-right-radius: {r_md}px; }}
        QSpinBox, QDateTimeEdit, QTimeEdit {{ padding-right: 28px; }}
        QSpinBox::up-button, QDateTimeEdit::up-button, QTimeEdit::up-button {{ subcontrol-origin: border; subcontrol-position: top right;
            width: 24px; background: {p['stepper']}; border: 0; border-left: 1px solid {p['line']}; border-top-right-radius: {r_md}px; }}
        QSpinBox::down-button, QDateTimeEdit::down-button, QTimeEdit::down-button {{ subcontrol-origin: border; subcontrol-position: bottom right;
            width: 24px; background: {p['stepper']}; border: 0; border-left: 1px solid {p['line']}; border-bottom-right-radius: {r_md}px; }}
        QSpinBox::up-arrow, QDateTimeEdit::up-arrow, QTimeEdit::up-arrow {{
            image: url("{_glyph(p, 'up')}"); width: 11px; height: 11px; }}
        QSpinBox::down-arrow, QDateTimeEdit::down-arrow, QTimeEdit::down-arrow, QComboBox::down-arrow {{
            image: url("{_glyph(p, 'down')}"); width: 11px; height: 11px; }}
        QComboBox::down-arrow:on {{ image: url("{_glyph(p, 'up')}"); }}
        QSpinBox::up-button:hover, QSpinBox::down-button:hover, QDateTimeEdit::up-button:hover,
        QDateTimeEdit::down-button:hover, QTimeEdit::up-button:hover, QTimeEdit::down-button:hover,
        QComboBox::drop-down:hover, QDateTimeEdit::drop-down:hover {{ background: {p['stepper_hover']}; }}
        QComboBox:hover, QLineEdit:hover, QSpinBox:hover, QDateTimeEdit:hover, QTimeEdit:hover {{ border-color: {p['muted']}; }}
        QPushButton:focus, QToolButton:focus, QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus,
        QSpinBox:focus, QDateTimeEdit:focus, QTimeEdit:focus, QListWidget:focus, QTreeWidget:focus {{ border-color: {p['focus']}; }}
        QPushButton:disabled, QPushButton#primary:disabled, QToolButton:disabled, QLineEdit:disabled,
        QPlainTextEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDateTimeEdit:disabled,
        QTimeEdit:disabled, QListWidget:disabled, QTreeWidget:disabled {{
            color: {p['disabled']}; background: {p['disabled_surface']}; border-color: {p['line']};
        }}
        QPushButton#sectionLink:disabled {{ color: {p['disabled']}; background: transparent; border-color: transparent; }}
        QLineEdit QToolButton {{ background: transparent; border: 0; min-height: 0; padding: 0; }}

        QComboBox QAbstractItemView {{
            color: {p['ink']}; background: {p['popup']}; border: 1px solid {p['edge']}; padding: 4px;
            border-radius: {r_md}px; outline: 0; selection-background-color: {p['row_selected']}; selection-color: {p['ink']};
        }}
        QComboBox QAbstractItemView::item {{ min-height: 30px; border: 0; padding: 0; background: transparent; }}
        {popup_styles(p)}

        QTableWidget {{ background: transparent; border: 0;
                        selection-background-color: {p['row_selected']}; selection-color: {p['ink']}; }}
        QHeaderView {{ background: transparent; border: 0; }}
        QHeaderView::section {{ background: transparent; color: {p['muted']}; border: 0;
                border-bottom: 1px solid {p['edge']}; padding: 8px 8px;
                font-family: {UI_FONT_CSS}; font-size: {t_sm}pt; font-weight: 600; }}
        QHeaderView::section:hover {{ background: {p['hover']}; }}
        QTableWidget::item {{ padding: 8px 8px; border-bottom: 1px solid {p['line']}; }}
        QTableWidget::item:selected {{ background: {p['row_selected']}; color: {p['ink']}; }}
        QTableWidget::item:focus {{ outline: 1px solid {p['focus']}; }}

        QTabWidget::pane {{ border: 1px solid {p['edge']}; border-radius: {r_lg}px; }}
        QWidget#settingsPage, QWidget#settingsContent, QScrollArea#settingsScroll,
        QScrollArea#settingsScroll > QWidget > QWidget {{ background: transparent; border: 0; }}
        QTabBar::tab {{ border: 1px solid transparent; border-radius: {r_md}px; padding: 6px 12px; margin-bottom: 4px;
                        font-family: {UI_FONT_CSS}; font-size: {t_sm}pt; font-weight: 600; }}
        QTabBar::tab:hover {{ background: {p['hover']}; }}
        QTabBar::tab:selected {{ background: {p['accent']}; color: {p['on_accent']}; font-weight: 700; }}
        QTabBar::tab:focus {{ border-color: {p['focus']}; }}
        QCheckBox {{ spacing: 8px; }}
        QCheckBox::indicator {{ width: 16px; height: 16px; background: {p['field']};
            border: 1px solid {p['edge']}; border-radius: 4px; }}
        QCheckBox::indicator:hover {{ border-color: {p['muted']}; }}
        QCheckBox::indicator:checked {{ background: {p['accent']}; border-color: {p['accent']};
            image: url("{_glyph(p, 'check')}"); }}
        QCheckBox::indicator:disabled {{ background: {p['disabled_surface']}; border-color: {p['line']}; }}
        QCheckBox:focus {{ color: {p['accent']}; }}
        QProgressBar#downloadProgress {{ background: {p['line']}; color: {p['ink']}; selection-color: {p['on_accent']}; border: 0;
                                       border-radius: 4px; text-align: center; font-size: {t_cap}pt; font-weight: 600; }}
        QProgressBar#downloadProgress::chunk {{ background: {p['accent']}; border-radius: 4px; }}
        QSlider::groove:horizontal {{ background: {p['line']}; height: 4px; border-radius: 2px; }}
        QSlider::handle:horizontal {{ background: {p['accent']}; width: 16px; border-radius: 8px; margin: -6px 0; }}
        QSlider:focus {{ border: 1px solid {p['focus']}; border-radius: {r_sm}px; }}
        QToolTip {{ color: {p['ink']}; background: {p['popup']}; border: 1px solid {p['edge']}; padding: 6px 8px; border-radius: {r_sm}px; }}
        QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
        QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
        QScrollBar::handle:vertical {{ background: {p['edge']}; border-radius: 4px; min-height: 24px; }}
        QScrollBar::handle:horizontal {{ background: {p['edge']}; border-radius: 4px; min-width: 24px; }}
        QScrollBar::handle:hover {{ background: {p['muted']}; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    '''


class ComboPopupDelegate(QStyledItemDelegate):
    """Paint actual combo rows instead of Qt's native menu delegate."""

    def __init__(self, combo, get_colors):
        super().__init__(combo)
        self.combo = combo
        self.get_colors = get_colors

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        return QSize(size.width() + 30, max(34, size.height()))

    def paint(self, painter, option, index):
        p = self.get_colors()
        bounds = QRectF(option.rect).adjusted(2, 1, -2, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole) == 'separator':
            painter.setPen(QPen(_tint(p['ink'], 32), 1))
            painter.drawLine(QLineF(bounds.left() + 8, bounds.center().y(), bounds.right() - 8, bounds.center().y()))
            painter.restore()
            return
        selected = bool(option.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver))
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        if selected and enabled:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(p['row_selected']))
            painter.drawRoundedRect(bounds, 6, 6)
        if index.row() == self.combo.currentIndex():
            x, y = bounds.left() + 9, bounds.center().y()
            path = QPainterPath()
            path.moveTo(x, y)
            path.lineTo(x + 3, y + 3)
            path.lineTo(x + 9, y - 4)
            painter.setPen(QPen(QColor(p['accent'] if enabled else p['disabled']), 1.7,
                                Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPath(path)
        painter.restore()
        text_option = QStyleOptionViewItem(option)
        self.initStyleOption(text_option, index)
        text_option.rect = option.rect.adjusted(25, 0, -7, 0)
        text_option.state &= ~(QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus)
        super().paint(painter, text_option, index)


class GlassBackground(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.tones = colors('day')
        self.system_glass = False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        if self.system_glass:
            painter.fillRect(event.rect(), Qt.GlobalColor.transparent)
        else:
            painter.fillRect(event.rect(), QColor(self.tones['base']))
        painter.end()


class GlassPanel(QFrame):
    """Chronograph frosted glass module with crisp specular top rim."""

    _MATERIALS = {
        'shell': (22, 175, 180),
        'rail': (14, 188, 192),
        'panel': (16, 178, 186),
        'activity': (12, 165, 172),
        'well': (11, 145, 155),
        'dock': (16, 188, 194),
    }

    def __init__(self, kind='panel', parent=None, *, tones=None):
        super().__init__(parent)
        self.kind = kind
        self.tones = tones
        self.setAutoFillBackground(False)

    def _background(self):
        widget = self.parentWidget()
        while widget is not None:
            if isinstance(widget, GlassBackground):
                return widget
            if widget.isWindow():
                break
            widget = widget.parentWidget()
        return None

    @staticmethod
    def _rounded(rect, radius):
        shape = QPainterPath()
        shape.addRoundedRect(rect, radius, radius)
        return shape

    def paintEvent(self, event):
        backdrop = self._background()
        p = backdrop.tones if backdrop is not None else self.tones
        if p is None:
            win = self.window()
            parent_win = win.parentWidget() if win is not None else None
            parent_surface = getattr(parent_win, 'surface', None) if parent_win is not None else None
            p = getattr(parent_surface, 'tones', None)
        if p is None:
            appearance = 'night' if self.palette().window().color().lightness() < 128 else 'day'
            p = colors(appearance)
        radius, light_opacity, dark_opacity = self._MATERIALS.get(self.kind, (16, 178, 186))
        bounds = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -2.0)
        outer = self._rounded(bounds, radius)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if backdrop is None or not backdrop.system_glass:
            fill = p['field_base'] if self.kind == 'well' else (p['raised'] if self.kind in ('rail', 'dock', 'panel') else p['material'])
            painter.fillPath(outer, QColor(fill))
        else:
            opacity = dark_opacity if p['dark'] else light_opacity
            opacity = min(248, opacity + round(p['frost'] * 0.42))
            tint = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
            base_col = p['raised'] if self.kind in ('rail', 'panel') else p['material']
            tint.setColorAt(0, _tint(base_col, min(255, opacity + 12)))
            tint.setColorAt(1, _tint(base_col, opacity))
            painter.fillPath(outer, tint)

        rim = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        rim.setColorAt(0, _tint('#ffffff', 54 if p['dark'] else 210))
        rim.setColorAt(1, _tint(p['ink'], 28 if p['dark'] else 36))
        painter.strokePath(outer, QPen(rim, 1))
        painter.end()


class ProgressDelegate(QStyledItemDelegate):
    """Paint 8-bar Chronograph micro-equalizer + percentage inside table progress cells."""

    def __init__(self, get_colors, parent=None):
        super().__init__(parent)
        self.get_colors = get_colors

    def paint(self, painter, option, index):
        value = index.data(Qt.ItemDataRole.UserRole)
        if value is None:
            super().paint(painter, option, index)
            return
        segments = index.data(Qt.ItemDataRole.UserRole + 1)
        status = index.data(Qt.ItemDataRole.UserRole + 2) or ''

        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ''
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)

        c = self.get_colors()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect)

        painter.setPen(QPen(QColor(c['muted'])))
        text = f'{value:.0f}%'
        painter.drawText(rect.adjusted(5, 0, -7, 0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)

        eq_width = max(0, min(88, rect.width() - 56))
        if eq_width >= 32:
            if not isinstance(segments, (list, tuple)) or len(segments) != 8:
                full = int(value // 12.5)
                rem = round((value - full * 12.5) / 12.5 * 100)
                segments = [100] * min(8, full) + ([max(0, min(100, rem))] if full < 8 else [])
                segments = (segments + [0] * 8)[:8]
            gap = 3.0
            bar_w = (eq_width - gap * 7) / 8.0
            top = rect.center().y() - 7
            height = 14.0
            x = rect.x() + 8
            for seg in segments:
                slot = QRectF(x, top, bar_w, height)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(_tint(c['ink'], 26 if c['dark'] else 22))
                painter.drawRoundedRect(slot, 2, 2)
                if seg > 0:
                    fill_h = max(3.0, height * min(100, seg) / 100.0)
                    fill_rect = QRectF(x, top + height - fill_h, bar_w, fill_h)
                    col = c['error'] if status == 'Failed' else (c['success'] if seg >= 100 else c['accent'])
                    painter.setBrush(QColor(col))
                    painter.drawRoundedRect(fill_rect, 2, 2)
                x += bar_w + gap
        painter.restore()
