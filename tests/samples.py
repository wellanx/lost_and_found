"""вымышленные данные для проверки двух направлений и чужих прав."""

from pathlib import Path

from PIL import Image, ImageDraw

ACCOUNTS = (("time", "101"), ("telegram", "101"), ("telegram", "303"))
THERMOS = "чёрный термос, B528"
CHARGER = "белая зарядка, F301"


def samples(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("thermos", "charger", "pass"):
        image = Image.new("RGB", (480, 320), "#e8edf4")
        pen = ImageDraw.Draw(image)
        if name == "thermos":
            pen.rounded_rectangle((190, 65, 290, 290), 22, "#1a2028")
            pen.rounded_rectangle((197, 30, 283, 75), 8, "#414854")
            pen.rectangle((197, 78, 283, 84), "#c0cad2")
        elif name == "charger":
            for y in (135, 174):
                pen.rectangle((307, y, 370, y + 10), "#697382")
            pen.rounded_rectangle((160, 90, 315, 230), 20, "white")
            pen.line((160, 160, 95, 160, 95, 290), "#a7adb3", width=9)
        else:
            pen.rounded_rectangle((65, 55, 415, 265), 22, "#192752")
            pen.text((240, 160), "TEST / VOID", fill="white", font_size=36, anchor="mm")
        image.save(directory / f"{name}.jpg", quality=90)


if __name__ == "__main__":
    samples(Path(".local/samples"))
