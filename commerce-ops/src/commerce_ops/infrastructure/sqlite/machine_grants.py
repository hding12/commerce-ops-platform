"""自营应用授权。所有轮换和重放处理在同一 BEGIN IMMEDIATE 中完成。"""
from contextlib import closing
import hmac
import json

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.errors import ConflictError, NotFoundError, PermissionDeniedError
from commerce_ops.application.system.machine_grants import Grant
from commerce_ops.application.contracts.capabilities import ROLE_ORDER
from .database import SQLiteDatabase


def _decode(row):
    return Grant(row["grant_id"], row["name"], row["owner"], Role(row["role"]),
                 frozenset(json.loads(row["scopes_json"])), row["issued"], row["expires"],
                 row["revoked"], row["generation"],
                 "current_role" in row.keys() and row["current_role"] == "admin")


def _audit(db, key, event, actor, reason, now):
    db.execute("INSERT INTO machine_grant_events(grant_id,event,actor,reason,at) VALUES(?,?,?,?,?)",
               (key, event, actor, reason, now))


def _web_admin(db, actor):
    if not db.execute("SELECT 1 FROM users WHERE username=? AND enabled=1 AND role='admin'", (actor,)).fetchone():
        raise PermissionDeniedError("管理员身份已失效")


def _claim(db, actor, web_key, action, grant_id):
    if web_key is None:
        return
    _web_admin(db, actor)
    previous = db.execute("SELECT action,grant_id FROM web_grant_requests WHERE actor=? AND request_key=?",
                          (actor, web_key)).fetchone()
    if previous:
        if action == "revoke" and tuple(previous) == (action, grant_id):
            return
        raise ConflictError("请求已处理，请刷新列表核对。凭证不能重复领取。")
    db.execute("INSERT INTO web_grant_requests VALUES(?,?,?,?)", (actor, web_key, action, grant_id))


class SQLiteGrantStore:
    def __init__(self, database: SQLiteDatabase):
        self.database = database

    def overview(self, actor):
        with closing(self.database.connect()) as db:
            db.execute("BEGIN")
            _web_admin(db, actor)
            owners = [dict(name=row[0], level=ROLE_ORDER.index(Role(row[1]))) for row in
                      db.execute("SELECT username,role FROM users WHERE enabled=1 ORDER BY username")]
            grants = [_decode(row) for row in db.execute("SELECT * FROM machine_grants ORDER BY issued DESC")]
            return owners, grants

    def create(self, grant, digest, actor, reason, guard, *, web_key=None):
        with closing(self.database.connect()) as db, self.database.transaction(db):
            _claim(db, actor, web_key, "create", grant.grant_id)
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

    def revoke(self, key, actor, reason, now, *, web_key=None):
        with closing(self.database.connect()) as db, self.database.transaction(db):
            _claim(db, actor, web_key, "revoke", key)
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

    def current(self, key, now):
        with closing(self.database.connect()) as db:
            row = self._current(db, key, now)
            return _decode(row) if row else None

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
