"""Generate crisp VeloGet Obsidian & Vermilion Chronograph icons for desktop and browser extension."""
from pathlib import Path
import struct
import sys

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

ROOT = Path(__file__).resolve().parent


def render_veloget_icon(size: int) -> QImage:
    """Render a vector-sharp Obsidian & Vermilion V-chevron chronograph icon at `size` px."""
    # Supersample 2x for crisp edges even at 16px and 32px.
    canvas_size = max(size * 2, 128)
    s = float(canvas_size)
    image = QImage(canvas_size, canvas_size, QImage.Format.Format_RGBA8888)
    image.fill(Qt.GlobalColor.transparent)

    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    margin = s * 0.055
    body = QRectF(margin, margin, s - 2 * margin, s - 2 * margin)
    radius = s * 0.23

    # Obsidian bezel background gradient
    bg = QLinearGradient(body.topLeft(), body.bottomRight())
    bg.setColorAt(0.0, QColor("#181C26"))
    bg.setColorAt(0.55, QColor("#10131A"))
    bg.setColorAt(1.0, QColor("#090B10"))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(bg)
    p.drawRoundedRect(body, radius, radius)

    # Subtle inner radial vermilion aura behind the dial
    cx, cy = s * 0.5, s * 0.5
    aura = QRadialGradient(QPointF(cx, cy * 0.96), s * 0.44)
    aura.setColorAt(0.0, QColor(232, 69, 34, 48))
    aura.setColorAt(0.65, QColor(232, 69, 34, 14))
    aura.setColorAt(1.0, QColor(232, 69, 34, 0))
    p.setBrush(aura)
    p.drawRoundedRect(body, radius, radius)

    # Precision metallic outer hairline border
    border_pen = QPen(QColor(255, 255, 255, 42), max(1.5, s * 0.018))
    p.setPen(border_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(body.adjusted(s * 0.008, s * 0.008, -s * 0.008, -s * 0.008), radius * 0.96, radius * 0.96)

    # Chronograph track ring
    ring_r = s * 0.345
    ring_rect = QRectF(cx - ring_r, cy - ring_r, ring_r * 2, ring_r * 2)
    track_pen = QPen(QColor(255, 255, 255, 36), max(2.0, s * 0.044))
    track_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(track_pen)
    p.drawArc(ring_rect, 0, 360 * 16)

    # Active vermilion chronograph sweep arc (~270 degrees clockwise from top-right)
    arc_grad = QLinearGradient(ring_rect.topLeft(), ring_rect.bottomRight())
    arc_grad.setColorAt(0.0, QColor("#FF7A45"))
    arc_grad.setColorAt(0.55, QColor("#E84522"))
    arc_grad.setColorAt(1.0, QColor("#C93212"))
    arc_pen = QPen(arc_grad, max(2.2, s * 0.056))
    arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(arc_pen)
    # Qt drawArc uses 1/16 degree counter-clockwise from 3 o'clock: 90*16 is 12 o'clock.
    p.drawArc(ring_rect, 90 * 16, -255 * 16)

    # Four cardinal tick marks inside the bezel for subtle watch precision
    if size >= 32:
        import math
        tick_pen = QPen(QColor(255, 255, 255, 90), max(1.2, s * 0.014))
        tick_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(tick_pen)
        for deg in (0, 90, 180, 270):
            rad = math.radians(deg)
            r0 = s * 0.395
            r1 = s * 0.425
            p.drawLine(
                QPointF(cx + math.cos(rad) * r0, cy + math.sin(rad) * r0),
                QPointF(cx + math.cos(rad) * r1, cy + math.sin(rad) * r1),
            )

    # Crisp geometric 'V' download chevron in warm white with vermilion accent tip
    v_path = QPainterPath()
    # Left & right winged arms forming a high-contrast downward 'V'
    v_path.moveTo(cx - s * 0.165, cy - s * 0.105)
    v_path.lineTo(cx, cy + s * 0.125)
    v_path.lineTo(cx + s * 0.165, cy - s * 0.105)

    v_pen = QPen(QColor("#F8F7F4"), max(3.0, s * 0.072))
    v_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    v_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(v_pen)
    p.drawPath(v_path)

    # Vertical speed stem ending cleanly above the V apex
    stem_pen = QPen(QColor("#FF683B"), max(2.6, s * 0.058))
    stem_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(stem_pen)
    p.drawLine(QPointF(cx, cy - s * 0.19), QPointF(cx, cy + s * 0.055))

    p.end()

    if canvas_size != size:
        return image.scaled(
            size,
            size,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return image


def png_bytes(image: QImage) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    return bytes(buf.data())


def write_ico(path: Path, sizes: list[int]) -> None:
    """Write a multi-resolution PNG-encoded Windows .ico file."""
    frames = [(sz, png_bytes(render_veloget_icon(sz))) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    payload = bytearray()
    for sz, data in frames:
        dim = 0 if sz >= 256 else sz
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        payload += data
        offset += len(data)
    path.write_bytes(header + bytes(entries) + bytes(payload))


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    _ = app
    assets = ROOT / "assets"
    ext = ROOT / "browser-extension"
    assets.mkdir(parents=True, exist_ok=True)
    ext.mkdir(parents=True, exist_ok=True)

    icon_256 = render_veloget_icon(256)
    icon_256.save(str(assets / "veloget.png"), "PNG")
    icon_256.save(str(assets / "wayline.png"), "PNG")

    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    write_ico(assets / "veloget.ico", ico_sizes)
    write_ico(assets / "wayline.ico", ico_sizes)

    for sz in (16, 32, 48, 128):
        render_veloget_icon(sz).save(str(ext / f"icon-{sz}.png"), "PNG")

    loaded = QIcon(str(assets / "veloget.ico"))
    if loaded.isNull() or not loaded.availableSizes():
        raise RuntimeError("Generated veloget.ico could not be loaded by QIcon.")
    print("Generated VeloGet icons:", [f"{s.width()}x{s.height()}" for s in loaded.availableSizes()])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
