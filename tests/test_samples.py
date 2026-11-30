from pathlib import Path

from PIL import Image

from tests.samples import ACCOUNTS, samples


def test_synthetic_samples(tmp_path: Path) -> None:
    assert len(set(ACCOUNTS)) == 3
    samples(tmp_path)
    for name in ("thermos", "charger", "pass"):
        with Image.open(tmp_path / f"{name}.jpg") as image:
            assert image.size == (480, 320)
            assert not image.getexif()
            image.verify()
