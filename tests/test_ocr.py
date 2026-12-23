import io
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pypdf
import pypdfium2
import pytesseract
import pytest

from lisovyi.config import PROJECT_ROOT
from lisovyi.domain import TextSource
from lisovyi.ingest import ocr
from lisovyi.ingest.ocr import ReviewItem, find_review_items
from lisovyi.ingest.parsers import extract_text


def _tokens(text: str) -> list[tuple[str, str]]:
    return [(item.token, item.reason) for item in find_review_items(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Внесок становить З шишки з дорослого звіра на місяць. Здавати його треба до 1 числа.",
            [("З", "digit_like_letter"), ("1", "number")],
        ),
        ("гриби на 2–3 день", [("2", "number"), ("3", "number")]),
        ("З ранку до вечора.", []),
        ("Внесок — З вербові гілки", [("З", "digit_like_letter")]),
        ("Внесок становить\nЗ шишки", [("З", "digit_like_letter")]),
        ("– З поля не пускати", []),
        ("Отже. З лісу", []),
        # Маркер списку окремим рядком, як його виводять PDF-екстрактори.
        ("Правила\n–\nЗ поля не пускати", []),
        ("Сходимося О пів на сьому", [("О", "digit_like_letter")]),
        ("Внесок становить З.", []),
    ],
)
def test_find_review_items(text, expected):
    assert _tokens(text) == expected


def test_review_items_point_at_their_line():
    assert find_review_items("Перший рядок\nВнесок становить\nЗ шишки, 12 жолудів") == [
        ReviewItem(3, "З шишки, 12 жолудів", "З", "digit_like_letter"),
        ReviewItem(3, "З шишки, 12 жолудів", "12", "number"),
    ]


def _blank_pdf(*sizes: tuple[float, float]) -> bytes:
    writer = pypdf.PdfWriter()
    for width, height in sizes:
        writer.add_blank_page(width=width, height=height)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def ocr_images(monkeypatch):
    """Розміри зображень, які дійшли б до tesseract."""
    sizes = []

    def image_to_string(image, **_kwargs):
        sizes.append(image.size)
        return "текст"

    monkeypatch.setattr(ocr.pytesseract, "image_to_string", image_to_string)
    return sizes


def test_page_size_from_the_pdf_cannot_exhaust_memory(ocr_images):
    a4, poster, ribbon = (595, 842), (14_400, 14_400), (10, 14_400)

    assert ocr.ocr_pdf(_blank_pdf(a4, poster, ribbon)) == "текст\nтекст\nтекст"

    # Звичайна сторінка рендериться при 300 DPI, як і раніше.
    assert ocr_images[0] == (2480, 3509)
    for width, height in ocr_images[1:]:
        assert width * height <= ocr.MAX_PAGE_PIXELS * 1.01  # розміри округлюються вгору
        assert max(width, height) <= 32_767


def test_pdfium_is_never_called_from_two_threads_at_once(monkeypatch, ocr_images):
    active = threading.Semaphore()
    overlaps = []
    real_render = pypdfium2.PdfPage.render

    def render(self, *args, **kwargs):
        if not active.acquire(blocking=False):
            overlaps.append(self)
            return real_render(self, *args, **kwargs)
        try:
            time.sleep(0.01)
            return real_render(self, *args, **kwargs)
        finally:
            active.release()

    monkeypatch.setattr(pypdfium2.PdfPage, "render", render)
    data = _blank_pdf(*[(100, 100)] * 5)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(ocr.ocr_pdf, [data, data]))

    assert len(ocr_images) == 10
    assert overlaps == []


@pytest.mark.ocr
def test_real_ocr_reads_scan_without_transcript():
    if shutil.which("tesseract") is None:
        pytest.skip("tesseract binary is not installed")
    if "ukr" not in pytesseract.get_languages():
        pytest.skip("tesseract has no 'ukr' language data")
    name = "Стежки до сусідів від рукавички У соснах.pdf"
    data = (PROJECT_ROOT / "data" / "archive" / name).read_bytes()

    result = extract_text(data, name, transcripts=None)

    assert result.source == TextSource.OCR
    assert "кроків" in result.text
    assert "вирубку" in result.text
    assert result.review_items
