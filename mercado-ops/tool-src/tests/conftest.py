import json
from pathlib import Path
import pytest


FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def publish_draft():
    path = FIXTURES_DIR / "publish-draft.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def category_info():
    path = FIXTURES_DIR / "category-info.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def picture_uploads():
    """Simulate images that have been uploaded."""
    return [
        {"key": "img-1", "variant_key": "rojo", "picture_id": "pid-rojo-1", "url": "http://mlc/rojo-1.jpg"},
        {"key": "img-2", "variant_key": "rojo", "picture_id": "pid-rojo-2", "url": "http://mlc/rojo-2.jpg"},
        {"key": "img-3", "variant_key": "negro", "picture_id": "pid-negro-1", "url": "http://mlc/negro-1.jpg"},
        {"key": "img-4", "variant_key": "negro", "picture_id": "pid-negro-2", "url": "http://mlc/negro-2.jpg"},
        {"key": "img-5", "variant_key": "negro_turquesa", "picture_id": "pid-turq-1", "url": "http://mlc/turq-1.jpg"},
        {"key": "img-6", "variant_key": "negro_turquesa", "picture_id": "pid-turq-2", "url": "http://mlc/turq-2.jpg"},
        {"key": "img-7", "variant_key": "azul", "picture_id": "pid-azul-1", "url": "http://mlc/azul-1.jpg"},
        {"key": "img-8", "variant_key": "azul", "picture_id": "pid-azul-2", "url": "http://mlc/azul-2.jpg"},
        {"key": "img-9", "variant_key": "azul_marino", "picture_id": "pid-am-1", "url": "http://mlc/am-1.jpg"},
        {"key": "img-10", "variant_key": "azul_marino", "picture_id": "pid-am-2", "url": "http://mlc/am-2.jpg"},
    ]
