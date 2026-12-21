"""自营应用授权。所有轮换和重放处理在同一 BEGIN IMMEDIATE 中完成。"""
from contextlib import closing
import hmac
import json

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError
from commerce_ops.application.system.machine_grants import Grant
from .database import SQLiteDatabase


def _decode(row):
    return Grant(row["grant_id"], row["name"], row["owner"], Role(row["role"]),
                 frozenset(json.loads(row["scopes_json"])), row["issued"], row["expires"],
                 row["revoked"], row["generation"])


def _audit(db, key, event, actor, reason, now):
    db.execute("INSERT INTO machine_grant_events(grant_id,event,actor,reason,at) VALUES(?,?,?,?,?)",
               (key, event, actor, reason, now))


class SQLiteGrantStore:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    def create(self, grant, digest, actor, reason, guard):
        with closing(self.database.connect()) as db, self.database.transaction(db):
            guard(db)
            owner = db.execute("SELECT role FROM users WHERE username=? AND enabled=1",
                               (grant.owner,)).fetchone()
            if not owner or not grant.allowed(Role(owner[0])):
                raise PermissionDeniedError("授权人不可用或角色不足")
            db.execute("""INSERT INTO machine_grants
                (grant_id,name,owner,role,scopes_json,issued,expires,refresh_hash)
                VALUES(?,?,?,?,?,?,?,?)""", (grant.grant_id, grant.name, grant.owner,
                grant.role.value, json.dumps(sorted(grant.scopes)), grant.issued, grant.expires, digest))
            _audit(db, grant.grant_id, "grant", actor, reason, grant.issued)

    def grants(self):
        with closing(self.database.connect()) as db:
            return tuple(_decode(row) for row in db.execute("SELECT * FROM machine_grants ORDER BY issued DESC"))

    def revoke(self, key, actor, reason, now):
        with closing(self.database.connect()) as db, self.database.transaction(db):
            if db.execute("UPDATE machine_grants SET revoked=? WHERE grant_id=? AND revoked IS NULL",
                          (now, key)).rowcount:
                _audit(db, key, "revoke", actor, reason, now)
            row = db.execute("SELECT * FROM machine_grants WHERE grant_id=?", (key,)).fetchone()
            if not row:
                raise NotFoundError("授权不存在")
            return _decode(row)

    @staticmethod
    def _current(db, key, now):
        row = db.execute("""SELECT g.*,u.role AS current_role FROM machine_grants g
            JOIN users u ON u.username=g.owner WHERE g.grant_id=? AND u.enabled=1
            AND g.revoked IS NULL AND g.issued<=? AND g.expires>?""", (key, now, now)).fetchone()
        if row and _decode(row).allowed(Role(row["current_role"])):
            return row
        return None

    def access(self, key, digest, clock):
        with closing(self.database.connect()) as db:
            now = clock()
            row = self._current(db, key, now)
            if (row and row["access_hash"] and row["access_start"] <= now < row["access_end"]
                    and hmac.compare_digest(digest, row["access_hash"])):
                return _decode(row)
        return None

    def rotate(self, key, digest, successor, access, lifetime, clock, guard):
        with closing(self.database.connect()) as db, self.database.transaction(db):
            now = clock()
            row = self._current(db, key, now)
            if not row:
                return None
            grant = _decode(row)
            if not hmac.compare_digest(digest, row["refresh_hash"]):
                if db.execute("SELECT 1 FROM machine_refresh_history WHERE grant_id=? AND digest=?",
                              (key, digest)).fetchone():
                    db.execute("UPDATE machine_grants SET revoked=? WHERE grant_id=?", (now, key))
                    _audit(db, key, "replay", grant.actor, "已消费的刷新凭证再次出现", now)
                return None
            guard(db, grant)
            end = min(now + lifetime, grant.expires)
            db.execute("INSERT INTO machine_refresh_history VALUES(?,?)", (key, digest))
            db.execute("""UPDATE machine_grants SET refresh_hash=?,access_hash=?,access_start=?,
                       access_end=?,generation=generation+1 WHERE grant_id=?""",
                       (successor, access, now, end, key))
            _audit(db, key, "refresh", grant.actor, "轮换短期访问凭证", now)
            return end
