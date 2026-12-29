"""保留历史占用查询，不再暴露计划更新接口。"""
from commerce_ops.infrastructure.sqlite.occupancy_reader import SQLiteOccupancyReader
from commerce_ops.application.inventory.allocation_service import OccupancyReader
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
import pytest

def test_read_only_occupancy(tmp_path):
    db = SQLiteDatabase(tmp_path / "history.sqlite3")
    db.migrate()
    with pytest.raises(TypeError):
        SQLiteOccupancyReader(None)
    store=SQLiteOccupancyReader(db)
    assert isinstance(store,OccupancyReader)
    assert set(k for k in dir(store) if not k.startswith("_"))=={"get_allocations"}
    assert not store.get_allocations("SYNTHETIC")
