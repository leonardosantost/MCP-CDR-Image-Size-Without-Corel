from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


MAX_PREVIEW_SIDE = 1280


def fit_preview(image: Image.Image, aspect_ratio: float) -> Image.Image:
    if aspect_ratio >= 1:
        size = (MAX_PREVIEW_SIDE, max(1, round(MAX_PREVIEW_SIDE / aspect_ratio)))
    else:
        size = (max(1, round(MAX_PREVIEW_SIDE * aspect_ratio)), MAX_PREVIEW_SIDE)
    return image.resize(size, Image.Resampling.LANCZOS)


def save_preview(image: Image.Image, measurement: dict, path: Path) -> None:
    image = image.convert("RGBA")
    width, height = image.size
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", size=56)
    except OSError:
        font = ImageFont.load_default(size=56)

    width_label = dimension_label(measurement, "largura")
    height_label = dimension_label(measurement, "altura")
    label_box = font.getbbox(height_label, stroke_width=1)
    label = Image.new("RGBA", (label_box[2] - label_box[0] + 8, label_box[3] - label_box[1] + 8))
    ink = "#12334b"
    ImageDraw.Draw(label).text(
        (4 - label_box[0], 4 - label_box[1]), height_label, font=font, fill=ink, stroke_width=1,
    )
    label = label.rotate(90, expand=True)

    canvas_width = max(460, width + 164, int(font.getlength(width_label)) + 120)
    canvas_height = max(340, height + 180, label.height + 80)
    canvas = Image.new("RGB", (canvas_width, canvas_height), "white")
    left = (canvas.width - 88 - width) // 2
    top = (canvas.height + 68 - height) // 2
    right, bottom = left + width, top + height
    draw = ImageDraw.Draw(canvas)
    canvas.paste(image, (left, top), image)
    draw.rectangle((left - 1, top - 1, right, bottom), outline="#b1bbc5", width=2)

    ruler_y, ruler_x = top - 32, right + 30
    draw.line((left, ruler_y, right, ruler_y), fill=ink, width=4)
    draw.line((ruler_x, top, ruler_x, bottom), fill=ink, width=4)
    for x in (left, right):
        draw.line((x, ruler_y - 9, x, top - 7), fill=ink, width=4)
    for y in (top, bottom):
        draw.line((right + 7, y, ruler_x + 9, y), fill=ink, width=4)

    draw.text(((left + right) // 2, ruler_y - 17), width_label, font=font, fill=ink, anchor="ms", stroke_width=1)
    label_y = min((top + bottom - label.height) // 2, canvas.height - label.height - 50)
    canvas.paste(label, (ruler_x + 14, label_y), label)

    if measurement["largura_m"] is None:
        note_font = ImageFont.load_default(size=25)
        draw.text((16, canvas.height - 18), "Escala física ausente no arquivo", fill=ink, font=note_font, anchor="ls")

    canvas.save(path, format="JPEG", quality=86, optimize=True)


def dimension_label(measurement: dict, axis: str) -> str:
    meters = measurement[f"{axis}_m"]
    if meters is None:
        return f"{measurement[f'{axis}_px']} px"
    value = f"{meters:.4f}".rstrip("0").rstrip(".") if 0.0001 <= meters < 10_000 else f"{meters:.6g}"
    return f"{value.replace('.', ',')} m"
