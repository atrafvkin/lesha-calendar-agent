"""Synthetic calendar images only. Uses local fonts; never calls an external service."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1] / "app" / "image_fixtures"
FONT = "/System/Library/Fonts/Supplemental/Arial.ttf"


def render(name, lines):
    img = Image.new("RGB", (1100, 700), "#f6f4ef")
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((25, 25, 1075, 675), radius=22, fill="white", outline="#dee0e2", width=2)
    font = ImageFont.truetype(FONT, 34)
    small = ImageFont.truetype(FONT, 21)
    draw.text((60, 55), "синтетический пример для теста", fill="#6c747d", font=small)
    for i, line in enumerate(lines):
        draw.text((60, 130 + 65 * i), line, font=font, fill="#182b39")
    ROOT.mkdir(exist_ok=True)
    img.save(ROOT / (name + ".png"))


if __name__ == "__main__":
    render(
        "probe",
        [
            "Контроль картинки",
            "28 ноября 2026 года",
            "Начало 03:10, длительность 30 минут",
            "Календарь: тесты календарного агента",
        ],
    )
    fixtures = {
        "complete": [
            "Запись: визуальная встреча 4b",
            "28 ноября 2026 года",
            "Начало 03:10, длительность 30 минут",
            "Календарь: тесты календарного агента",
        ],
        "missing_time": [
            "Запись: уточнение времени 4b",
            "28 ноября 2026 года",
            "Время: уточнить",
            "Длительность 20 минут",
            "Календарь: тесты календарного агента",
        ],
        "caption": [
            "Приглашение: встреча с подписью 4b",
            "28 ноября 2026 года",
            "Начало 05:10, длительность 20 минут",
        ],
        "album1": [
            "Переписка: совместная встреча 4b",
            "Договорились на 28 ноября 2026 года",
            "Время и детали на следующем скриншоте",
        ],
        "album2": [
            "Продолжение: совместная встреча 4b",
            "Начало 06:10, длительность 20 минут",
            "Календарь: тесты календарного агента",
        ],
        "relative": [
            "Переписка: встреча завтра 4b",
            "Договорились завтра в 07:10",
            "Длительность 20 минут",
            "Календарь: тесты календарного агента",
        ],
        "conflict": [
            "Запись: конфликт картинки 4b",
            "28 ноября 2026 года",
            "Начало 03:15, длительность 15 минут",
            "Календарь: тесты календарного агента",
        ],
        "weekly": [
            "Недельная встреча по картинке 4b",
            "Каждую субботу в 08:10, по 20 минут",
            "Первая встреча: 28 ноября 2026 года",
            "Всего 3 встречи",
            "Календарь: тесты календарного агента",
        ],
    }
    for name, lines in fixtures.items():
        render(name, lines)
