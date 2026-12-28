"""库存巡检的持久化待办及单进程重启保护。只保存店铺和刊登标识。"""
from contextlib import closing
from datetime import timezone


def _event(action, condition):
    return f"""CREATE TRIGGER stock_event_{action.lower()} AFTER {action} ON sales_orders
        WHEN {condition}
        BEGIN
          INSERT INTO stock_refresh(shop,item,version,queued)
          SELECT DISTINCT NEW.account_key,json_extract(j.value,'$.item_id'),1,unixepoch()
          FROM json_each(NEW.item_rows_json) j
          WHERE json_extract(j.value,'$.item_id') GLOB 'MLC[0-9]*'
          ON CONFLICT(shop,item) DO UPDATE SET version=version+1;
        END"""


DDL = (
    """CREATE TABLE stock_refresh(shop TEXT,item TEXT,version INTEGER NOT NULL,
        queued INTEGER NOT NULL, PRIMARY KEY(shop,item)) STRICT""",
    _event("INSERT", "1"),
    _event("UPDATE", "OLD.status IS NOT NEW.status OR (OLD.item_rows_json='[]' AND NEW.item_rows_json!='[]')"),
    """CREATE TABLE stock_cooldown(shop TEXT,item TEXT,until_at INTEGER NOT NULL,
        PRIMARY KEY(shop,item)) STRICT""",
    """CREATE TABLE stock_budget(id INTEGER PRIMARY KEY CHECK(id=1),day TEXT NOT NULL,
        used INTEGER NOT NULL,next_at INTEGER NOT NULL) STRICT""",
    """CREATE TABLE stock_requests(day TEXT PRIMARY KEY,used INTEGER NOT NULL,
        minute INTEGER NOT NULL,burst INTEGER NOT NULL) STRICT""",
    """CREATE TABLE stock_readback(shop TEXT,item TEXT,variant TEXT,observed TEXT NOT NULL,
        quantity INTEGER NOT NULL,status TEXT NOT NULL,reason TEXT NOT NULL,
        PRIMARY KEY(shop,item,variant)) STRICT""",
)


class StockRefresh:
    def __init__(self, database, gate, daily=2400):
        self.db, self.gate, self.daily = database, gate, daily

    def permit(self, ctx, now):
        day = now.astimezone(timezone.utc).date().isoformat()
        minute = int(now.timestamp()) // 60
        with closing(self.db.connect()) as c, self.db.transaction(c):
            self.gate.require_write_allowed_in_transaction(ctx, "stock.refresh", c)
            return bool(c.execute("""
                INSERT INTO stock_requests VALUES(?,1,?,1)
                ON CONFLICT(day) DO UPDATE SET used=used+1,minute=excluded.minute,
                  burst=CASE WHEN minute=excluded.minute THEN burst+1 ELSE 1 END
                WHERE used<4800 AND (minute!=excluded.minute OR burst<12)
            """,(day,minute)).rowcount)

    def pending(self, now):
        with closing(self.db.connect()) as c:
            return {(shop,item):(queued,version) for shop,item,queued,version in c.execute(
                "SELECT shop,item,queued,version FROM stock_refresh WHERE queued<=?", (int(now.timestamp())-60,))}

    def cooling(self, now):
        with closing(self.db.connect()) as c:
            return set(map(tuple,c.execute("SELECT shop,item FROM stock_cooldown WHERE until_at>?",(int(now.timestamp()),))))

    def reserve(self, ctx, key, now):
        return bool(self.reserve_batch(ctx, [key], now))

    def reserve_batch(self, ctx, keys, now):
        if not 1 <= len(keys) <= 20 or len(set(k[0] for k in keys)) != 1:
            raise ValueError("invalid stock batch")

        t = int(now.timestamp())
        day = now.astimezone(timezone.utc).date().isoformat()
        with closing(self.db.connect()) as c, self.db.transaction(c):
            self.gate.require_write_allowed_in_transaction(ctx, "stock.refresh", c)
            budget = c.execute("SELECT day,used,next_at FROM stock_budget").fetchone()
            used = budget[1] if budget and budget[0] == day else 0
            if used >= self.daily or (budget and budget[2] > t):
                return False
            usage = c.execute("SELECT used,minute,burst FROM stock_requests WHERE day=?", (day,)).fetchone()
            if usage and (usage[0] >= 4800 or (usage[1] == t//60 and usage[2] >= 12)):
                return False
            c.execute("DELETE FROM stock_cooldown WHERE until_at<=?", (t,))
            reserved = []
            for key in keys:
                if used + len(reserved) >= self.daily:
                    break
                if c.execute(
                    "INSERT OR IGNORE INTO stock_cooldown VALUES(?,?,?)",
                    (*key, t + 1800),
                ).rowcount:
                    reserved.append(key)
                elif not reserved:
                    return ()
            c.execute(
                "INSERT OR REPLACE INTO stock_budget VALUES(1,?,?,?)",
                (day, used + len(reserved), t + 15),
            )
            if used == 0:
                c.execute("DELETE FROM stock_refresh WHERE queued<? AND NOT EXISTS (SELECT 1 FROM channel_listings l WHERE l.channel_account_key=stock_refresh.shop AND l.external_listing_id=stock_refresh.item AND l.lifecycle_status='active')",(t-86400,))
            return tuple(reserved)

    def finish(self, ctx, key, event, now, *, success, limited, unavailable, retry_single=False):
        t = int(now.timestamp())
        with closing(self.db.connect()) as c, self.db.transaction(c):
            self.gate.require_write_allowed_in_transaction(ctx, "stock.refresh", c)
            if limited:
                c.execute("UPDATE stock_budget SET next_at=max(next_at,?)",(t+1800,))
            if success:
                if event:
                    c.execute("DELETE FROM stock_refresh WHERE shop=? AND item=? AND queued=? AND version=?",(*key,*event))
                c.execute("UPDATE stock_cooldown SET until_at=? WHERE shop=? AND item=?",(t+60,*key))
            elif retry_single:
                # Keep an existing order event and its version. Retry incomplete members
                # individually even after the worker restarts.
                c.execute(
                    "INSERT OR IGNORE INTO stock_refresh VALUES(?,?,1,?)", (*key, t)
                )
                c.execute(
                    "UPDATE stock_cooldown SET until_at=? WHERE shop=? AND item=?",
                    (t + 60, *key),
                )
            elif unavailable:
                c.execute("UPDATE stock_cooldown SET until_at=? WHERE shop=? AND item=?",(t+28800,*key))
