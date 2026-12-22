import pytest
"""
Tests for src/admin_api/service.py.

Honesty note (see README): fastapi/pydantic/mangum weren't installable in
this sandbox (pip's proxy 403'd every attempt, same restriction as pytest
in the earlier modules), so app.py's actual HTTP routing is untested this
session -- only imports it, doesn't exercise it. What IS tested here is
everything that doesn't depend on those packages: the field_name parsing
and update-plan logic (pure functions, no DB), plus the approve/reject
control flow exercised against a small hand-rolled fake psycopg2-shaped
cursor/connection (real database interaction is untested for the same
reason it's untested in product_scraper/pdf_parser/image_processor -- no
Postgres instance available in this sandbox).
"""
import re
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "admin_api"))

import service  # noqa: E402


# --- get_db_connection / _PooledConnection: module-level connection reuse
# across warm Lambda invocations -- REAL PERFORMANCE INCIDENT, Al: "admin
# spa is slow to load... what can we do to speed that up", root-caused to
# this function paying a fresh Secrets Manager call + Postgres handshake
# on EVERY request, even on an already-warm container (this function never
# got the same fix public_api's own get_db_connection got for task #296).
# Same fake-boto3/psycopg2-via-sys.modules technique and _ConnCache*
# naming-collision precaution as test_public_api_service.py's own version
# of this test block (see that file's comment on why the prefix matters --
# this file defines its own differently-shaped _FakeCursor/_FakeConn
# fixtures elsewhere). Every test resets service._cached_conn/
# _cached_secret first (module-level state persists across tests) and
# restores the real sys.modules entries in a finally block.

class _ConnCacheFakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, query, params=None):
        if self.conn.broken:
            raise RuntimeError("simulated dropped connection")


class _ConnCacheFakeConn:
    def __init__(self, host, broken=False):
        self.host = host
        self.broken = broken
        self.closed_flag = 0
        self.rollback_calls = 0

    def cursor(self):
        return _ConnCacheFakeCursor(self)

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed_flag = 1


class _ConnCacheFakePsycopg2:
    class OperationalError(Exception):
        pass

    def __init__(self, fail_hosts=None):
        self.fail_hosts = fail_hosts or set()
        self.connect_calls = []

    def connect(self, host, port, dbname, user, password):
        self.connect_calls.append(host)
        if host in self.fail_hosts:
            raise self.OperationalError(f"could not connect to {host}")
        return _ConnCacheFakeConn(host)


class _ConnCacheFakeSecretsManagerClient:
    def __init__(self, secrets_by_call):
        self.secrets_by_call = list(secrets_by_call)
        self.calls = 0

    def get_secret_value(self, SecretId):
        secret = self.secrets_by_call[min(self.calls, len(self.secrets_by_call) - 1)]
        self.calls += 1
        return {"SecretString": json.dumps(secret)}


class _ConnCacheFakeBoto3:
    def __init__(self, secretsmanager_client):
        self._client = secretsmanager_client

    def client(self, name):
        assert name == "secretsmanager"
        return self._client


def _install_conn_cache_fakes(fake_boto3, fake_psycopg2):
    real_boto3 = sys.modules.get("boto3")
    real_psycopg2 = sys.modules.get("psycopg2")
    sys.modules["boto3"] = fake_boto3
    sys.modules["psycopg2"] = fake_psycopg2
    os.environ["DB_SECRET_ARN"] = "arn:aws:secretsmanager:us-west-1:000000000000:secret:fake"

    def _restore():
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        if real_psycopg2 is not None:
            sys.modules["psycopg2"] = real_psycopg2
        else:
            del sys.modules["psycopg2"]
        del os.environ["DB_SECRET_ARN"]

    return _restore


def _reset_conn_cache():
    service._cached_conn = None
    service._cached_secret = None


def test_get_db_connection_opens_once_then_reuses_across_calls():
    _reset_conn_cache()
    secret = {"host": "db.example.internal", "dbname": "bowling", "username": "app", "password": "pw"}
    fake_psycopg2 = _ConnCacheFakePsycopg2()
    fake_client = _ConnCacheFakeSecretsManagerClient([secret])
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(fake_client), fake_psycopg2)
    try:
        conn1 = service.get_db_connection()
        conn2 = service.get_db_connection()
        conn3 = service.get_db_connection()

        assert conn1._conn is conn2._conn is conn3._conn  # same underlying psycopg2 connection
        assert len(fake_psycopg2.connect_calls) == 1  # only ONE real connect
        assert fake_client.calls == 1  # only ONE Secrets Manager round trip
    finally:
        restore()
        _reset_conn_cache()


def test_get_db_connection_close_rolls_back_instead_of_disconnecting():
    # The whole point of _PooledConnection: every one of app.py's ~90
    # route handlers already ends with `finally: conn.close()` -- that
    # must keep working unmodified, but "close" now means "release back
    # to the cache" (a rollback, safe no-op after a handler's own
    # conn.commit()), not "tear down the connection."
    _reset_conn_cache()
    secret = {"host": "db.example.internal", "dbname": "bowling", "username": "app", "password": "pw"}
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(_ConnCacheFakeSecretsManagerClient([secret])), _ConnCacheFakePsycopg2())
    try:
        conn = service.get_db_connection()
        conn.close()

        assert conn._conn.rollback_calls == 1
        assert conn._conn.closed_flag == 0  # NOT actually disconnected

        # And the underlying connection is still the one handed out next time.
        conn2 = service.get_db_connection()
        assert conn2._conn is conn._conn
    finally:
        restore()
        _reset_conn_cache()


def test_get_db_connection_does_not_set_autocommit():
    # Unlike public_api's read-only version, admin_api does writes --
    # every write path in service.py calls conn.commit() itself (see
    # e.g. approve_review_item), so forcing autocommit here would be
    # wrong, not just unnecessary.
    _reset_conn_cache()
    secret = {"host": "db.example.internal", "dbname": "bowling", "username": "app", "password": "pw"}
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(_ConnCacheFakeSecretsManagerClient([secret])), _ConnCacheFakePsycopg2())
    try:
        conn = service.get_db_connection()
        assert not hasattr(conn._conn, "autocommit") or conn._conn.autocommit is False
    finally:
        restore()
        _reset_conn_cache()


def test_get_db_connection_reconnects_when_cached_connection_is_dead():
    _reset_conn_cache()
    secret = {"host": "db.example.internal", "dbname": "bowling", "username": "app", "password": "pw"}
    fake_psycopg2 = _ConnCacheFakePsycopg2()
    fake_client = _ConnCacheFakeSecretsManagerClient([secret])
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(fake_client), fake_psycopg2)
    try:
        conn1 = service.get_db_connection()
        conn1._conn.broken = True  # simulate the server/network dropping it silently

        conn2 = service.get_db_connection()

        assert conn2._conn is not conn1._conn
        assert len(fake_psycopg2.connect_calls) == 2  # health check failed -- real reconnect
        assert fake_client.calls == 1  # cached secret still reused
    finally:
        restore()
        _reset_conn_cache()


def test_get_db_connection_refetches_secret_when_cached_one_is_stale():
    _reset_conn_cache()
    old_secret = {"host": "old.example.internal", "dbname": "bowling", "username": "app", "password": "stale"}
    new_secret = {"host": "new.example.internal", "dbname": "bowling", "username": "app", "password": "fresh"}
    fake_psycopg2 = _ConnCacheFakePsycopg2(fail_hosts={"old.example.internal"})
    fake_client = _ConnCacheFakeSecretsManagerClient([old_secret, new_secret])
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(fake_client), fake_psycopg2)
    try:
        conn = service.get_db_connection()

        assert conn._conn.host == "new.example.internal"
        assert fake_client.calls == 2  # first (stale) + forced re-fetch
        assert fake_psycopg2.connect_calls == ["old.example.internal", "new.example.internal"]
    finally:
        restore()
        _reset_conn_cache()


def test_pooled_connection_delegates_arbitrary_attributes_to_real_connection():
    # cursor(), and anything else app.py/service.py might call on the
    # connection, must pass through transparently -- close() is the
    # only method _PooledConnection overrides.
    _reset_conn_cache()
    secret = {"host": "db.example.internal", "dbname": "bowling", "username": "app", "password": "pw"}
    restore = _install_conn_cache_fakes(_ConnCacheFakeBoto3(_ConnCacheFakeSecretsManagerClient([secret])), _ConnCacheFakePsycopg2())
    try:
        conn = service.get_db_connection()
        assert conn.host == "db.example.internal"
        with conn.cursor() as cur:
            cur.execute("select 1")  # doesn't raise
    finally:
        restore()
        _reset_conn_cache()


# --- resolve_caller_from_event (task #468, admin SPA users) ---

def test_resolve_caller_from_event_extracts_cognito_user_context():
    event = {"requestContext": {"authorizer": {"lambda": {
        "caller_type": "user", "resolved_by": "al@bowlerdepot.com", "role": "admin",
    }}}}
    assert service.resolve_caller_from_event(event) == {
        "caller_type": "user", "resolved_by": "al@bowlerdepot.com", "role": "admin",
    }


def test_resolve_caller_from_event_extracts_automation_context():
    event = {"requestContext": {"authorizer": {"lambda": {
        "caller_type": "automation", "resolved_by": "automation", "role": "admin",
    }}}}
    assert service.resolve_caller_from_event(event) == {
        "caller_type": "automation", "resolved_by": "automation", "role": "admin",
    }


def test_resolve_caller_from_event_defaults_when_context_missing():
    # Shouldn't happen for a real deployed request (AdminHttpApi's
    # DefaultAuthorizer always runs first and always returns a context on
    # success), but must degrade to a safe, non-crashing default rather
    # than KeyError -- see the function's own docstring for why "admin"
    # (not "editor") is the safe fallback role given nothing is gated on
    # role yet.
    assert service.resolve_caller_from_event({}) == {
        "caller_type": "unknown", "resolved_by": "unknown", "role": "admin",
    }
    assert service.resolve_caller_from_event(None) == {
        "caller_type": "unknown", "resolved_by": "unknown", "role": "admin",
    }


def test_resolve_caller_from_event_defaults_when_authorizer_shape_partial():
    # requestContext present but no authorizer/lambda nesting -- same
    # defensive default, not a crash.
    assert service.resolve_caller_from_event({"requestContext": {}}) == {
        "caller_type": "unknown", "resolved_by": "unknown", "role": "admin",
    }


# --- parse_review_field_name / build_update_plan: pure, no DB ---

def test_parse_sku_scoped_field_name():
    assert service.parse_review_field_name("rg_16lb") == {"scope": "sku", "column": "rg", "weight_lbs": 16}
    assert service.parse_review_field_name("mass_bias_9lb") == {"scope": "sku", "column": "mass_bias", "weight_lbs": 9}


def test_parse_product_scoped_field_name():
    assert service.parse_review_field_name("color") == {"scope": "product", "column": "color"}
    assert service.parse_review_field_name("published") == {"scope": "product", "column": "published"}


def test_parse_unrecognized_field_name_raises():
    """The injection guard: field_name ultimately becomes a SQL column
    name in execute_update_plan, so anything not in the whitelist or
    matching the SKU pattern must be rejected, not passed through."""
    try:
        service.parse_review_field_name("id; drop table products; --")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_parse_unrecognized_plain_field_name_raises():
    """A real product column that's simply NOT on the updatable whitelist
    (e.g. brand_id -- changing a product's brand via a review approval
    isn't a sane operation) should also be rejected."""
    try:
        service.parse_review_field_name("brand_id")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_build_update_plan_sku_field_casts_to_float():
    plan = service.build_update_plan("rg_16lb", "2.557")
    assert plan == {
        "table": "product_skus",
        "column": "rg",
        "value": 2.557,
        "where": {"weight_lbs": 16},
    }


def test_build_update_plan_product_field_stays_text():
    plan = service.build_update_plan("color", "Purple / Grey")
    assert plan == {
        "table": "products",
        "column": "color",
        "value": "Purple / Grey",
        "where": {},
    }


def test_build_update_plan_published_casts_to_bool():
    assert service.build_update_plan("published", "true")["value"] is True
    assert service.build_update_plan("published", "false")["value"] is False


# --- Fake DB layer: exercises execute_update_plan / approve / reject flow ---

class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._last_result = None
        self._rows = []
        self.description = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        params = params or []
        q = " ".join(query.split())  # normalize whitespace for matching

        if q.startswith("update product_skus set"):
            column = q.split("set ", 1)[1].split(" =", 1)[0]
            value, product_id, weight_lbs = params
            key = (product_id, weight_lbs)
            self.db["product_skus"].setdefault(key, {})[column] = value
            self._last_result = None

        elif q.startswith("update products set finish_") and q.endswith("where id = %s"):
            # backfill_finish_categories' write (runbook 6gh): any of
            # finish_category / finish_type / finish_grit, only the ones
            # that changed, so the column list is read off the SQL.
            cols = re.findall(r"(finish_\w+) = %s", q)
            row = self.db["products"].setdefault(params[-1], {})
            for col, value in zip(cols, params[:-1]):
                row[col] = value
            self._last_result = None

        elif q.startswith("update products set video_reviews_summary"):
            # More specific than (and must be checked before) the generic
            # single-column "update products set" branch below -- store_rollup
            # sets three columns in one statement, not one.
            rollup_text, video_count, product_id = params
            row = self.db["products"].setdefault(product_id, {})
            row["video_reviews_summary"] = rollup_text
            row["video_reviews_summary_video_count"] = video_count
            row["video_reviews_summary_updated_at"] = "now"
            self._last_result = None

        elif q.startswith("update products set oil_rating") and "(oil_motion_source = 'estimated' or oil_rating is null)" in q:
            # reestimate_plotter_positions' per-row write (v3): overwrites
            # an 'estimated' row or fills a null one, never 'chart'/'manual'
            # -- re-checked in the WHERE clause at write time.
            oil_rating, motion_rating, product_id = params
            row = self.db["products"].get(product_id)
            self._last_result = None
            if row is not None and (row.get("oil_motion_source") == "estimated" or row.get("oil_rating") is None):
                row["oil_rating"] = oil_rating
                row["motion_rating"] = motion_rating
                row["oil_motion_source"] = "estimated"
                self._last_result = (product_id,)
            self.description = [("id",)]

        elif q.startswith("update products set oil_rating") and "oil_motion_source = 'estimated'" in q:
            # backfill_estimated_plotter_positions' per-row write -- more
            # specific than (and must be checked before) set_plotter_
            # position's own branch below: literal 'estimated' in the SQL
            # itself (not a %s placeholder), 3 params, and the "and
            # oil_rating is null" not-clobber guard baked into the query
            # text rather than passed as a parameter.
            oil_rating, motion_rating, product_id = params
            row = self.db["products"].get(product_id)
            self._last_result = None
            if row is not None and row.get("oil_rating") is None:
                row["oil_rating"] = oil_rating
                row["motion_rating"] = motion_rating
                row["oil_motion_source"] = "estimated"
                self._last_result = (product_id,)
            self.description = [("id",)]

        elif q.startswith("update products set oil_rating"):
            # set_plotter_position -- source is now a real 4th param
            # (migration 012), not hardcoded.
            oil_rating, motion_rating, source, product_id = params
            row = self.db["products"].get(product_id)
            self._last_result = None
            if row is not None:
                row["oil_rating"] = oil_rating
                row["motion_rating"] = motion_rating
                row["oil_motion_source"] = source
                self._last_result = (product_id,)
            self.description = [("id",)]

        elif q.startswith("select p.id, p.oil_rating, p.motion_rating, p.oil_motion_source, c.core_type"):
            # _fetch_plotter_estimate_inputs (v3) -- reestimate_plotter_
            # positions (estimated OR null) or backfill_estimated_plotter_
            # positions (null only), told apart by the WHERE text. Flat read
            # off each product dict (fixtures set core_type/finish_category/
            # max_price directly), same simplification as the rest of this
            # fake. product_type defaults to 'ball' when a fixture omits it.
            include_estimated = "p.oil_motion_source = 'estimated' or p.oil_rating is null" in q
            rows = []
            for pid, row in self.db["products"].items():
                if row.get("product_type", "ball") != "ball":
                    continue
                if row.get("oil_rating") is None or (include_estimated and row.get("oil_motion_source") == "estimated"):
                    rows.append((pid, row.get("oil_rating"), row.get("motion_rating"), row.get("oil_motion_source"),
                                 row.get("core_type"), row.get("coverstock_type"), row.get("coverstock_material"),
                                 row.get("has_particle"), row.get("finish_category"), row.get("finish_grit"),
                                 row.get("max_price")))
            self._rows = rows
            self.description = [("id",), ("oil_rating",), ("motion_rating",), ("oil_motion_source",), ("core_type",),
                                ("coverstock_type",), ("coverstock_material",), ("has_particle",),
                                ("finish_category",), ("finish_grit",), ("max_price",)]

        elif q.startswith("select product_id, weight_lbs, rg, differential, mass_bias from product_skus"):
            (product_ids,) = params
            rows = [
                (sku["product_id"], sku["weight_lbs"], sku.get("rg"), sku["differential"], sku.get("mass_bias"))
                for sku in self.db.get("product_skus_plotter", [])
                if sku["product_id"] in product_ids and sku["differential"] is not None
            ]
            self._rows = rows
            self.description = [("product_id",), ("weight_lbs",), ("rg",), ("differential",), ("mass_bias",)]

        elif q.startswith("update products set") and "returning id" not in q:
            column = q.split("set ", 1)[1].split(" =", 1)[0]
            value, product_id = params
            self.db["products"].setdefault(product_id, {})[column] = value
            self._last_result = None

        elif q.startswith("update review_queue set status = 'approved'"):
            resolved_by, review_id = params
            row = self.db["review_queue"][review_id]
            row["status"] = "approved"
            row["resolved_by"] = resolved_by
            self._last_result = None

        elif q.startswith("update review_queue set status = 'rejected'"):
            resolved_by, note, review_id = params
            row = self.db["review_queue"][review_id]
            row["status"] = "rejected"
            row["resolved_by"] = resolved_by
            row["reason"] = f"{row.get('reason') or ''} | {note}".strip(" |")
            self._last_result = None

        elif q.startswith("select status from review_queue"):
            (review_id,) = params
            row = self.db["review_queue"].get(review_id)
            self._last_result = (row["status"],) if row else None
            self.description = [("status",)]

        elif q.startswith("update product_videos set status = 'approved'"):
            resolved_by, video_id = params
            row = self.db["product_videos"][video_id]
            row["status"] = "approved"
            row["resolved_by"] = resolved_by
            self._last_result = None

        elif q.startswith("update product_videos set status = 'rejected'"):
            resolved_by, video_id = params
            row = self.db["product_videos"][video_id]
            row["status"] = "rejected"
            row["resolved_by"] = resolved_by
            self._last_result = None

        elif q.startswith("update product_videos set status = 'pending'"):
            # restore_video_candidate's undo -- clears resolved_at/
            # resolved_by too (see its own docstring for why), so this
            # fake mirrors that by resetting both, not just status.
            (video_id,) = params
            row = self.db["product_videos"][video_id]
            row["status"] = "pending"
            row["resolved_by"] = None
            row["resolved_at"] = None
            self._last_result = None

        elif q.startswith("select status, youtube_video_id from product_videos"):
            (video_id,) = params
            row = self.db["product_videos"].get(video_id)
            self._last_result = (row["status"], row["youtube_video_id"]) if row else None
            self.description = [("status",), ("youtube_video_id",)]

        elif q.startswith("select status from product_videos"):
            (video_id,) = params
            row = self.db["product_videos"].get(video_id)
            self._last_result = (row["status"],) if row else None
            self.description = [("status",)]

        elif q.startswith("select id, youtube_video_id from product_videos"):
            (video_id,) = params
            row = self.db["product_videos"].get(video_id)
            self._last_result = (row["id"], row["youtube_video_id"]) if row else None
            self.description = [("id",), ("youtube_video_id",)]

        elif q.startswith("select url, brand_id, source_platform from products"):
            (product_id,) = params
            row = self.db["products"].get(product_id)
            self._last_result = (row["url"], row["brand_id"], row["source_platform"]) if row else None
            self.description = [("url",), ("brand_id",), ("source_platform",)]

        elif q.startswith("select id from products"):
            (product_id,) = params
            row = self.db["products"].get(product_id)
            # "products" here doubles as the update-plan sink elsewhere in
            # this file (setdefault(product_id, {})), so a product "exists"
            # for this fake if its key is present at all, whatever its value.
            self._last_result = (product_id,) if product_id in self.db["products"] else None
            self.description = [("id",)]

        elif q.startswith("select id, transcript, summary, status from product_videos where product_id = %s and youtube_video_id = %s"):
            # reassign_video_candidate's conflict-lookup at the target product.
            target_product_id, youtube_video_id = params
            match = next(
                (v for v in self.db["product_videos"].values()
                 if v["product_id"] == target_product_id and v["youtube_video_id"] == youtube_video_id),
                None,
            )
            self._last_result = (
                (match["id"], match.get("transcript"), match.get("summary"), match["status"]) if match else None
            )
            self.description = [("id",), ("transcript",), ("summary",), ("status",)]

        elif q.startswith("select product_id, youtube_video_id, title, channel_title, published_at"):
            # reassign_video_candidate's full-row fetch of the origin row.
            (video_id,) = params
            row = self.db["product_videos"].get(video_id)
            self._last_result = (
                (row["product_id"], row["youtube_video_id"], row.get("title"), row.get("channel_title"),
                 row.get("published_at"), row.get("thumbnail_url"), row.get("match_query"),
                 row.get("match_confidence"), row.get("transcript"), row.get("transcript_note"),
                 row.get("summary"), row["status"], row.get("source"))
                if row else None
            )
            self.description = [
                ("product_id",), ("youtube_video_id",), ("title",), ("channel_title",), ("published_at",),
                ("thumbnail_url",), ("match_query",), ("match_confidence",), ("transcript",),
                ("transcript_note",), ("summary",), ("status",), ("source",),
            ]

        elif q.startswith("insert into product_videos") and "returning id" in q:
            # reassign_video_candidate's no-conflict path: a fresh row on
            # the target product carrying over the origin's content.
            (product_id, youtube_video_id, title, channel_title, published_at,
             thumbnail_url, match_query, match_confidence, transcript,
             transcript_note, summary, status, source) = params
            self.db.setdefault("_video_id_seq", 0)
            self.db["_video_id_seq"] += 1
            new_id = f"vid-new-{self.db['_video_id_seq']}"
            self.db["product_videos"][new_id] = {
                "id": new_id, "product_id": product_id, "youtube_video_id": youtube_video_id,
                "title": title, "channel_title": channel_title, "published_at": published_at,
                "thumbnail_url": thumbnail_url, "match_query": match_query, "match_confidence": match_confidence,
                "transcript": transcript, "transcript_note": transcript_note, "summary": summary,
                "status": status, "source": source,
            }
            self._last_result = (new_id,)
            self.description = [("id",)]

        elif q.startswith("update product_videos set") and "returning id" in q:
            # reassign_video_candidate's merge-into-existing-target-row
            # backfill -- dynamic column list, same pattern as
            # update_product_image's fake branch above. Last param is
            # always the target row's id.
            video_id = params[-1]
            set_clause_text = q.split("set ", 1)[1].split(" where", 1)[0]
            columns = [c.split(" =", 1)[0].strip() for c in set_clause_text.split(",")]
            row = self.db["product_videos"].get(video_id)
            if row is not None:
                for column, value in zip(columns, params[:-1]):
                    row[column] = value
                self._last_result = (video_id,)
            else:
                self._last_result = None
            self.description = [("id",)]

        elif q.startswith("select id from product_videos where id = %s"):
            (video_id,) = params
            row = self.db["product_videos"].get(video_id)
            self._last_result = (row["id"],) if row else None
            self.description = [("id",)]

        elif q.startswith("delete from product_videos where id = %s"):
            (video_id,) = params
            self.db["product_videos"].pop(video_id, None)
            self._last_result = None

        elif q.startswith("select summary from product_videos"):
            (product_id,) = params
            matches = [
                v for v in self.db["product_videos"].values()
                if v.get("product_id") == product_id and v.get("status") == "approved" and v.get("summary") is not None
            ]
            matches.sort(key=lambda v: (v.get("created_at", ""), v["id"]))
            self._rows = [(v["summary"],) for v in matches]
            self.description = [("summary",)]

        elif q.startswith("select p.id, p.name, b.name as brand_name, p.description from products p"):
            (product_id,) = params
            row = self.db["products"].get(product_id)
            self._last_result = (product_id, row["name"], row["brand_name"], row.get("description")) if row else None
            self.description = [("id",), ("name",), ("brand_name",), ("description",)]

        elif q.startswith("select id, name from brands order by name"):
            rows = sorted(self.db["brands"].values(), key=lambda b: b["name"])
            self._rows = [(b["id"], b["name"]) for b in rows]
            self.description = [("id",), ("name",)]

        elif q.startswith("select product_id, min(created_at) from product_videos group by product_id"):
            by_product = {}
            for v in self.db["product_videos"].values():
                pid = v["product_id"]
                created_at = v["created_at"]
                if pid not in by_product or created_at < by_product[pid]:
                    by_product[pid] = created_at
            self._rows = list(by_product.items())
            self.description = [("product_id",), ("min",)]

        elif q.startswith("update products set last_video_discovery_at = %s where id = %s and last_video_discovery_at is null"):
            earliest, product_id = params
            row = self.db["products"].get(product_id)
            if row is not None and row.get("last_video_discovery_at") is None:
                row["last_video_discovery_at"] = earliest
                self._last_result = (product_id,)
            else:
                self._last_result = None
            self.description = [("id",)]

        elif q.startswith("update product_images set is_thumbnail = false where product_id"):
            product_id, keep_image_id = params
            for row in self.db.get("product_images", {}).values():
                if row["product_id"] == product_id and row["id"] != keep_image_id:
                    row["is_thumbnail"] = False
            self._last_result = None

        elif q.startswith("update product_images set display_order"):
            display_order, image_id, product_id = params
            row = self.db.get("product_images", {}).get(image_id)
            if row is not None and row["product_id"] == product_id:
                row["display_order"] = display_order
            self._last_result = None

        elif q.startswith("update product_images set") and "returning id" in q:
            # Dynamic column list (see service.update_product_image) --
            # the last two params are always (image_id, product_id); every
            # param before that maps positionally onto the SET clauses
            # this query text was built with, in the same order.
            image_id, product_id = params[-2], params[-1]
            set_clause_text = q.split("set ", 1)[1].split(" where", 1)[0]
            columns = [c.split(" =", 1)[0].strip() for c in set_clause_text.split(",")]
            row = self.db.get("product_images", {}).get(image_id)
            if row is not None and row["product_id"] == product_id:
                for column, value in zip(columns, params[:-2]):
                    row[column] = value
                self._last_result = (image_id,)
            else:
                self._last_result = None
            self.description = [("id",)]

        elif q.startswith("select id from product_images where id = %s and product_id = %s"):
            image_id, product_id = params
            row = self.db.get("product_images", {}).get(image_id)
            found = row is not None and row["product_id"] == product_id
            self._last_result = (image_id,) if found else None
            self.description = [("id",)]

        elif q.startswith("update products p set status = du.status_path"):
            # backfill_netsuite_status: no params, pure join-and-correct.
            # Mirrors the real UPDATE ... FROM's WHERE clause exactly:
            # matched by url, netsuite-only, discovered status_path must be
            # non-null and actually differ from what's currently stored.
            discovered = self.db.get("discovered_urls", {})
            corrected_ids = []
            for product_id, row in self.db["products"].items():
                if row.get("source_platform") != "netsuite":
                    continue
                status_path = discovered.get(row.get("url"))
                if status_path is None:
                    continue
                if status_path != row.get("status"):
                    row["status"] = status_path
                    corrected_ids.append(product_id)
            self._rows = [(pid,) for pid in corrected_ids]
            self.description = [("id",)]

        # --- price tracking (migration 014/015): create_price_site/
        # update_price_site/delete_price_site, create_product_price_source/
        # update_product_price_source/delete_product_price_source, and
        # approve_price_source/reject_price_source/restore_price_source
        # (same status-transition shape as the product_videos branches
        # above). The read-only list_price_sites/list_product_price_
        # sources/list_price_sources/get_price_history queries are
        # exercised via _QueryCapturingConnection instead (SQL-shape
        # assertions only, same convention list_cores/list_coverstocks
        # tests already use) -- not modeled here.

        elif q.startswith("insert into price_sites"):
            # 016_price_tracking_bigcommerce.sql added fetch_method/
            # api_provider/base_url to this INSERT's column list --
            # params always has all 8 now (create_price_site's own
            # fetch_method default is "scrape", not None, so this never
            # needs an older/shorter-params fallback).
            (name, search_url_template, result_link_selector, default_css_selector, notes,
             fetch_method, api_provider, base_url) = params
            self.db.setdefault("_price_site_id_seq", 0)
            self.db["_price_site_id_seq"] += 1
            new_id = f"site-new-{self.db['_price_site_id_seq']}"
            self.db.setdefault("price_sites", {})[new_id] = {
                "id": new_id, "name": name, "search_url_template": search_url_template,
                "result_link_selector": result_link_selector, "default_css_selector": default_css_selector,
                "notes": notes, "is_active": True,
                "fetch_method": fetch_method, "api_provider": api_provider, "base_url": base_url,
            }
            self._last_result = (new_id,)
            self.description = [("id",)]

        elif q.startswith("select id from price_sites where id = %s"):
            (site_id,) = params
            row = self.db.get("price_sites", {}).get(site_id)
            self._last_result = (row["id"],) if row else None
            self.description = [("id",)]

        elif q.startswith("update price_sites set") and "returning id" in q:
            site_id = params[-1]
            set_clause_text = q.split("set ", 1)[1].split(" where", 1)[0]
            columns = [c.split(" =", 1)[0].strip() for c in set_clause_text.split(",")]
            row = self.db.get("price_sites", {}).get(site_id)
            if row is not None:
                for column, value in zip(columns, params[:-1]):
                    row[column] = value
                self._last_result = (site_id,)
            else:
                self._last_result = None
            self.description = [("id",)]

        elif q.startswith("delete from price_sites where id = %s"):
            (site_id,) = params
            existed = site_id in self.db.get("price_sites", {})
            self.db.get("price_sites", {}).pop(site_id, None)
            self._last_result = (site_id,) if existed else None
            self.description = [("id",)]

        elif q.startswith("insert into product_price_sources") and "'approved', 'manual'" in q:
            # create_product_price_source's manual-override path --
            # distinct branch from discovery's own insert (which price_
            # checker, not admin_api, ever calls -- see that module's own
            # tests) since the column list/status/source differ.
            # external_product_id (016_price_tracking_bigcommerce.sql) is
            # the 5th column now, before resolved_by.
            product_id, price_site_id, product_url, css_selector, external_product_id, resolved_by = params
            self.db.setdefault("_price_source_id_seq", 0)
            self.db["_price_source_id_seq"] += 1
            new_id = f"src-new-{self.db['_price_source_id_seq']}"
            self.db.setdefault("product_price_sources", {})[new_id] = {
                "id": new_id, "product_id": product_id, "price_site_id": price_site_id,
                "product_url": product_url, "css_selector": css_selector, "is_active": True,
                "last_checked_at": None, "status": "approved", "source": "manual",
                "match_query": None, "match_confidence": None, "resolved_by": resolved_by,
                "external_product_id": external_product_id,
            }
            self._last_result = (new_id,)
            self.description = [("id",)]

        elif q.startswith("select id from product_price_sources where id = %s"):
            (source_id,) = params
            row = self.db.get("product_price_sources", {}).get(source_id)
            self._last_result = (row["id"],) if row else None
            self.description = [("id",)]

        elif q.startswith("select status from product_price_sources where id = %s"):
            (source_id,) = params
            row = self.db.get("product_price_sources", {}).get(source_id)
            self._last_result = (row["status"],) if row else None
            self.description = [("status",)]

        elif q.startswith("update product_price_sources set status = 'approved'"):
            resolved_by, source_id = params
            row = self.db["product_price_sources"][source_id]
            row["status"] = "approved"
            row["resolved_by"] = resolved_by
            self._last_result = None

        elif q.startswith("update product_price_sources set status = 'rejected'"):
            resolved_by, source_id = params
            row = self.db["product_price_sources"][source_id]
            row["status"] = "rejected"
            row["resolved_by"] = resolved_by
            self._last_result = None

        elif q.startswith("update product_price_sources set status = 'pending'"):
            # restore_price_source's undo -- clears resolved_at/resolved_by
            # too, same as restore_video_candidate's FakeCursor branch.
            (source_id,) = params
            row = self.db["product_price_sources"][source_id]
            row["status"] = "pending"
            row["resolved_by"] = None
            row["resolved_at"] = None
            self._last_result = None

        elif q.startswith("update product_price_sources set") and "returning id" in q:
            source_id = params[-1]
            set_clause_text = q.split("set ", 1)[1].split(" where", 1)[0]
            clauses = [c.split(" =", 1) for c in set_clause_text.split(",")]
            row = self.db.get("product_price_sources", {}).get(source_id)
            if row is not None:
                values = iter(params[:-1])
                for column, rhs in clauses:
                    # "inactive_reason = null" (6fz) is a literal, not a %s param.
                    row[column.strip()] = None if rhs.strip() == "null" else next(values)
                self._last_result = (source_id,)
            else:
                self._last_result = None
            self.description = [("id",)]

        elif q.startswith("delete from product_price_sources where id = %s"):
            (source_id,) = params
            existed = source_id in self.db.get("product_price_sources", {})
            self.db.get("product_price_sources", {}).pop(source_id, None)
            self._last_result = (source_id,) if existed else None
            self.description = [("id",)]

        elif q.startswith("select count(*) from product_price_sources where status = 'pending'"):
            count = sum(1 for r in self.db.get("product_price_sources", {}).values() if r.get("status") == "pending")
            self._last_result = (count,)
            self.description = [("count",)]

        elif q.startswith("select id, product_id, price_site_id, product_url, status, is_active, created_at"):
            # dedupe_product_price_sources' own full-table scan.
            rows = list(self.db.get("product_price_sources", {}).values())
            rows.sort(key=lambda r: (r["product_id"], r["price_site_id"], r.get("created_at") or ""))
            self._rows = [
                (r["id"], r["product_id"], r["price_site_id"], r["product_url"],
                 r["status"], r.get("is_active", True), r.get("created_at"))
                for r in rows
            ]
            self.description = [
                ("id",), ("product_id",), ("price_site_id",), ("product_url",),
                ("status",), ("is_active",), ("created_at",),
            ]

        elif q.startswith("update product_price_sources set product_url = %s where id"):
            product_url, source_id = params
            self.db["product_price_sources"][source_id]["product_url"] = product_url
            self._last_result = None

        elif q.startswith("update product_price_history set price_source_id"):
            new_id, old_id = params
            for row in self.db.get("product_price_history", []):
                if row["price_source_id"] == old_id:
                    row["price_source_id"] = new_id
            self._last_result = None

        elif q.startswith("update product_sku_stock_history set price_source_id"):
            new_id, old_id = params
            for row in self.db.get("product_sku_stock_history", []):
                if row["price_source_id"] == old_id:
                    row["price_source_id"] = new_id
            self._last_result = None

        # --- 021_blocked_video_channels.sql: the competitor-channel
        # filter feeding bowlerdepot_video_sync's list_videos_needing_
        # sync (Al: "some of these videos are from our competitors and we
        # should avoid putting those on there"). db["blocked_video_channels"]
        # is a plain dict keyed by id, same shape as db["price_sites"].

        elif q.startswith("select id, channel_title, note, created_at from blocked_video_channels order by created_at desc"):
            rows = sorted(
                self.db.get("blocked_video_channels", {}).values(),
                key=lambda r: r.get("created_at") or "", reverse=True,
            )
            self._rows = [(r["id"], r["channel_title"], r.get("note"), r.get("created_at")) for r in rows]
            self.description = [("id",), ("channel_title",), ("note",), ("created_at",)]

        elif q.startswith("insert into blocked_video_channels"):
            channel_title, note = params
            existing = next(
                (r for r in self.db.get("blocked_video_channels", {}).values()
                 if r["channel_title"].lower() == channel_title.lower()),
                None,
            )
            if existing is not None:
                # on conflict (lower(channel_title)) do nothing -- no row
                # returned, service.create_blocked_channel falls back to
                # the lookup-by-lower(channel_title) select below.
                self._last_result = None
            else:
                self.db.setdefault("_blocked_channel_id_seq", 0)
                self.db["_blocked_channel_id_seq"] += 1
                new_id = f"blocked-new-{self.db['_blocked_channel_id_seq']}"
                row = {"id": new_id, "channel_title": channel_title, "note": note, "created_at": "now"}
                self.db.setdefault("blocked_video_channels", {})[new_id] = row
                self._last_result = (row["id"], row["channel_title"], row["note"], row["created_at"])
            self.description = [("id",), ("channel_title",), ("note",), ("created_at",)]

        elif q.startswith("insert into transcript_fetcher_runs"):
            # record_transcript_fetcher_run (032_transcript_fetcher_runs.sql)
            # -- plain append, no dedupe/conflict handling (unlike blocked_
            # video_channels above), see that function's own docstring.
            fetcher_name, total, got_transcript, no_captions, errors = params
            self.db.setdefault("_transcript_fetcher_run_id_seq", 0)
            self.db["_transcript_fetcher_run_id_seq"] += 1
            new_id = f"transcript-run-{self.db['_transcript_fetcher_run_id_seq']}"
            row = {
                "id": new_id, "fetcher_name": fetcher_name, "ran_at": "now",
                "total": total, "got_transcript": got_transcript,
                "no_captions": no_captions, "errors": errors,
            }
            self.db.setdefault("transcript_fetcher_runs", {})[new_id] = row
            self._last_result = (row["id"], row["fetcher_name"], row["ran_at"],
                                  row["total"], row["got_transcript"], row["no_captions"], row["errors"])
            self.description = [("id",), ("fetcher_name",), ("ran_at",),
                                 ("total",), ("got_transcript",), ("no_captions",), ("errors",)]

        elif q.startswith("select id, channel_title, note, created_at from blocked_video_channels where lower(channel_title)"):
            (channel_title,) = params
            row = next(
                (r for r in self.db.get("blocked_video_channels", {}).values()
                 if r["channel_title"].lower() == channel_title.lower()),
                None,
            )
            self._last_result = (row["id"], row["channel_title"], row.get("note"), row.get("created_at")) if row else None
            self.description = [("id",), ("channel_title",), ("note",), ("created_at",)]

        elif q.startswith("delete from blocked_video_channels where id = %s"):
            (channel_id,) = params
            existed = channel_id in self.db.get("blocked_video_channels", {})
            self.db.get("blocked_video_channels", {}).pop(channel_id, None)
            self._last_result = (channel_id,) if existed else None
            self.description = [("id",)]

        # --- 027_manual_seed_urls.sql: orphan-page catch for url_discovery
        # Lambdas (real Storm Equinox incident, 2026-09-04 -- see that
        # migration's own header comment). db["manual_seed_urls"] rows
        # carry brand_name directly (fixtures set it), same "flat dict, no
        # real join" simplification the product_articles section just
        # below already uses for its own products/brands join.

        elif q.startswith("select m.id, m.brand_id, b.name as brand_name, m.url, m.note, m.created_at from manual_seed_urls"):
            rows = sorted(
                self.db.get("manual_seed_urls", {}).values(),
                key=lambda r: r.get("created_at") or "", reverse=True,
            )
            self._rows = [
                (r["id"], r["brand_id"], r.get("brand_name"), r["url"], r.get("note"), r.get("created_at"))
                for r in rows
            ]
            self.description = [("id",), ("brand_id",), ("brand_name",), ("url",), ("note",), ("created_at",)]

        elif q.startswith("insert into manual_seed_urls"):
            brand_id, url, note = params
            existing = next(
                (r for r in self.db.get("manual_seed_urls", {}).values() if r["url"] == url),
                None,
            )
            if existing is not None:
                # on conflict (url) do nothing -- no row returned,
                # service.create_manual_seed_url falls back to the
                # lookup-by-url select below.
                self._last_result = None
            else:
                self.db.setdefault("_manual_seed_url_id_seq", 0)
                self.db["_manual_seed_url_id_seq"] += 1
                new_id = f"seed-new-{self.db['_manual_seed_url_id_seq']}"
                row = {"id": new_id, "brand_id": brand_id, "url": url, "note": note, "created_at": "now"}
                self.db.setdefault("manual_seed_urls", {})[new_id] = row
                self._last_result = (row["id"], row["brand_id"], row["url"], row["note"], row["created_at"])
            self.description = [("id",), ("brand_id",), ("url",), ("note",), ("created_at",)]

        elif q.startswith("select id, brand_id, url, note, created_at from manual_seed_urls where url = %s"):
            (url,) = params
            row = next(
                (r for r in self.db.get("manual_seed_urls", {}).values() if r["url"] == url),
                None,
            )
            self._last_result = (row["id"], row["brand_id"], row["url"], row.get("note"), row.get("created_at")) if row else None
            self.description = [("id",), ("brand_id",), ("url",), ("note",), ("created_at",)]

        elif q.startswith("delete from manual_seed_urls where id = %s"):
            (seed_id,) = params
            existed = seed_id in self.db.get("manual_seed_urls", {})
            self.db.get("manual_seed_urls", {}).pop(seed_id, None)
            self._last_result = (seed_id,) if existed else None
            self.description = [("id",)]

        # --- 022_product_articles.sql: ball-review article review workflow
        # (Al: "this could be the backend that pulls together all the
        # creative and content for the frontend"). db["product_articles"]
        # rows carry product_name/brand_name directly on the row -- same
        # "flat dict, no real join" simplification blocked_video_channels'
        # own section above uses; this fake doesn't model an actual SQL
        # join against separate products/brands tables.

        elif q.startswith("select pa.id, pa.product_id, p.name as product_name, b.name as brand_name"):
            rows = list(self.db.get("product_articles", {}).values())
            remaining = list(params)
            # Params order mirrors service.list_articles' own conditions
            # list: status (if given), then product_id (if given), then
            # limit/offset always last -- see that function's docstring.
            if "pa.status = %s" in q:
                status = remaining.pop(0)
                rows = [r for r in rows if r["status"] == status]
            if "pa.product_id = %s" in q:
                product_id = remaining.pop(0)
                rows = [r for r in rows if r["product_id"] == product_id]
            rows.sort(key=lambda r: (r.get("created_at") or "", r["id"]), reverse=True)
            # 034_product_article_generation_status.sql -- left join onto
            # the live generation-status marker table, keyed by product_id
            # (not article id -- a first-time generate-article has no
            # product_articles row yet but can still be "generating").
            gen_status = self.db.get("product_article_generation_status", {})
            self._rows = [
                (r["id"], r["product_id"], r["product_name"], r["brand_name"], r["status"],
                 r.get("title"), r.get("generated_at"), r.get("reviewed_at"), r.get("resolved_by"),
                 r.get("created_at"), r.get("action_shot_image_url"), r.get("product_shot_image_url"),
                 r.get("images_generated_at"), r.get("sync_to_bigcommerce"), r.get("bigcommerce_post_id"),
                 r.get("bowlerdepot_synced_at"),
                 gen_status.get(r["product_id"], {}).get("started_at"),
                 gen_status.get(r["product_id"], {}).get("mode"))
                for r in rows
            ]
            self.description = [
                ("id",), ("product_id",), ("product_name",), ("brand_name",), ("status",),
                ("title",), ("generated_at",), ("reviewed_at",), ("resolved_by",), ("created_at",),
                ("action_shot_image_url",), ("product_shot_image_url",), ("images_generated_at",),
                ("sync_to_bigcommerce",), ("bigcommerce_post_id",), ("bowlerdepot_synced_at",),
                ("generation_started_at",), ("generation_mode",),
            ]

        elif q.startswith("select pa.status, pa.slug, b.name, p.name"):
            # 036_product_articles_slug.sql -- approve_article's own initial
            # fetch (status + existing slug + brand/product name, joined).
            # Same "flat dict, no real join" simplification as the rest of
            # this section: db["product_articles"] rows carry brand_name/
            # product_name directly, so this just reads them straight off
            # the row instead of actually joining separate products/brands
            # tables.
            (article_id,) = params
            row = self.db.get("product_articles", {}).get(article_id)
            if row is None:
                self._last_result = None
            else:
                # + learn_video_id / title (migration 040: video articles
                # slug their own title).
                self._last_result = (row["status"], row.get("slug"), row.get("brand_name"), row.get("product_name"),
                                     row.get("learn_video_id"), row.get("title"))
            self.description = [("status",), ("slug",), ("name",), ("name",), ("learn_video_id",), ("title",)]

        elif q.startswith("select 1 from product_articles where slug = %s"):
            # generate_unique_article_slug's collision-check loop.
            (slug,) = params
            existing_slugs = {r.get("slug") for r in self.db.get("product_articles", {}).values()}
            self._last_result = (1,) if slug in existing_slugs else None

        elif q.startswith("select pa.id, b.name, p.name"):
            # backfill_article_slugs -- every approved row still missing a
            # slug, oldest-id-first (order by pa.id) same as this fake's
            # other backfill selects.
            rows = [
                r for r in self.db.get("product_articles", {}).values()
                if r["status"] == "approved" and not r.get("slug")
            ]
            rows.sort(key=lambda r: r["id"])
            self._rows = [(r["id"], r["brand_name"], r["product_name"]) for r in rows]
            self.description = [("id",), ("name",), ("name",)]

        elif q.startswith("update product_articles set slug = %s where id = %s"):
            # backfill_article_slugs' per-row write -- NULL-only by
            # construction (the select above only ever returns rows
            # without a slug yet), so this never needs an overwrite guard
            # of its own.
            slug, article_id = params
            self.db["product_articles"][article_id]["slug"] = slug
            self._last_result = None

        elif q.startswith("select pa.*, p.name as product_name, b.name as brand_name"):
            (article_id,) = params
            row = self.db.get("product_articles", {}).get(article_id)
            if row is None:
                self._last_result = None
                self.description = [("id",)]
            else:
                columns = list(row.keys())
                self._last_result = tuple(row[c] for c in columns)
                self.description = [(c,) for c in columns]

        elif q.startswith("select status from product_articles where id = %s"):
            (article_id,) = params
            row = self.db.get("product_articles", {}).get(article_id)
            self._last_result = (row["status"],) if row else None
            self.description = [("status",)]

        elif q.startswith("select id from product_articles where id = %s"):
            # queue_article_sync's existence check -- deliberately just
            # "does this row exist," no status/flag gate (see that
            # function's own docstring for why it doesn't duplicate
            # bowlerdepot_article_sync's own needs-sync gating).
            (article_id,) = params
            row = self.db.get("product_articles", {}).get(article_id)
            self._last_result = (article_id,) if row else None
            self.description = [("id",)]

        elif q.startswith("update product_articles set status = 'approved'"):
            # 033_product_articles_first_published_at.sql -- reviewed_at
            # is re-stamped every approval (unchanged); first_published_at
            # is set via coalesce(first_published_at, now()) in the real
            # SQL, so the fake mirrors that: only write it if the row
            # doesn't already have one, so a second approve_article call
            # (after a regenerate puts the row back to 'pending') never
            # overwrites an already-set value.
            #
            # 036_product_articles_slug.sql added a third param (slug) --
            # the real SQL always writes it (approve_article's Python side
            # already resolved it to either the existing slug or a freshly
            # generated one before this UPDATE runs), so the fake just
            # writes whatever it's given, same as any other column here.
            slug, resolved_by, article_id = params
            row = self.db["product_articles"][article_id]
            row["status"] = "approved"
            row["slug"] = slug
            row["resolved_by"] = resolved_by
            row["reviewed_at"] = "now"
            if not row.get("first_published_at"):
                row["first_published_at"] = "now"
            self._last_result = None

        elif q.startswith("update product_articles set status = 'rejected'"):
            resolved_by, article_id = params
            row = self.db["product_articles"][article_id]
            row["status"] = "rejected"
            row["resolved_by"] = resolved_by
            row["reviewed_at"] = "now"
            self._last_result = None

        elif q.startswith("update product_articles set sync_to_bigcommerce"):
            # set_article_bigcommerce_sync (028_product_articles_
            # bigcommerce_sync.sql) -- returning id, so a missing row
            # yields None here, same "let fetchone() come back empty"
            # shape as set_product_published's own generic "update
            # products set" branch above.
            sync_to_bigcommerce, article_id = params
            row = self.db["product_articles"].get(article_id)
            self._last_result = None
            if row is not None:
                row["sync_to_bigcommerce"] = sync_to_bigcommerce
                self._last_result = (article_id,)
            self.description = [("id",)]

        # --- 034_product_article_generation_status.sql -- live "is a
        # generation in flight" marker, keyed by product_id (see that
        # migration's own header comment and get/set/clear_article_
        # generation_status's docstrings in service.py).

        elif q.startswith("select started_at, mode from product_article_generation_status"):
            (product_id,) = params
            row = self.db.get("product_article_generation_status", {}).get(product_id)
            self._last_result = (row["started_at"], row["mode"]) if row else None
            self.description = [("started_at",), ("mode",)]

        elif q.startswith("insert into product_article_generation_status"):
            product_id, mode = params
            self.db.setdefault("product_article_generation_status", {})[product_id] = {
                "started_at": "now", "mode": mode,
            }
            self._last_result = None

        elif q.startswith("delete from product_article_generation_status"):
            (product_id,) = params
            self.db.get("product_article_generation_status", {}).pop(product_id, None)
            self._last_result = None

        # --- 035_products_finish_category.sql -- backfill_finish_
        # categories' scan (see that function's own docstring in
        # service.py and classify_factory_finish's docstring for the
        # bucket-derivation logic under test). Its UPDATE is a plain
        # single-column "update products set finish_category = %s where
        # id = %s" -- already handled by the generic "update products
        # set" branch above, no dedicated branch needed for it.

        elif q.startswith("select id, factory_finish, finish_category, finish_type, finish_grit from products"):
            rows = [
                (pid, row.get("factory_finish"), row.get("finish_category"), row.get("finish_type"),
                 row.get("finish_grit"))
                for pid, row in self.db["products"].items()
                if row.get("factory_finish") is not None
            ]
            self._rows = rows
            self.description = [("id",), ("factory_finish",), ("finish_category",), ("finish_type",), ("finish_grit",)]

        # --- delete_article_image_candidate (Al: "can we add support to
        # delete unwanted ai generated images") -- these two are the only
        # queries that function issues against this table. list_article_
        # image_candidates/select_article_image_candidate have no test
        # coverage as of this addition and aren't given branches here
        # since nothing under test calls them.

        elif q.startswith("select article_id, variant, image_key, is_selected from product_article_image_candidates"):
            (candidate_id,) = params
            row = self.db.get("product_article_image_candidates", {}).get(candidate_id)
            self._last_result = (
                (row["article_id"], row["variant"], row["image_key"], row["is_selected"]) if row else None
            )
            self.description = [("article_id",), ("variant",), ("image_key",), ("is_selected",)]

        elif q.startswith("delete from product_article_image_candidates where id = %s"):
            (candidate_id,) = params
            existed = candidate_id in self.db.get("product_article_image_candidates", {})
            self.db.get("product_article_image_candidates", {}).pop(candidate_id, None)
            self._last_result = (candidate_id,) if existed else None
            self.description = [("id",)]

        else:
            raise NotImplementedError(f"FakeCursor doesn't support: {q}")

    def fetchone(self):
        return self._last_result

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self, db):
        self.db = db
        self.committed = False

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        self.committed = True


def _fake_db_with_pending_sku_mismatch():
    return {
        "review_queue": {
            "rq-1": {
                "id": "rq-1", "product_id": "prod-1", "field_name": "rg_16lb",
                "current_value": "2.577", "proposed_value": "2.557",
                "status": "pending", "reason": "HTML vs PDF disagree",
            },
        },
        "product_skus": {},
        "products": {},
    }


def test_approve_review_item_applies_plan_and_marks_approved(monkeypatch):
    db = _fake_db_with_pending_sku_mismatch()
    conn = FakeConnection(db)

    # get_review_item does a join query FakeCursor doesn't implement --
    # patch it directly to return the fake row shape approve_review_item
    # needs, since what's under test here is the approve/apply control
    # flow, not the SELECT's SQL text (covered by real DB integration
    # testing this sandbox can't do -- see module docstring).
    monkeypatch.setattr(service, "get_review_item", lambda c, rid: dict(db["review_queue"][rid]))

    result = service.approve_review_item(conn, "rq-1", resolved_by="al@bringyourbest.co")

    assert result["status"] == "approved"
    assert db["product_skus"][("prod-1", 16)]["rg"] == 2.557
    assert db["review_queue"]["rq-1"]["status"] == "approved"
    assert db["review_queue"]["rq-1"]["resolved_by"] == "al@bringyourbest.co"
    assert conn.committed is True


def test_approve_already_resolved_item_raises_and_does_not_reapply(monkeypatch):
    db = _fake_db_with_pending_sku_mismatch()
    db["review_queue"]["rq-1"]["status"] = "approved"
    conn = FakeConnection(db)
    monkeypatch.setattr(service, "get_review_item", lambda c, rid: dict(db["review_queue"][rid]))

    try:
        service.approve_review_item(conn, "rq-1", resolved_by="al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert db["product_skus"] == {}  # nothing written


def test_reject_review_item_leaves_data_untouched():
    db = _fake_db_with_pending_sku_mismatch()
    conn = FakeConnection(db)

    result = service.reject_review_item(conn, "rq-1", resolved_by="al@bringyourbest.co", reason="HTML value confirmed correct")

    assert result["status"] == "rejected"
    assert db["review_queue"]["rq-1"]["status"] == "rejected"
    assert db["review_queue"]["rq-1"]["resolved_by"] == "al@bringyourbest.co"
    assert "HTML value confirmed correct" in db["review_queue"]["rq-1"]["reason"]
    assert db["product_skus"] == {}  # reject never touches the underlying value
    assert conn.committed is True


def test_reject_missing_review_item_raises():
    db = _fake_db_with_pending_sku_mismatch()
    conn = FakeConnection(db)
    try:
        service.reject_review_item(conn, "does-not-exist", resolved_by="al@bringyourbest.co")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- list_video_candidates: pagination-stability regression test ---
# Real bug found via a live full-catalog run of
# auto_approve_video_candidates.py: this query orders by (match_confidence,
# created_at) only, and rows inserted in the same video_discovery
# invocation often share a created_at timestamp -- ties with no
# deterministic tiebreaker make OFFSET/LIMIT pagination unstable, and a
# candidate showed up on two different pages, got approved twice, and the
# second attempt hit a real 422. This test doesn't run the query against a
# real DB (no Postgres in this sandbox) -- it just captures the SQL text
# and confirms pv.id is present as a final ORDER BY tiebreaker, which is
# what actually fixes the instability.

class _QueryCapturingCursor:
    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.queries.append(" ".join(query.split()))

    @property
    def description(self):
        return []

    def fetchall(self):
        return []

    def fetchone(self):
        # Default to "not found" -- get_core (and any other single-row
        # get_* this connection is reused for) short-circuits to None on
        # this, which is itself a real, useful thing to confirm (the
        # second query never runs for a missing id) rather than an
        # unsupported-fake gap.
        return None


class _QueryCapturingConnection:
    def __init__(self):
        self._cursor = _QueryCapturingCursor()

    def cursor(self):
        return self._cursor


def test_list_video_candidates_orders_by_id_as_tiebreaker():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", limit=200, offset=0)

    query = conn.cursor().queries[0]
    assert "order by pv.match_confidence asc, pv.created_at asc, pv.id asc" in query


def test_list_video_candidates_selects_stats_columns():
    """Migration 013 -- Al: 'for the videos can we get pull down more data
    points from the videos, date it was added current view counts and any
    other data that make sense.' description is deliberately NOT selected
    here (kept out of the list view the same way transcript/summary
    already are -- see get_video_candidate for the full-row detail
    view)."""
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", limit=200, offset=0)

    query = conn.cursor().queries[0]
    for col in ("pv.view_count", "pv.like_count", "pv.comment_count",
                "pv.duration_seconds", "pv.stats_fetched_at"):
        assert col in query
    assert "pv.description" not in query


# --- list_video_candidates status=None (status="all" at the app.py layer)
# -- added for the product detail view's Videos section, Al: "can we add
# the video candidates for products into the product details view."

def test_list_video_candidates_status_none_omits_status_filter():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status=None, product_id="prod-1", limit=200, offset=0)

    query = conn.cursor().queries[0]
    assert "pv.status = %s" not in query  # pv.status is still selected, just not filtered on
    assert "pv.product_id = %s" in query
    assert "where" in query  # product_id condition still present, just not status


def test_list_video_candidates_status_pending_still_filters_by_default():
    """Confirms the default/existing behavior (Video Candidates tab, every
    other current caller) is unchanged by the status=None addition."""
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "pv.status = %s" in query


def test_list_video_candidates_status_none_without_product_id_omits_where_entirely():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status=None, limit=200, offset=0)

    query = conn.cursor().queries[0]
    # The product_image_url lateral join (see list_video_candidates' own
    # docstring) has its own WHERE for correlation/visibility filtering --
    # unrelated to this test's actual concern, which is that the OUTER
    # status/product_id filter is fully omitted when both are absent.
    # Check the outer portion of the query (everything before the lateral
    # join) rather than a blanket "where" not in query.
    outer_query = query.split("left join lateral")[0]
    assert "where" not in outer_query


# --- list_video_candidates: sort param (published_asc/published_desc) ---
# Al: "can we make the video candidates tab sortable by published,
# ascending and descending."

def test_list_video_candidates_default_sort_unchanged():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by pv.match_confidence asc, pv.created_at asc, pv.id asc" in query


def test_list_video_candidates_sort_published_asc():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", sort="published_asc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by pv.published_at asc nulls last, pv.id asc" in query


def test_list_video_candidates_sort_published_desc():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", sort="published_desc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by pv.published_at desc nulls last, pv.id asc" in query


def test_list_video_candidates_unrecognized_sort_falls_back_to_default():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", sort="bogus", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by pv.match_confidence asc, pv.created_at asc, pv.id asc" in query


# --- list_video_candidates: product_image_url ---
# Al: "it would be helpful to be able to see the product from that same
# video candidates list so we can easily see the ball to verify that it
# is the ball in the video."

def test_list_video_candidates_selects_product_image_url():
    conn = _QueryCapturingConnection()
    service.list_video_candidates(conn, status="pending", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "pimg.image_url as product_image_url" in query
    assert "coalesce(pi.stored_url, pi.source_url)" in query
    # Falls back to the first visible image by display_order when a
    # product has images but none flagged as the thumbnail.
    assert "order by pi.is_thumbnail desc, pi.display_order asc, pi.id asc" in query
    assert "pi.is_visible" in query


# --- Video candidates (YouTube content enrichment): approve/reject flow ---
# Same fake-cursor-shaped-DB approach as review_queue above.
# approve_video_candidate deliberately does NOT publish to
# VIDEO_SUMMARIZE_QUEUE_URL / video_transcript_fetcher anymore -- see its
# docstring for why (that Lambda path is confirmed broken by PoToken, and
# auto-queuing to it on every approval would race-poison transcript_note
# before the working home browser cron ever got a chance). These tests
# confirm approval just marks the row approved and returns a plain result,
# nothing SQS-shaped.

def _fake_db_with_pending_video_candidate():
    return {
        "product_videos": {
            "vid-1": {
                "id": "vid-1", "product_id": "prod-1",
                "youtube_video_id": "abc123", "status": "pending",
            },
        },
    }


def test_approve_video_candidate_marks_approved_and_does_not_touch_queue(monkeypatch):
    """No SQS publish at all anymore -- confirmed here by making sure
    boto3 isn't even touched: if approve_video_candidate regressed back to
    calling something SQS-shaped, importing a fake boto3 that raises on any
    attribute access would catch it."""
    db = _fake_db_with_pending_video_candidate()
    conn = FakeConnection(db)

    class _ExplodingBoto3:
        def __getattr__(self, name):
            raise AssertionError(f"approve_video_candidate should not touch boto3.{name}")

    import sys as _sys
    real_boto3 = _sys.modules.get("boto3")
    _sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.approve_video_candidate(conn, "vid-1", resolved_by="al@bringyourbest.co")
    finally:
        if real_boto3 is not None:
            _sys.modules["boto3"] = real_boto3
        else:
            del _sys.modules["boto3"]

    assert result == {"video_id": "vid-1", "status": "approved"}
    assert db["product_videos"]["vid-1"]["status"] == "approved"
    assert db["product_videos"]["vid-1"]["resolved_by"] == "al@bringyourbest.co"
    assert conn.committed is True


def test_approve_already_resolved_video_candidate_raises():
    db = _fake_db_with_pending_video_candidate()
    db["product_videos"]["vid-1"]["status"] = "approved"
    conn = FakeConnection(db)

    try:
        service.approve_video_candidate(conn, "vid-1", resolved_by="al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_approve_missing_video_candidate_raises():
    db = _fake_db_with_pending_video_candidate()
    conn = FakeConnection(db)
    try:
        service.approve_video_candidate(conn, "does-not-exist", resolved_by="al@bringyourbest.co")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_reject_video_candidate_marks_rejected():
    db = _fake_db_with_pending_video_candidate()
    conn = FakeConnection(db)

    result = service.reject_video_candidate(conn, "vid-1", resolved_by="al@bringyourbest.co")

    assert result["status"] == "rejected"
    assert db["product_videos"]["vid-1"]["status"] == "rejected"
    assert conn.committed is True


# --- restore_video_candidate: undo for a mistaken approve/reject. Al: "it
# appears if i accidentally reject a video i can not undo that action".

def test_restore_video_candidate_from_rejected_marks_pending_and_clears_resolution():
    db = _fake_db_with_pending_video_candidate()
    db["product_videos"]["vid-1"]["status"] = "rejected"
    db["product_videos"]["vid-1"]["resolved_by"] = "al@bringyourbest.co"
    db["product_videos"]["vid-1"]["resolved_at"] = "2026-08-01T00:00:00Z"
    conn = FakeConnection(db)

    result = service.restore_video_candidate(conn, "vid-1")

    assert result == {"video_id": "vid-1", "status": "pending"}
    row = db["product_videos"]["vid-1"]
    assert row["status"] == "pending"
    assert row["resolved_by"] is None
    assert row["resolved_at"] is None
    assert conn.committed is True


def test_restore_video_candidate_from_approved_marks_pending():
    db = _fake_db_with_pending_video_candidate()
    db["product_videos"]["vid-1"]["status"] = "approved"
    db["product_videos"]["vid-1"]["resolved_by"] = "al@bringyourbest.co"
    conn = FakeConnection(db)

    result = service.restore_video_candidate(conn, "vid-1")

    assert result["status"] == "pending"
    assert db["product_videos"]["vid-1"]["status"] == "pending"
    assert db["product_videos"]["vid-1"]["resolved_by"] is None


def test_restore_already_pending_video_candidate_raises():
    # Nothing to undo -- restoring a still-pending row is a hard error, not
    # a silent no-op (see restore_video_candidate's docstring: usually
    # means the caller's UI state is stale).
    db = _fake_db_with_pending_video_candidate()
    conn = FakeConnection(db)
    try:
        service.restore_video_candidate(conn, "vid-1")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_restore_missing_video_candidate_raises():
    db = _fake_db_with_pending_video_candidate()
    conn = FakeConnection(db)
    try:
        service.restore_video_candidate(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- reassign_video_candidate / delete_video_candidate: correction tools
# for score_match's known false-positive shape (see
# reassign_video_candidate's docstring) -- e.g. a "Storm Absolute Power"
# video landing on the "Storm Absolute" product. These tests need a
# db["products"] dict too (existence-checked by reassign), unlike the
# plain approve/reject tests above.

def _fake_db_with_two_products_and_one_video():
    db = _fake_db_with_pending_video_candidate()
    db["products"] = {"prod-1": {}, "prod-2": {}}
    return db


def test_reassign_video_candidate_creates_new_row_and_tombstones_origin():
    """No conflict at the destination: a fresh row is created on prod-2
    carrying over the video's content/status, and the origin row (vid-1,
    still under prod-1) becomes a rejected tombstone rather than being
    moved or deleted -- that tombstone is what stops video_discovery's
    ON CONFLICT DO NOTHING from reinserting this exact video under prod-1
    on the next rescan (the real bug Al hit: reassigned videos were coming
    back)."""
    db = _fake_db_with_two_products_and_one_video()
    db["product_videos"]["vid-1"]["status"] = "approved"
    db["product_videos"]["vid-1"]["summary"] = "Great ball for medium oil."
    conn = FakeConnection(db)

    result = service.reassign_video_candidate(conn, "vid-1", "prod-2", resolved_by="al@bringyourbest.co")

    assert result["product_id"] == "prod-2"
    assert result["origin_video_id"] == "vid-1"
    assert result["merged_with_existing"] is False
    new_id = result["video_id"]
    assert new_id != "vid-1"

    # Origin: tombstoned, not moved -- still under prod-1, now rejected.
    origin = db["product_videos"]["vid-1"]
    assert origin["product_id"] == "prod-1"
    assert origin["status"] == "rejected"
    assert origin["resolved_by"] == "al@bringyourbest.co"

    # Target: new row, content carried over.
    target = db["product_videos"][new_id]
    assert target["product_id"] == "prod-2"
    assert target["youtube_video_id"] == "abc123"
    assert target["status"] == "approved"
    assert target["summary"] == "Great ball for medium oil."
    assert conn.committed is True


def test_reassign_missing_video_candidate_raises():
    db = _fake_db_with_two_products_and_one_video()
    conn = FakeConnection(db)
    try:
        service.reassign_video_candidate(conn, "does-not-exist", "prod-2")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_reassign_to_missing_product_raises():
    db = _fake_db_with_two_products_and_one_video()
    conn = FakeConnection(db)
    try:
        service.reassign_video_candidate(conn, "vid-1", "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass
    assert db["product_videos"]["vid-1"]["product_id"] == "prod-1"  # unchanged
    assert db["product_videos"]["vid-1"]["status"] == "pending"  # not tombstoned


def test_reassign_to_same_product_raises():
    db = _fake_db_with_two_products_and_one_video()
    conn = FakeConnection(db)
    try:
        service.reassign_video_candidate(conn, "vid-1", "prod-1")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert db["product_videos"]["vid-1"]["status"] == "pending"  # not tombstoned


def test_reassign_merges_into_existing_row_at_destination_and_tombstones_origin():
    """The real scenario this replaces a hard error with: the video
    already has its own row under the destination product (maybe from a
    separate, correct discovery run there). Used to force the admin to
    manually delete one of the two duplicates before retrying -- which
    had the same resurfacing problem as this whole fix addresses, since
    deleting the origin row removes its blocking tombstone. Now it just
    merges: origin's transcript/summary backfill onto the target's row
    (which has neither yet here) without touching the target's own
    status, and the origin still gets tombstoned."""
    db = _fake_db_with_two_products_and_one_video()
    db["product_videos"]["vid-1"]["transcript"] = "full transcript text"
    db["product_videos"]["vid-1"]["summary"] = "Great ball for medium oil."
    db["product_videos"]["vid-1"]["transcript_note"] = None
    db["product_videos"]["vid-2"] = {
        "id": "vid-2", "product_id": "prod-2",
        "youtube_video_id": "abc123",  # same video, already under prod-2
        "status": "pending", "transcript": None, "summary": None,
    }
    conn = FakeConnection(db)

    result = service.reassign_video_candidate(conn, "vid-1", "prod-2")

    assert result["video_id"] == "vid-2"
    assert result["merged_with_existing"] is True

    target = db["product_videos"]["vid-2"]
    assert target["transcript"] == "full transcript text"
    assert target["summary"] == "Great ball for medium oil."
    assert target["status"] == "pending"  # untouched by the merge

    origin = db["product_videos"]["vid-1"]
    assert origin["product_id"] == "prod-1"  # tombstoned in place, not moved
    assert origin["status"] == "rejected"


def test_reassign_merge_does_not_overwrite_existing_target_content():
    """The target's own transcript/summary (and status) are never
    clobbered by a merge -- only null fields get backfilled. An admin who
    already reviewed the target's copy shouldn't have that judgment
    silently overwritten."""
    db = _fake_db_with_two_products_and_one_video()
    db["product_videos"]["vid-1"]["transcript"] = "origin transcript"
    db["product_videos"]["vid-1"]["summary"] = "origin summary"
    db["product_videos"]["vid-2"] = {
        "id": "vid-2", "product_id": "prod-2",
        "youtube_video_id": "abc123",
        "status": "approved", "transcript": "target's own transcript", "summary": "target's own summary",
    }
    conn = FakeConnection(db)

    service.reassign_video_candidate(conn, "vid-1", "prod-2")

    target = db["product_videos"]["vid-2"]
    assert target["transcript"] == "target's own transcript"
    assert target["summary"] == "target's own summary"
    assert target["status"] == "approved"


def test_delete_video_candidate_removes_row():
    db = _fake_db_with_two_products_and_one_video()
    conn = FakeConnection(db)

    result = service.delete_video_candidate(conn, "vid-1")

    assert result == {"video_id": "vid-1", "deleted": True}
    assert "vid-1" not in db["product_videos"]


def test_delete_missing_video_candidate_raises():
    db = _fake_db_with_two_products_and_one_video()
    conn = FakeConnection(db)
    try:
        service.delete_video_candidate(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- submit_video_transcript: entry point for scripts/home_transcript_fetcher.py
# (or any other externally-fetched-transcript source) -- publishes straight
# to VideoTranscriptResultQueue rather than writing the DB itself, so these
# tests monkeypatch _publish_transcript_result_message the same way
# test_approve_video_candidate_forwards_youtube_video_id_to_publish
# monkeypatches _publish_video_summarize_message above.

def _fake_db_with_approved_video_candidate():
    db = _fake_db_with_pending_video_candidate()
    db["product_videos"]["vid-1"]["status"] = "approved"
    return db


def test_submit_video_transcript_publishes_and_returns_queued(monkeypatch):
    db = _fake_db_with_approved_video_candidate()
    conn = FakeConnection(db)
    captured = {}

    def fake_publish(product_video_id, transcript, transcript_note):
        captured["product_video_id"] = product_video_id
        captured["transcript"] = transcript
        captured["transcript_note"] = transcript_note

    monkeypatch.setattr(service, "_publish_transcript_result_message", fake_publish)

    result = service.submit_video_transcript(conn, "vid-1", "great ball, strong hook", None)

    assert result == {"video_id": "vid-1", "queued_for_summary": True}
    assert captured == {"product_video_id": "vid-1", "transcript": "great ball, strong hook", "transcript_note": None}


def test_submit_video_transcript_allows_empty_transcript_with_note(monkeypatch):
    """The home fetcher submits a real, checked 'no captions' outcome too,
    not just successful transcripts -- same non-error convention as the
    Lambda-based fetcher's transcript_note."""
    db = _fake_db_with_approved_video_candidate()
    conn = FakeConnection(db)
    captured = {}

    def fake_publish(product_video_id, transcript, transcript_note):
        captured["transcript"] = transcript
        captured["transcript_note"] = transcript_note

    monkeypatch.setattr(service, "_publish_transcript_result_message", fake_publish)

    result = service.submit_video_transcript(conn, "vid-1", "", "no_captions_available")

    assert result["queued_for_summary"] is True
    assert captured == {"transcript": "", "transcript_note": "no_captions_available"}


def test_submit_video_transcript_missing_row_raises():
    db = _fake_db_with_approved_video_candidate()
    conn = FakeConnection(db)
    try:
        service.submit_video_transcript(conn, "does-not-exist", "transcript text", None)
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_submit_video_transcript_rejects_non_approved_row():
    """Same gate video_summarizer's own _process_one applies -- a pending
    or rejected row can't have a transcript submitted for it."""
    db = _fake_db_with_pending_video_candidate()  # status defaults to 'pending'
    conn = FakeConnection(db)
    try:
        service.submit_video_transcript(conn, "vid-1", "transcript text", None)
        assert False, "expected ValueError"
    except ValueError:
        pass


# --- "Summary of summaries" on-demand refresh (POST /products/{id}/refresh-
# video-summary): fetch_approved_video_summaries / build_rollup_prompt /
# generate_video_reviews_rollup / store_rollup / _fetch_product_for_rollup /
# refresh_video_reviews_rollup. Deliberate duplicates of
# video_summarizer/app.py's functions of the same name (see service.py's
# module comment above these functions) -- these tests mirror
# test_video_summarizer.py's equivalents (_FakeBedrockClient shape included)
# so both copies stay verifiably in sync.

def _fake_db_with_product_and_approved_videos():
    return {
        "products": {
            "prod-1": {"name": "Absolute", "brand_name": "Storm"},
        },
        "product_videos": {
            "vid-1": {
                "id": "vid-1", "product_id": "prod-1", "status": "approved",
                "summary": "In this video, the reviewer notes a strong, early hook.",
                "created_at": "2026-01-01",
            },
            "vid-2": {
                "id": "vid-2", "product_id": "prod-1", "status": "approved",
                "summary": "Smooth and predictable on medium oil.",
                "created_at": "2026-01-02",
            },
            "vid-3": {
                "id": "vid-3", "product_id": "prod-1", "status": "pending",
                "summary": "Should be excluded -- not approved.",
                "created_at": "2026-01-03",
            },
            "vid-4": {
                "id": "vid-4", "product_id": "prod-1", "status": "approved",
                "summary": None,  # approved but not yet summarized -- excluded
                "created_at": "2026-01-04",
            },
            "vid-5": {
                "id": "vid-5", "product_id": "prod-2", "status": "approved",
                "summary": "Belongs to a different product -- excluded.",
                "created_at": "2026-01-01",
            },
        },
    }


def test_fetch_approved_video_summaries_filters_status_and_nonnull():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)

    result = service.fetch_approved_video_summaries(conn, "prod-1")

    assert result == [
        "In this video, the reviewer notes a strong, early hook.",
        "Smooth and predictable on medium oil.",
    ]


def test_fetch_approved_video_summaries_empty_for_product_with_none():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)

    assert service.fetch_approved_video_summaries(conn, "prod-does-not-exist") == []


def test_build_rollup_prompt_single_summary_rewrites_standalone():
    prompt = service.build_rollup_prompt("Absolute", "Storm", ["In this video, the reviewer notes strong hook."])
    assert "In this video, the reviewer notes strong hook." in prompt
    assert "Rewrite it as a standalone" in prompt
    assert "remove any references" in prompt


def test_build_rollup_prompt_multiple_summaries_synthesizes():
    summaries = ["Strong hook, clears the front.", "Smooth and predictable on medium oil."]
    prompt = service.build_rollup_prompt("Absolute", "Storm", summaries)
    assert "2 independent review summaries" in prompt
    assert "1. Strong hook, clears the front." in prompt
    assert "2. Smooth and predictable on medium oil." in prompt
    assert "Synthesize them" in prompt
    assert "notable disagreements" in prompt


class _FakeBedrockBody:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data


class _FakeBedrockClient:
    def __init__(self, response_text: str):
        self.response_text = response_text
        self.calls = []

    def invoke_model(self, modelId, contentType, accept, body):
        self.calls.append({"modelId": modelId, "contentType": contentType, "accept": accept, "body": body})
        return {"body": _FakeBedrockBody({"content": [{"text": self.response_text}]})}


# --- build_rollup_prompt with a manufacturer description -- kept in sync
# with test_video_summarizer.py's equivalent tests. See service.py's
# build_rollup_prompt docstring for the design reasoning.

def test_build_rollup_prompt_includes_description_when_present():
    prompt = service.build_rollup_prompt(
        "Absolute", "Storm", ["Strong hook, clears the front."],
        description="Sentinel Core: an asymmetric core built for early transition.",
    )
    assert "manufacturer's own description" in prompt
    assert "Sentinel Core: an asymmetric core built for early transition." in prompt
    assert "must still reflect what reviewers actually said" in prompt


def test_build_rollup_prompt_omits_description_block_when_absent():
    prompt = service.build_rollup_prompt("Absolute", "Storm", ["Strong hook, clears the front."])
    assert "manufacturer's own description" not in prompt


def test_generate_video_reviews_rollup_returns_model_text():
    client = _FakeBedrockClient("Reviewers agree this ball hooks hard on medium oil.")

    rollup = service.generate_video_reviews_rollup(
        client, "global.anthropic.claude-haiku-4-5-20251001-v1:0",
        "Absolute", "Storm", ["Strong hook.", "Hooks a lot."],
    )

    assert rollup == "Reviewers agree this ball hooks hard on medium oil."
    assert len(client.calls) == 1
    assert client.calls[0]["modelId"] == "global.anthropic.claude-haiku-4-5-20251001-v1:0"


def test_store_rollup_writes_all_three_columns_and_commits():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)

    service.store_rollup(conn, "prod-1", "Reviewers agree this hooks hard.", 2)

    row = db["products"]["prod-1"]
    assert row["video_reviews_summary"] == "Reviewers agree this hooks hard."
    assert row["video_reviews_summary_video_count"] == 2
    assert row["video_reviews_summary_updated_at"] == "now"
    assert conn.committed is True


def test_fetch_product_for_rollup_returns_name_and_brand():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)

    result = service._fetch_product_for_rollup(conn, "prod-1")

    assert result == {"id": "prod-1", "name": "Absolute", "brand_name": "Storm", "description": None}


def test_fetch_product_for_rollup_missing_returns_none():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)

    assert service._fetch_product_for_rollup(conn, "does-not-exist") is None


def test_refresh_video_reviews_rollup_missing_product_raises():
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)
    try:
        service.refresh_video_reviews_rollup(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_refresh_video_reviews_rollup_no_summaries_is_not_an_error():
    """A product that exists but has no approved+summarized videos yet is
    a normal, expected outcome (rollup_regenerated: False) -- not raised as
    an error, same convention as video_summarizer's own version."""
    db = {
        "products": {"prod-empty": {"name": "Nightroad", "brand_name": "Storm"}},
        "product_videos": {},
    }
    conn = FakeConnection(db)

    result = service.refresh_video_reviews_rollup(conn, "prod-empty")

    assert result == {"product_id": "prod-empty", "rollup_regenerated": False, "reason": "no_summaries"}


def test_refresh_video_reviews_rollup_success_builds_bedrock_client_and_stores():
    """refresh_video_reviews_rollup builds its own boto3 bedrock-runtime
    client internally (see its docstring) rather than taking one as a
    parameter, so this fakes boto3.client itself via sys.modules -- same
    approach test_approve_video_candidate_marks_approved_and_does_not_touch_
    queue uses above, just returning a working fake instead of an exploding
    one."""
    db = _fake_db_with_product_and_approved_videos()
    conn = FakeConnection(db)
    fake_client = _FakeBedrockClient("This ball hooks hard and clears the front of the lane.")

    class _FakeBoto3:
        def client(self, name):
            assert name == "bedrock-runtime"
            return fake_client

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    try:
        result = service.refresh_video_reviews_rollup(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"product_id": "prod-1", "rollup_regenerated": True, "video_count": 2}
    assert db["products"]["prod-1"]["video_reviews_summary"] == "This ball hooks hard and clears the front of the lane."
    assert db["products"]["prod-1"]["video_reviews_summary_video_count"] == 2
    assert len(fake_client.calls) == 1


def test_refresh_video_reviews_rollup_threads_description_from_products_row():
    """_fetch_product_for_rollup's query now selects p.description too --
    confirms it actually reaches the Bedrock call, not just that the
    plumbing compiles."""
    db = _fake_db_with_product_and_approved_videos()
    db["products"]["prod-1"]["description"] = (
        "Sentinel Core: an asymmetric core built for early transition."
    )
    conn = FakeConnection(db)
    fake_client = _FakeBedrockClient("This ball hooks hard and clears the front of the lane.")

    class _FakeBoto3:
        def client(self, name):
            return fake_client

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    try:
        service.refresh_video_reviews_rollup(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    sent_body = json.loads(fake_client.calls[0]["body"])
    assert "Sentinel Core: an asymmetric core built for early transition." in sent_body["messages"][0]["content"]


# --- backfill_last_video_discovery_at: one-off migration-005 correction ---

def test_backfill_last_video_discovery_at_sets_null_column_from_earliest_video():
    db = {
        "products": {
            "prod-1": {"name": "Absolute", "last_video_discovery_at": None},
        },
        "product_videos": {
            "vid-1": {"id": "vid-1", "product_id": "prod-1", "created_at": "2026-01-02"},
            "vid-2": {"id": "vid-2", "product_id": "prod-1", "created_at": "2026-01-01"},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_last_video_discovery_at(conn)

    assert result == {"products_with_video_history": 1, "products_updated": 1}
    # earliest, not latest -- 01-01, not 01-02
    assert db["products"]["prod-1"]["last_video_discovery_at"] == "2026-01-01"
    assert conn.committed is True


def test_backfill_last_video_discovery_at_skips_products_already_set():
    """A product that's already been searched under the new rotation logic
    has a real (non-NULL) last_video_discovery_at -- this backfill must
    never clobber it with an earlier product_videos timestamp, even if one
    exists from before the column was being maintained."""
    db = {
        "products": {
            "prod-1": {"name": "Absolute", "last_video_discovery_at": "2026-03-01"},
        },
        "product_videos": {
            "vid-1": {"id": "vid-1", "product_id": "prod-1", "created_at": "2026-01-01"},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_last_video_discovery_at(conn)

    assert result == {"products_with_video_history": 1, "products_updated": 0}
    assert db["products"]["prod-1"]["last_video_discovery_at"] == "2026-03-01"


def test_backfill_last_video_discovery_at_leaves_never_searched_products_null():
    """A product with zero product_videos rows never appears in the
    group-by result at all -- its column is left NULL, exactly as
    intended, so it still sorts first under video_discovery's rotation."""
    db = {
        "products": {
            "prod-never-searched": {"name": "Nightroad", "last_video_discovery_at": None},
        },
        "product_videos": {},
    }
    conn = FakeConnection(db)

    result = service.backfill_last_video_discovery_at(conn)

    assert result == {"products_with_video_history": 0, "products_updated": 0}
    assert db["products"]["prod-never-searched"]["last_video_discovery_at"] is None


def test_backfill_last_video_discovery_at_handles_multiple_products_independently():
    db = {
        "products": {
            "prod-1": {"name": "Absolute", "last_video_discovery_at": None},
            "prod-2": {"name": "Phaze II", "last_video_discovery_at": "2026-02-15"},
        },
        "product_videos": {
            "vid-1": {"id": "vid-1", "product_id": "prod-1", "created_at": "2026-01-05"},
            "vid-2": {"id": "vid-2", "product_id": "prod-2", "created_at": "2026-01-01"},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_last_video_discovery_at(conn)

    assert result == {"products_with_video_history": 2, "products_updated": 1}
    assert db["products"]["prod-1"]["last_video_discovery_at"] == "2026-01-05"
    assert db["products"]["prod-2"]["last_video_discovery_at"] == "2026-02-15"  # untouched


# --- classify_factory_finish: pure bucket-derivation logic, see migration
# 035's header comment and the function's own docstring for the domain
# research (Abralon/Siaair Micro Pad/Abranet are mechanical sanding pads,
# not polishes; a genuine polish/compound step is a distinct, meaningfully
# glossier finish; very fine grit alone (>=3000) can read as a mild sheen
# without any polish step) grounding these bucket definitions.

def test_classify_factory_finish_sanded_is_dull_at_any_grit():
    # Runbook 6gh: no 'satin' -- Al: "can we update all to not have satin
    # too not just these". Every sanded finish is 'dull' ("dull/sanded"),
    # however fine; the grit is kept separately in finish_grit.
    assert service.classify_factory_finish("500/1000/2000 Siaair Micro Pad") == "dull"
    assert service.classify_factory_finish("5000 Grit LSS") == "dull"
    assert service.classify_factory_finish("500, 1000, 3000 Abralon") == "dull"


def test_classify_factory_finish_lsp_is_polished_lss_is_sanded():
    # Al: "LS is laser scan S=sanded P=polished". Motiv writes both the
    # long and short forms for the same process.
    assert service.classify_factory_finish("5500 Grit LSP") == "polished"
    assert service.classify_factory_finish("5000 LSP") == "polished"
    assert service.classify_factory_finish("5500 Grit Laser Scan Polished") == "polished"
    assert service.classify_factory_finish("3000 Grit LSS") == "dull"
    assert service.classify_factory_finish("3000 Grit Laser Scan Sanded") == "dull"
    # Whole word only: not inside another word.
    assert service.classify_factory_finish("4000 Grit CLSPX") == "dull"


def test_classify_finish_type_and_grit():
    assert service.classify_finish_type("5500 Grit LSP") == "polished"
    assert service.classify_finish_type("2000 Grit LSS") == "sanded"
    assert service.classify_finish_type("Sanded finish") is None
    assert service.classify_finish_type(None) is None
    assert service.finish_grit("500/1000/2000 Siaair Micro Pad") == 2000
    assert service.finish_grit("5500 Grit LSP") == 5500
    assert service.finish_grit("2,000 Siaair Micro Pad") == 2000
    assert service.finish_grit("500, 1000, 1,500 Abralon") == 1500
    assert service.finish_grit("Royal Compound") is None
    assert service.finish_grit(None) is None


def test_classify_factory_finish_polish_keyword_wins_over_grit_number():
    # Real factory_finish shape from production: a polish/compound step
    # mentioned alongside a grit number that would otherwise read 'dull'
    # on its own -- the keyword must win, since a genuine polish step is
    # more finish-determinative than the grit number underneath it.
    assert service.classify_factory_finish(
        "800 Abranet(R), 1000, 2000 Abralon(R) Power House Factory Finish Polish"
    ) == "polished"
    assert service.classify_factory_finish("Royal Compound") == "polished"


def test_classify_factory_finish_none_for_missing_or_empty():
    assert service.classify_factory_finish(None) is None
    assert service.classify_factory_finish("") is None
    assert service.classify_factory_finish("   ") is None


def test_classify_factory_finish_none_for_unparseable_text():
    # No grit number and no polish keyword -- nothing to classify from,
    # same NULL-means-unknown convention as core_id/coverstock_id, not a
    # guessed default bucket.
    assert service.classify_factory_finish("Sanded finish") is None


# --- backfill_finish_categories: migration-035 backfill, see that
# function's own docstring for why it intentionally OVERWRITES an
# existing finish_category on every re-run (unlike backfill_last_video_
# discovery_at's NULL-only guard) rather than skipping already-set rows.

def test_backfill_finish_categories_classifies_unset_rows():
    db = {
        "products": {
            "prod-1": {"factory_finish": "500/1000/2000 Siaair Micro Pad", "finish_category": None},
            "prod-2": {"factory_finish": "5000 Grit LSS", "finish_category": None},
            "prod-3": {"factory_finish": None, "finish_category": None},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_finish_categories(conn)

    assert result == {"products_with_factory_finish": 2, "products_updated": 2}
    assert db["products"]["prod-1"]["finish_category"] == "dull"
    assert db["products"]["prod-2"]["finish_category"] == "dull"
    assert (db["products"]["prod-1"]["finish_type"], db["products"]["prod-1"]["finish_grit"]) == ("sanded", 2000)
    assert (db["products"]["prod-2"]["finish_type"], db["products"]["prod-2"]["finish_grit"]) == ("sanded", 5000)
    assert db["products"]["prod-3"]["finish_category"] is None  # no factory_finish, left alone
    assert conn.committed is True


def test_backfill_finish_categories_skips_rows_already_matching_computed_value():
    db = {
        "products": {
            "prod-1": {"factory_finish": "5000 Grit LSS", "finish_category": "dull",
                       "finish_type": "sanded", "finish_grit": 5000},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_finish_categories(conn)

    assert result == {"products_with_factory_finish": 1, "products_updated": 0}
    assert db["products"]["prod-1"]["finish_category"] == "dull"


def test_backfill_finish_categories_moves_lsp_satin_to_polished():
    # Runbook 6gh: Motiv Nebula, "5500 Grit LSP", had been classed satin.
    db = {"products": {"nebula": {"factory_finish": "5500 Grit LSP", "finish_category": "satin"}}}
    result = service.backfill_finish_categories(FakeConnection(db))
    assert result["products_updated"] == 1
    assert db["products"]["nebula"] == {"factory_finish": "5500 Grit LSP", "finish_category": "polished",
                                        "finish_type": "polished", "finish_grit": 5500}


def test_backfill_finish_categories_overwrites_stale_classification():
    # Unlike backfill_last_video_discovery_at, this backfill is meant to
    # be safely re-run after classify_factory_finish's own logic changes
    # -- a row whose stored bucket no longer matches the current
    # classifier output should be corrected, not left stale.
    db = {
        "products": {
            "prod-1": {"factory_finish": "Royal Compound", "finish_category": "dull"},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_finish_categories(conn)

    assert result == {"products_with_factory_finish": 1, "products_updated": 1}
    assert db["products"]["prod-1"]["finish_category"] == "polished"


def test_backfill_finish_categories_leaves_unparseable_finish_untouched():
    # A factory_finish value that classify_factory_finish can't parse
    # (no grit number, no polish keyword) returns None -- this must NOT
    # overwrite an existing category with None, and must not count as an
    # update, matching classify_factory_finish's own "no false negatives"
    # NULL-means-unknown contract.
    db = {
        "products": {
            "prod-1": {"factory_finish": "Sanded finish", "finish_category": "dull"},
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_finish_categories(conn)

    assert result == {"products_with_factory_finish": 1, "products_updated": 0}
    assert db["products"]["prod-1"]["finish_category"] == "dull"  # untouched, not cleared


# --- backfill_netsuite_status: one-off MOTIV status-clobber correction --
# see service.backfill_netsuite_status's docstring and netsuite_product_
# scraper's module docstring "REAL INCIDENT" section for the full story.

def test_backfill_netsuite_status_corrects_mismatched_netsuite_products():
    db = {
        "products": {
            "prod-1": {"url": "https://www.motivbowling.com/n_1", "status": "current", "source_platform": "netsuite"},
        },
        "discovered_urls": {
            "https://www.motivbowling.com/n_1": "retired",
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_netsuite_status(conn)

    assert result == {"products_corrected": 1}
    assert db["products"]["prod-1"]["status"] == "retired"
    assert conn.committed is True


def test_backfill_netsuite_status_leaves_already_correct_products_alone():
    db = {
        "products": {
            "prod-1": {"url": "https://www.motivbowling.com/n_1", "status": "retired", "source_platform": "netsuite"},
        },
        "discovered_urls": {
            "https://www.motivbowling.com/n_1": "retired",
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_netsuite_status(conn)

    assert result == {"products_corrected": 0}
    assert db["products"]["prod-1"]["status"] == "retired"


def test_backfill_netsuite_status_ignores_non_netsuite_products():
    """A Shopify/Brunswick/etc. product happening to share a url with a
    discovered_urls row (shouldn't really occur across platforms, but this
    confirms the source_platform = 'netsuite' scope in the real query is
    actually load-bearing) must never get touched by this correction."""
    db = {
        "products": {
            "prod-1": {"url": "https://example.com/ball", "status": "current", "source_platform": "shopify"},
        },
        "discovered_urls": {
            "https://example.com/ball": "retired",
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_netsuite_status(conn)

    assert result == {"products_corrected": 0}
    assert db["products"]["prod-1"]["status"] == "current"


def test_backfill_netsuite_status_leaves_products_with_no_discovered_url_alone():
    """No ground truth to correct against (e.g. a manually-inserted
    product, same case get_product's discovered_url exposure documents) --
    left alone rather than guessed at."""
    db = {
        "products": {
            "prod-1": {"url": "https://www.motivbowling.com/n_999", "status": "current", "source_platform": "netsuite"},
        },
        "discovered_urls": {},
    }
    conn = FakeConnection(db)

    result = service.backfill_netsuite_status(conn)

    assert result == {"products_corrected": 0}
    assert db["products"]["prod-1"]["status"] == "current"


def test_backfill_netsuite_status_handles_multiple_products_independently():
    db = {
        "products": {
            "prod-1": {"url": "https://www.motivbowling.com/n_1", "status": "current", "source_platform": "netsuite"},
            "prod-2": {"url": "https://www.motivbowling.com/n_2", "status": "current", "source_platform": "netsuite"},
            "prod-3": {"url": "https://www.motivbowling.com/n_3", "status": "retired", "source_platform": "netsuite"},
        },
        "discovered_urls": {
            "https://www.motivbowling.com/n_1": "retired",
            "https://www.motivbowling.com/n_2": "current",
            "https://www.motivbowling.com/n_3": "retired",
        },
    }
    conn = FakeConnection(db)

    result = service.backfill_netsuite_status(conn)

    assert result == {"products_corrected": 1}  # only prod-1 actually disagreed
    assert db["products"]["prod-1"]["status"] == "retired"
    assert db["products"]["prod-2"]["status"] == "current"  # already agreed
    assert db["products"]["prod-3"]["status"] == "retired"  # already agreed


# --- resolve_scrape_queue_env_var: pure lookup, no DB/env access ---

def test_resolve_scrape_queue_env_var_craft_cms():
    assert service.resolve_scrape_queue_env_var("craft_cms") == "PRODUCT_SCRAPE_QUEUE_URL"


def test_resolve_scrape_queue_env_var_woocommerce():
    assert service.resolve_scrape_queue_env_var("woocommerce") == "WOOCOMMERCE_PRODUCT_SCRAPE_QUEUE_URL"


def test_resolve_scrape_queue_env_var_netsuite():
    assert service.resolve_scrape_queue_env_var("netsuite") == "NETSUITE_PRODUCT_SCRAPE_QUEUE_URL"


def test_resolve_scrape_queue_env_var_commercebuild():
    assert service.resolve_scrape_queue_env_var("commercebuild") == "COMMERCEBUILD_PRODUCT_SCRAPE_QUEUE_URL"


def test_resolve_scrape_queue_env_var_shopify():
    """Onboarded this session (Hammer) -- shopify now resolves the same
    way every other platform does, unlike before when it deliberately
    returned None (see this file's git history / DEPLOY_RUNBOOK.md)."""
    assert service.resolve_scrape_queue_env_var("shopify") == "SHOPIFY_PRODUCT_SCRAPE_QUEUE_URL"


def test_resolve_scrape_queue_env_var_unsupported_platform_returns_none():
    """'other' (the catch-all source_platform enum value) and any
    unrecognized string both have no scraper deployed -- must return
    None, not raise, so queue_rescrape can build a graceful 'not
    supported' response instead of a 500."""
    assert service.resolve_scrape_queue_env_var("other") is None
    assert service.resolve_scrape_queue_env_var("nonsense") is None


# --- queue_rescrape: fake DB + fake boto3 SQS client, same sys.modules
# fake-injection approach as test_refresh_video_reviews_rollup_success_
# builds_bedrock_client_and_stores above (this function also does an
# inline deferred `import boto3`, no separate wrapper to monkeypatch).

def _fake_db_with_product(source_platform="craft_cms", url="https://brunswickbowling.com/products/balls/current/fury"):
    return {"products": {"prod-1": {"url": url, "brand_id": "brand-abc", "source_platform": source_platform}}}


class _FakeSqsClient:
    def __init__(self):
        self.sent = []

    def send_message(self, QueueUrl, MessageBody):
        self.sent.append({"QueueUrl": QueueUrl, "MessageBody": MessageBody})


def test_queue_rescrape_publishes_to_craft_cms_queue():
    db = _fake_db_with_product(source_platform="craft_cms")
    conn = FakeConnection(db)
    fake_sqs = _FakeSqsClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "sqs"
            return fake_sqs

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_SCRAPE_QUEUE_URL"] = "https://sqs.example/product-scrape"
    try:
        result = service.queue_rescrape(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_SCRAPE_QUEUE_URL"]

    assert result == {
        "queued": True, "product_id": "prod-1",
        "url": "https://brunswickbowling.com/products/balls/current/fury",
        "queue_env_var": "PRODUCT_SCRAPE_QUEUE_URL",
    }
    assert len(fake_sqs.sent) == 1
    assert fake_sqs.sent[0]["QueueUrl"] == "https://sqs.example/product-scrape"
    body = json.loads(fake_sqs.sent[0]["MessageBody"])
    assert body == {"url": "https://brunswickbowling.com/products/balls/current/fury", "brand_id": "brand-abc"}


def test_queue_rescrape_missing_product_raises():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_rescrape(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_rescrape_unsupported_platform_returns_not_queued_without_touching_sqs():
    """A product on a platform with no scraper deployed yet ('other' --
    shopify itself is now supported, see test_resolve_scrape_queue_env_var_
    shopify above) shouldn't even try to import boto3/publish anything --
    confirms via a boto3 stand-in that would raise if .client() were ever
    called."""
    db = _fake_db_with_product(source_platform="other")
    conn = FakeConnection(db)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called for an unsupported platform")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_rescrape(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "no scraper deployed for source_platform='other' yet"}


def test_queue_rescrape_publishes_to_shopify_queue():
    """Confirms the new mapping actually flows through queue_rescrape end
    to end, not just resolve_scrape_queue_env_var in isolation."""
    db = _fake_db_with_product(source_platform="shopify", url="https://hammerbowling.com/products/spawn")
    conn = FakeConnection(db)
    fake_sqs = _FakeSqsClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "sqs"
            return fake_sqs

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["SHOPIFY_PRODUCT_SCRAPE_QUEUE_URL"] = "https://sqs.example/shopify-scrape"
    try:
        result = service.queue_rescrape(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["SHOPIFY_PRODUCT_SCRAPE_QUEUE_URL"]

    assert result == {
        "queued": True, "product_id": "prod-1",
        "url": "https://hammerbowling.com/products/spawn",
        "queue_env_var": "SHOPIFY_PRODUCT_SCRAPE_QUEUE_URL",
    }
    assert fake_sqs.sent[0]["QueueUrl"] == "https://sqs.example/shopify-scrape"


def test_queue_rescrape_missing_queue_env_var_returns_not_queued():
    """The platform IS supported (commercebuild), but this deployment's
    stack just doesn't have COMMERCEBUILD_PRODUCT_SCRAPE_QUEUE_URL set --
    a real misconfiguration, but still a graceful response rather than a
    KeyError, since a batch caller shouldn't hard-stop on one product."""
    db = _fake_db_with_product(source_platform="commercebuild")
    conn = FakeConnection(db)
    os.environ.pop("COMMERCEBUILD_PRODUCT_SCRAPE_QUEUE_URL", None)  # confirm truly unset

    result = service.queue_rescrape(conn, "prod-1")

    assert result == {"queued": False, "reason": "COMMERCEBUILD_PRODUCT_SCRAPE_QUEUE_URL is not configured on this deployment"}


# --- queue_video_discovery (POST /products/{id}/discover-videos) -- the
# "search for candidates again" button Al asked for on the product detail
# view. Same fake-boto3-via-sys.modules approach as queue_rescrape above,
# just invoking a Lambda directly (InvocationType='Event') instead of
# publishing to an SQS queue -- VideoDiscoveryFunction has no queue in
# front of it (manual/direct invoke only).

class _FakeLambdaClient:
    def __init__(self):
        self.invocations = []

    def invoke(self, FunctionName, InvocationType, Payload):
        self.invocations.append({"FunctionName": FunctionName, "InvocationType": InvocationType, "Payload": Payload})


def test_queue_video_discovery_invokes_function_with_product_ids_scope():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"] = "bowling-scraper-video-discovery"
    try:
        result = service.queue_video_discovery(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1"}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-video-discovery"
    assert call["InvocationType"] == "Event"  # async -- see docstring, VideoDiscoveryFunction can take a while
    assert json.loads(call["Payload"]) == {"product_ids": ["prod-1"]}


def test_queue_video_discovery_missing_product_raises():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_video_discovery(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_video_discovery_missing_function_name_returns_not_queued():
    """Deployment hasn't set VIDEO_DISCOVERY_FUNCTION_NAME -- graceful
    response, not a KeyError, same soft-fail convention as queue_rescrape's
    missing-queue-env-var case. Confirms boto3 is never even touched."""
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    os.environ.pop("VIDEO_DISCOVERY_FUNCTION_NAME", None)  # confirm truly unset

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_video_discovery(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "VIDEO_DISCOVERY_FUNCTION_NAME is not configured on this deployment"}


# --- queue_video_stats_refresh: catalog-wide "re-pull view counts"
# trigger (POST /admin/refresh-video-stats) -- same invoke-VideoDiscovery
# Function-directly shape as queue_video_discovery above, but with no
# product_id to validate (see its own docstring for why).

def test_queue_video_stats_refresh_invokes_function_with_limit():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"] = "bowling-scraper-video-discovery"
    try:
        result = service.queue_video_stats_refresh(limit=50)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"]

    assert result == {"queued": True, "limit": 50}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-video-discovery"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"refresh_stats": True, "limit": 50}


def test_queue_video_stats_refresh_omits_limit_key_when_not_given():
    """limit=None lets VideoDiscoveryFunction fall back to its own
    DEFAULT_REFRESH_STATS_LIMIT rather than this layer needing to know
    that number too -- see the docstring."""
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"] = "bowling-scraper-video-discovery"
    try:
        service.queue_video_stats_refresh()
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["VIDEO_DISCOVERY_FUNCTION_NAME"]

    assert json.loads(fake_lambda.invocations[0]["Payload"]) == {"refresh_stats": True}


def test_queue_video_stats_refresh_missing_function_name_returns_not_queued():
    os.environ.pop("VIDEO_DISCOVERY_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_video_stats_refresh(limit=50)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "VIDEO_DISCOVERY_FUNCTION_NAME is not configured on this deployment"}


# --- queue_bowlerdepot_reconciliation (Batch Jobs tab's "Sync BowlerDepot
# matches" button, real incident: Al, "we just added some balls that are
# in this project to the bowlerdepot.com and the prices aren't being
# found" -> "maybe it is the bowlerdepot_reconciliation that hasn't run").
# Same fake-boto3-via-sys.modules shape as queue_video_stats_refresh
# above, just with no limit param and a genuinely empty ({}) payload --
# BowlerDepotReconciliationFunction's own handler() takes no event-shape
# branching at all.

def test_queue_bowlerdepot_reconciliation_invokes_function_with_empty_payload():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["BOWLERDEPOT_RECONCILIATION_FUNCTION_NAME"] = "bowling-scraper-bowlerdepot-reconciliation"
    try:
        result = service.queue_bowlerdepot_reconciliation()
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["BOWLERDEPOT_RECONCILIATION_FUNCTION_NAME"]

    assert result == {"queued": True}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-bowlerdepot-reconciliation"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {}


def test_queue_bowlerdepot_reconciliation_missing_function_name_returns_not_queued():
    os.environ.pop("BOWLERDEPOT_RECONCILIATION_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_bowlerdepot_reconciliation()
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {
        "queued": False,
        "reason": "BOWLERDEPOT_RECONCILIATION_FUNCTION_NAME is not configured on this deployment",
    }


# --- list_url_discovery_targets / queue_url_discovery (Batch Jobs tab's
# "Discover new balls" buttons, Al: "add some buttons to the batch jobs on
# for each of the url discovery lambdas that will discover new balls on the
# manufactures sites"). list_url_discovery_targets is a plain dict-to-list
# read (no conn, no boto3) -- queue_url_discovery is the same fake-boto3-via-
# sys.modules approach as queue_video_discovery above, just with no conn/
# product_id involved (target isn't scoped to any one product) and an empty
# {} Payload (every *UrlDiscoveryFunction ignores its event entirely and
# reads its own env vars instead -- see service.py's own comment on
# URL_DISCOVERY_TARGETS for why this was confirmed via grep, not assumed).

def test_list_url_discovery_targets_returns_all_ten():
    targets = service.list_url_discovery_targets()

    assert len(targets) == 10
    assert {"target": "brunswick", "label": "Brunswick"} in targets
    assert {"target": "commercebuild", "label": "Storm / Roto Grip / 900 Global"} in targets
    assert all(set(t.keys()) == {"target", "label"} for t in targets)


def test_queue_url_discovery_invokes_function_with_empty_payload():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["WOOCOMMERCE_URL_DISCOVERY_FUNCTION_NAME"] = "bowling-scraper-woocommerce-url-discovery"
    try:
        result = service.queue_url_discovery("woocommerce")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["WOOCOMMERCE_URL_DISCOVERY_FUNCTION_NAME"]

    assert result == {"queued": True, "target": "woocommerce"}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-woocommerce-url-discovery"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {}


def test_queue_url_discovery_missing_function_name_returns_not_queued():
    os.environ.pop("RADICAL_URL_DISCOVERY_FUNCTION_NAME", None)  # confirm truly unset

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_url_discovery("radical")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "RADICAL_URL_DISCOVERY_FUNCTION_NAME is not configured on this deployment"}


def test_queue_url_discovery_unknown_target_raises():
    try:
        service.queue_url_discovery("not-a-real-target")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- list_products: needs_video_summary_refresh filter -- confirms the SQL
# text is actually added when the flag is passed (real DB behavior of the
# EXISTS/staleness-comparison subquery itself is untested here for the same
# no-Postgres-in-sandbox reason noted throughout this file; see
# list_products' own docstring for what the filter is supposed to mean).
# Also confirms the plain call (flag omitted/None) doesn't add it, and that
# the id tiebreaker added alongside this filter is present either way.

def test_list_products_omits_refresh_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "needs_video_summary_refresh" not in query  # not real SQL, just guards against copy-paste
    assert "video_reviews_summary is null" not in query
    assert "order by p.updated_at desc, p.id asc" in query


def test_list_products_needs_video_summary_refresh_adds_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, needs_video_summary_refresh=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "pv.status = 'approved' and pv.summary is not null" in query
    assert "video_reviews_summary is null" in query
    assert "video_reviews_summary_video_count <>" in query
    assert "order by p.updated_at desc, p.id asc" in query


# --- list_products: has_approved_video_summaries filter -- the deliberately
# broader "just regenerate everything" sibling of needs_video_summary_
# refresh above (see list_products' docstring and backfill_video_review_
# rollups.py's REFRESH_ALL section). Confirms it adds the same EXISTS
# clause but, unlike needs_video_summary_refresh, does NOT add either
# staleness-comparison clause -- that's the whole point of the filter.

def test_list_products_has_approved_video_summaries_adds_filter_sql_without_staleness_check():
    conn = _QueryCapturingConnection()
    service.list_products(conn, has_approved_video_summaries=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "pv.status = 'approved' and pv.summary is not null" in query
    assert "video_reviews_summary is null" not in query
    assert "video_reviews_summary_video_count <>" not in query
    assert "order by p.updated_at desc, p.id asc" in query


# --- list_brands: backs the Products/Cores tab brand filter dropdown
# (GET /brands) -- see service.list_brands' docstring. Simple enough
# (single table, no joins/params) for a real FakeCursor test rather than
# just capturing query text.

def test_list_brands_returns_all_brands_sorted_by_name():
    db = {
        "brands": {
            "brand-1": {"id": "brand-1", "name": "Storm"},
            "brand-2": {"id": "brand-2", "name": "Brunswick"},
            "brand-3": {"id": "brand-3", "name": "Ebonite"},
        },
    }
    conn = FakeConnection(db)

    result = service.list_brands(conn)

    assert result == [
        {"id": "brand-2", "name": "Brunswick"},
        {"id": "brand-3", "name": "Ebonite"},
        {"id": "brand-1", "name": "Storm"},
    ]


def test_list_brands_empty_when_none_exist():
    conn = FakeConnection({"brands": {}})
    assert service.list_brands(conn) == []


# --- get_dashboard_summary: Al: "can we create an admin dashboard with
# some KPIs and top 10 lists... Top 10s i think we can do Popularity and
# ADUs. An interesting number would be total ADUs across all balls, ADUs
# by brand, and things like that." Later same session, follow-up ask:
# "can we add top 10 days of supply skus descending so lowest number of
# days first... can we build something would show top 10 growth ADUs and
# top 10 shrinking ADUs by sku" (both quotes predate the 2026-09-06
# ADU->Daily Movement rename -- see service._TOTAL_DAILY_MOVEMENT_SQL's
# own comment -- underlying metric unchanged). Seven sequential queries
# total (KPIs, top popularity, top daily movement, daily movement by
# brand, top days-of-supply, top growing daily movement, top shrinking
# daily movement) -- _QueryCapturingConnection's fetchone() defaults to
# None (unusable here, an aggregate query with no GROUP BY always returns
# exactly one row), so a tiny local cursor stands in for it that returns
# an empty-but-iterable row/rowset instead, purely so the SQL TEXT of all
# seven queries can still be captured and asserted on without the
# function crashing trying to zip() a real result together.
# Assembly-logic correctness (does each query's result land in the right
# key) is covered separately below via _SequencedConnection, same split
# as test_get_product_* already uses.

class _DashboardQueryCapturingCursor:
    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.queries.append(" ".join(query.split()))

    @property
    def description(self):
        return []

    def fetchall(self):
        return []

    def fetchone(self):
        return ()  # iterable, unlike _QueryCapturingCursor's None default


class _DashboardQueryCapturingConnection:
    def __init__(self):
        self._cursor = _DashboardQueryCapturingCursor()

    def cursor(self):
        return self._cursor


def test_get_dashboard_summary_kpi_query_counts_expected_things():
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    kpi_query = conn.cursor().queries[0]
    for fragment in (
        "select count(*) from products",
        "from products where status = 'current'",
        "from products where status = 'retired'",
        "from products where core_id is null",
        "from products where coverstock_id is null",
        "not exists ( select 1 from product_skus ps where ps.product_id = p.id )",
        "pv.status = 'approved' and pv.summary is not null",
        "pps.status = 'approved' and pps.is_active",
    ):
        assert fragment in kpi_query


def test_get_dashboard_summary_kpi_query_reuses_total_daily_movement_sql():
    """total_catalog_daily_movement must read the SAME materialized
    products.total_daily_movement column (030) list_products' own column
    and sort option already read -- not a second, potentially-drifting
    definition of daily movement. As of the 2026-09-06 materialization
    fix this is a plain sum over the column, not a correlated subquery."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    kpi_query = conn.cursor().queries[0]
    assert "(select coalesce(sum(total_daily_movement), 0) from products) as total_catalog_daily_movement" in kpi_query


def test_get_dashboard_summary_kpi_query_counts_videos_awaiting_transcript():
    """032_transcript_fetcher_runs.sql / Al: "the one step that we cant
    force to happen is generating video summaries... can you check on
    that and then maybe suggest how we can expose that process in the
    ui". Same definition as needs_transcript() in scripts/home_
    transcript_fetcher.py, just aggregated: approved, no transcript_note
    yet, no summary yet."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    kpi_query = conn.cursor().queries[0]
    assert (
        "(select count(*) from product_videos pv where pv.status = 'approved' "
        "and pv.transcript_note is null and pv.summary is null ) as videos_awaiting_transcript"
    ) in kpi_query


def test_get_dashboard_summary_top_popularity_query_shape():
    """As of migration 030, this reads the materialized
    products.popularity_score column directly -- no correlated subquery
    against product_videos anymore (that formula now lives solely in
    refresh_product_scores/app.py)."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[1]
    assert "left join brands b on b.id = p.brand_id" in query
    assert "where p.popularity_score > 0" in query
    assert "order by p.popularity_score desc, p.id asc limit 10" in query
    assert "product_videos" not in query  # the old correlated-subquery shape, must be gone


def test_get_dashboard_summary_top_daily_movement_query_shape():
    """As of migration 030, this reads the materialized
    products.total_daily_movement column directly."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[2]
    assert "left join brands b on b.id = p.brand_id" in query
    assert "where p.total_daily_movement > 0" in query
    assert "order by p.total_daily_movement desc, p.id asc limit 10" in query
    assert "product_sku_stock_history" not in query  # the old correlated-subquery shape, must be gone


def test_get_dashboard_summary_daily_movement_by_brand_query_shape():
    """Unlike the other two, this is a real GROUP BY over ALL brands
    (left join, so a brand with zero matching products/movement still
    shows up at 0 -- Al's "ADUs by brand" ask (predates the ADU->Daily
    Movement rename) reads as the full breakdown, not a filtered
    top-N)."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[3]
    assert "with sku_daily_movement as" in query
    assert "from brands b" in query
    assert "left join products p on p.brand_id = b.id" in query
    assert "group by b.name" in query
    assert "order by total_daily_movement desc" in query
    assert "where t.total_daily_movement > 0" not in query  # no >0 filter here, unlike top_daily_movement


def test_get_dashboard_summary_top_growing_daily_movement_query_shape():
    """Al: "top 10 growth ADUs... by sku" (predates the ADU->Daily
    Movement rename). Compares the current
    DAILY_MOVEMENT_LOOKBACK_DAYS-day window's per-SKU rate against the
    DAILY_MOVEMENT_LOOKBACK_DAYS days before that -- both windows driven
    off DAILY_MOVEMENT_LOOKBACK_DAYS (not hardcoded literals), confirming
    the "current" window stays in lockstep with every other daily-
    movement query's own definition of "current". Index 4, not 5 --
    top_days_of_supply is no longer one of get_dashboard_summary's own
    queries (see service.get_top_days_of_supply's own docstring for
    why)."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[4]
    assert "with cw as" in query
    assert "pw as" in query
    assert ("interval '%d days'" % service.DAILY_MOVEMENT_LOOKBACK_DAYS) in query
    assert ("interval '%d days'" % (2 * service.DAILY_MOVEMENT_LOOKBACK_DAYS)) in query
    assert "where cw.daily_movement is not null and pw.daily_movement is not null and (cw.daily_movement - pw.daily_movement) > 0" in query
    assert "order by (cw.daily_movement - pw.daily_movement) desc, sk.id asc limit 10" in query


def test_get_dashboard_summary_top_shrinking_daily_movement_query_shape():
    """Mirror image of top_growing_daily_movement immediately above --
    same shape, opposite filter/sort direction (biggest decrease
    first)."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[5]
    assert "with cw as" in query
    assert "pw as" in query
    assert "where cw.daily_movement is not null and pw.daily_movement is not null and (cw.daily_movement - pw.daily_movement) < 0" in query
    assert "order by (cw.daily_movement - pw.daily_movement) asc, sk.id asc limit 10" in query


def test_get_dashboard_summary_transcript_fetcher_last_run_query_shape():
    """032_transcript_fetcher_runs.sql -- one extra query, run last, reading
    the most recent Pi-cron heartbeat row (see record_transcript_fetcher_
    run's docstring for how a row gets there)."""
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)

    query = conn.cursor().queries[6]
    assert "from transcript_fetcher_runs" in query
    assert "order by ran_at desc" in query
    assert "limit 1" in query


def test_get_dashboard_summary_only_runs_seven_queries():
    conn = _DashboardQueryCapturingConnection()
    service.get_dashboard_summary(conn)
    assert len(conn.cursor().queries) == 7


def test_get_dashboard_summary_assembles_all_six_results():
    conn = _SequencedConnection([
        {  # KPIs
            "columns": [
                "total_products", "current_products", "retired_products",
                "missing_core", "missing_coverstock", "missing_skus",
                "products_with_video", "products_with_price_tracking",
                "total_catalog_daily_movement", "videos_awaiting_transcript",
            ],
            "one": (500, 350, 150, 12, 3, 7, 200, 180, "1234.5", 9),
        },
        {  # top_popularity
            "columns": ["id", "name", "brand_name", "popularity_score"],
            "all": [
                ("prod-1", "Absolute", "Storm", "980.2"),
                ("prod-2", "Phaze II", "Storm", "875.0"),
            ],
        },
        {  # top_daily_movement
            "columns": ["id", "name", "brand_name", "total_daily_movement"],
            "all": [
                ("prod-3", "Black Widow 3.0", "Hammer", "42.5"),
            ],
        },
        {  # daily_movement_by_brand
            "columns": ["brand_name", "total_daily_movement"],
            "all": [
                ("Storm", "300.1"),
                ("Hammer", "150.0"),
                ("Ebonite", "0"),
            ],
        },
        {  # top_growing_daily_movement
            "columns": ["product_id", "name", "brand_name", "weight_lbs", "previous_daily_movement", "current_daily_movement", "delta_daily_movement"],
            "all": [
                ("prod-5", "Intel Tour", "900 Global", 16, "2.00", "5.70", "3.70"),
            ],
        },
        {  # top_shrinking_daily_movement
            "columns": ["product_id", "name", "brand_name", "weight_lbs", "previous_daily_movement", "current_daily_movement", "delta_daily_movement"],
            "all": [
                ("prod-6", "Bionic", "900 Global", 14, "6.00", "1.50", "-4.50"),
            ],
        },
        {  # transcript_fetcher_last_run (032)
            "columns": ["fetcher_name", "ran_at", "total", "got_transcript", "no_captions", "errors"],
            "one": ("browser", "2026-09-08T07:00:00+00:00", 4, 3, 1, 0),
        },
    ])

    result = service.get_dashboard_summary(conn)

    assert result["kpis"] == {
        "total_products": 500, "current_products": 350, "retired_products": 150,
        "missing_core": 12, "missing_coverstock": 3, "missing_skus": 7,
        "products_with_video": 200, "products_with_price_tracking": 180,
        "total_catalog_daily_movement": "1234.5", "videos_awaiting_transcript": 9,
    }
    assert result["top_popularity"] == [
        {"id": "prod-1", "name": "Absolute", "brand_name": "Storm", "popularity_score": "980.2"},
        {"id": "prod-2", "name": "Phaze II", "brand_name": "Storm", "popularity_score": "875.0"},
    ]
    assert result["top_daily_movement"] == [
        {"id": "prod-3", "name": "Black Widow 3.0", "brand_name": "Hammer", "total_daily_movement": "42.5"},
    ]
    assert result["daily_movement_by_brand"] == [
        {"brand_name": "Storm", "total_daily_movement": "300.1"},
        {"brand_name": "Hammer", "total_daily_movement": "150.0"},
        {"brand_name": "Ebonite", "total_daily_movement": "0"},
    ]
    assert "top_days_of_supply" not in result  # split out, see get_top_days_of_supply
    assert result["top_growing_daily_movement"] == [
        {"product_id": "prod-5", "name": "Intel Tour", "brand_name": "900 Global", "weight_lbs": 16,
         "previous_daily_movement": "2.00", "current_daily_movement": "5.70", "delta_daily_movement": "3.70"},
    ]
    assert result["top_shrinking_daily_movement"] == [
        {"product_id": "prod-6", "name": "Bionic", "brand_name": "900 Global", "weight_lbs": 14,
         "previous_daily_movement": "6.00", "current_daily_movement": "1.50", "delta_daily_movement": "-4.50"},
    ]
    assert result["transcript_fetcher_last_run"] == {
        "fetcher_name": "browser", "ran_at": "2026-09-08T07:00:00+00:00",
        "total": 4, "got_transcript": 3, "no_captions": 1, "errors": 0,
    }


def test_get_dashboard_summary_transcript_fetcher_last_run_none_when_table_empty():
    """No heartbeat has ever landed (fresh deploy, or the Pi hasn't run
    since 032 shipped) -- admin-spa treats None as "never reported", not
    a stale zero-value run."""
    conn = _SequencedConnection([
        {"columns": ["total_products", "current_products", "retired_products", "missing_core",
                     "missing_coverstock", "missing_skus", "products_with_video",
                     "products_with_price_tracking", "total_catalog_daily_movement",
                     "videos_awaiting_transcript"],
         "one": (0, 0, 0, 0, 0, 0, 0, 0, "0", 0)},
        {"columns": ["id", "name", "brand_name", "popularity_score"], "all": []},
        {"columns": ["id", "name", "brand_name", "total_daily_movement"], "all": []},
        {"columns": ["brand_name", "total_daily_movement"], "all": []},
        {"columns": ["product_id", "name", "brand_name", "weight_lbs", "previous_daily_movement",
                     "current_daily_movement", "delta_daily_movement"], "all": []},
        {"columns": ["product_id", "name", "brand_name", "weight_lbs", "previous_daily_movement",
                     "current_daily_movement", "delta_daily_movement"], "all": []},
        {"columns": ["fetcher_name", "ran_at", "total", "got_transcript", "no_captions", "errors"], "one": None},
    ])

    result = service.get_dashboard_summary(conn)

    assert result["transcript_fetcher_last_run"] is None


# --- get_top_days_of_supply / list_sku_weights: split out of
# get_dashboard_summary specifically so Al's weight-toggle ask ("can we
# put a filter so we can toggle the different weights so that we can see
# 15 only or 15 and 14 etc.") can re-run just this one query, not the
# other six dashboard queries, on every checkbox change. A dedicated
# params-capturing double is needed here (unlike the query-text-only
# doubles above) since the whole point of this test is confirming
# weight_lbs is actually bound as a query parameter, not just present in
# the SQL text.

class _ParamsCapturingCursor:
    def __init__(self):
        self.calls = []  # list of (query_text, params)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.calls.append((" ".join(query.split()), params))

    @property
    def description(self):
        return []

    def fetchall(self):
        return []


class _ParamsCapturingConnection:
    def __init__(self):
        self._cursor = _ParamsCapturingCursor()

    def cursor(self):
        return self._cursor


def test_get_top_days_of_supply_unfiltered_omits_weight_clause_and_params():
    conn = _ParamsCapturingConnection()
    service.get_top_days_of_supply(conn)

    query, params = conn.cursor().calls[0]
    assert "and sk.weight_lbs = any(" not in query
    assert params == []


def test_get_top_days_of_supply_filtered_adds_weight_clause_and_params():
    conn = _ParamsCapturingConnection()
    service.get_top_days_of_supply(conn, weight_lbs=[15, 14])

    query, params = conn.cursor().calls[0]
    assert "and sk.weight_lbs = any(%s)" in query
    assert params == [[15, 14]]


def test_get_top_days_of_supply_query_shape():
    """Same query shape the old get_dashboard_summary-embedded version
    had -- this function is a pure extraction, not a rewrite."""
    conn = _ParamsCapturingConnection()
    service.get_top_days_of_supply(conn)

    query, _ = conn.cursor().calls[0]
    assert "with sa as" in query
    assert "latest_qty as" in query
    assert "distinct on (product_sku_id)" in query
    assert "sk.weight_lbs" in query
    assert "where sa.daily_movement > 0 and lq.quantity is not null" in query
    assert "order by (lq.quantity / sa.daily_movement) asc, sk.id asc limit 10" in query


def test_get_top_days_of_supply_only_runs_one_query():
    conn = _ParamsCapturingConnection()
    service.get_top_days_of_supply(conn, weight_lbs=[15])
    assert len(conn.cursor().calls) == 1


def test_get_top_days_of_supply_assembles_rows():
    conn = _SequencedConnection([
        {
            "columns": ["product_id", "name", "brand_name", "weight_lbs", "daily_movement", "latest_quantity", "days_of_supply"],
            "all": [
                ("prod-4", "Fallout", "Roto Grip", 15, "8.90", 4, "0.4"),
            ],
        },
    ])

    result = service.get_top_days_of_supply(conn, weight_lbs=[15])

    assert result == [
        {"product_id": "prod-4", "name": "Fallout", "brand_name": "Roto Grip", "weight_lbs": 15,
         "daily_movement": "8.90", "latest_quantity": 4, "days_of_supply": "0.4"},
    ]


def test_list_sku_weights_query_shape():
    conn = _QueryCapturingConnection()
    service.list_sku_weights(conn)

    query = conn.cursor().queries[0]
    assert "select distinct weight_lbs from product_skus" in query
    assert "where weight_lbs is not null" in query
    assert "order by weight_lbs" in query


def test_list_sku_weights_returns_flat_list():
    conn = _SequencedConnection([
        {"columns": ["weight_lbs"], "all": [(12,), (14,), (15,), (16,)]},
    ])
    assert service.list_sku_weights(conn) == [12, 14, 15, 16]


# --- get_catalog_daily_movement_history: real follow-up ask, same
# session, Al: "can we add some data over time charts to the dashboard,
# maybe total catalog adu over time similar to what we have per product
# 7d, 30d, 90d, 1y and all picker" (predates the 2026-09-06 ADU->Daily
# Movement rename). A DIFFERENT definition from
# kpis.total_catalog_daily_movement above (see the function's own
# docstring) -- a real, honest, catalog-wide rolling-
# DAILY_MOVEMENT_LOOKBACK_DAYS-day average, not that exact per-SKU-gated
# formula replayed at every historical day.

def test_get_catalog_daily_movement_history_query_shape():
    conn = _QueryCapturingConnection()
    service.get_catalog_daily_movement_history(conn)

    query = conn.cursor().queries[0]
    assert "with bounds as" in query
    assert "generate_series(min_day, max_day, interval '1 day')" in query
    assert "product_sku_stock_history" in query
    assert "lag(psh.quantity) over (partition by psh.product_sku_id order by psh.checked_at)" in query
    # Drops-only, same interpretation as
    # _TOTAL_DAILY_MOVEMENT_SQL/daily_movement_by_brand.
    assert "case when delta < 0 then -delta else 0 end" in query
    # Rolling 30-day trailing window, driven off
    # DAILY_MOVEMENT_LOOKBACK_DAYS (not a second hardcoded literal) --
    # confirms the two stay in lockstep.
    assert ("rows between %d preceding and current row" % (service.DAILY_MOVEMENT_LOOKBACK_DAYS - 1)) in query
    assert ("/ %s as total_daily_movement" % float(service.DAILY_MOVEMENT_LOOKBACK_DAYS)) in query


def test_get_catalog_daily_movement_history_only_runs_one_query():
    conn = _QueryCapturingConnection()
    service.get_catalog_daily_movement_history(conn)
    assert len(conn.cursor().queries) == 1


def test_get_catalog_daily_movement_history_assembles_day_and_total_rows():
    conn = _SequencedConnection([
        {
            "columns": ["day", "total_daily_movement"],
            "all": [
                ("2026-07-01", "0.00"),
                ("2026-07-02", "3.50"),
                ("2026-07-03", "3.90"),
            ],
        },
    ])

    result = service.get_catalog_daily_movement_history(conn)

    assert result == [
        {"day": "2026-07-01", "total_daily_movement": "0.00"},
        {"day": "2026-07-02", "total_daily_movement": "3.50"},
        {"day": "2026-07-03", "total_daily_movement": "3.90"},
    ]


def test_get_catalog_daily_movement_history_empty_when_no_stock_history():
    conn = _SequencedConnection([{"columns": ["day", "total_daily_movement"], "all": []}])
    assert service.get_catalog_daily_movement_history(conn) == []


# --- list_products: missing_core filter + the cores join (migration 007).
# The p./c. aliasing above exists specifically because of this join --
# products and cores both have a plain "name" column, so left-joining
# cores in made every previously-bare column reference ambiguous. Confirms
# the join is actually present (core_name selected) and that missing_core
# adds the expected "core_id is null" clause only when passed.

def test_list_products_joins_cores_and_omits_missing_core_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "left join cores c on c.id = p.core_id" in query
    assert "c.name as core_name" in query
    assert "left join brands b on b.id = p.brand_id" in query
    assert "b.name as brand_name" in query
    assert "core_id is null" not in query


def test_list_products_missing_core_adds_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_core=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.core_id is null" in query


# --- list_products: article_id/article_status -- left-joined from
# product_articles (022_product_articles.sql, one row max per product,
# unique on product_id) so admin-spa's Products list can render a
# per-row Article status icon without a second round-trip. Al: "add
# icons to the product list items to click on the different elements
# that could be associated with them from the list... an article icon
# with state so green if approved, yellow if pending, and grey if not
# generated." Always joined/selected (no opt-in flag), same "cheap
# enough to include unconditionally" convention core_name/coverstock_
# name/the three materialized score columns above already follow --
# there's no filter argument gating this one, just the always-present
# join.

def test_list_products_joins_product_articles_for_article_status():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "left join product_articles pa on pa.product_id = p.id" in query
    assert "pa.id as article_id" in query
    assert "pa.status as article_status" in query


# --- list_products: video_count/approved_video_count/approved_summarized_
# video_count -- Al's direct follow-up to the article icon: "can we add
# one similar for videos. similar state. grey if none approved and yellow
# if approve but no summaries and green if approved and summaries. maybe
# a count next to the icon for number of videos." Unlike product_articles
# (one-to-one, plain left join), product_videos is one-to-many -- this
# needs a `left join lateral` computing all three counts in one pass
# rather than a join that would fan out the product row per video.

def test_list_products_joins_lateral_video_counts():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "left join lateral (" in query
    assert "count(*) as video_count" in query
    assert "count(*) filter (where pv.status = 'approved') as approved_video_count" in query
    assert (
        "count(*) filter (where pv.status = 'approved' and pv.summary is not null) "
        "as approved_summarized_video_count" in query
    )
    assert "from product_videos pv" in query
    assert "where pv.product_id = p.id" in query
    assert ") v on true" in query
    assert "coalesce(v.video_count, 0) as video_count" in query
    assert "coalesce(v.approved_video_count, 0) as approved_video_count" in query
    assert "coalesce(v.approved_summarized_video_count, 0) as approved_summarized_video_count" in query


# --- list_products: source_platform filter -- built for
# scripts/rescrape_netsuite_products.py (the MOTIV image-scoping fix's
# catalog-wide cleanup, see netsuite_product_scraper's "SECOND real bug"
# section and DEPLOY_RUNBOOK.md 6e.6).

def test_list_products_source_platform_adds_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, source_platform="netsuite", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.source_platform = %s" in query


def test_list_products_omits_source_platform_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.source_platform" not in query


# --- list_products: status filter -- Al's direct ask after the Combat/
# display_order investigation, to filter the Products tab down to just
# current (or just retired) product lines. Same shape as source_platform
# above: adds "p.status = %s" only when passed, param-bound (not string-
# interpolated), no validation against the enum's two values.

def test_list_products_status_adds_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, status="current", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.status = %s" in query


def test_list_products_omits_status_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.status = %s" not in query


# --- list_products: popularity_score/total_daily_movement/demand_score
# -- Al's original asks: video-popularity time decay ("can we build in a
# view_count time decay so that older videos will organically move down a
# 'popular' ranking"), catalog-wide unit movement ("can we add the sum of
# the ADUs for each product to the main table"), and a blended Demand
# Score ("loosely avg daily movement is a demand number... we could take
# this demand number and enhance the popularity number"). As of migration
# 030 (2026-09-06 performance fix), all three are plain materialized
# columns on `products`, recomputed daily by refresh_product_scores/
# app.py -- list_products below just reads them now; no correlated
# subqueries or CTEs left in this query at all. The formula-level tests
# (half-life value, avg-not-sum, drops-only movement, demand weights,
# etc.) live in tests/test_refresh_product_scores.py instead.

def test_list_products_always_selects_the_three_materialized_score_columns():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.popularity_score" in query
    assert "p.total_daily_movement" in query
    assert "p.demand_score" in query
    # None of the old live-computed shapes should remain in this query.
    # NOTE: product_videos itself is no longer a valid "must be absent"
    # check here -- the video-status-icon feature (see the "left join
    # lateral" tests above) added a legitimate, deliberate join against
    # it for an unrelated reason (video_count/approved_video_count/
    # approved_summarized_video_count). percent_rank()/product_sku_
    # stock_history are still the right "old scoring shape is gone"
    # checks: neither has any other reason to appear in this query.
    assert "product_sku_stock_history" not in query
    assert "percent_rank()" not in query


def test_list_products_sort_popularity_orders_by_score_desc():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="popularity", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.popularity_score desc, p.id asc limit %s offset %s" in query


def test_list_products_sort_total_daily_movement_orders_by_column_desc():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="total_daily_movement", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.total_daily_movement desc, p.id asc limit %s offset %s" in query


def test_list_products_sort_demand_score_orders_by_column_desc():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="demand_score", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.demand_score desc, p.id asc limit %s offset %s" in query


def test_list_products_default_sort_unaffected_by_score_columns():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.updated_at desc, p.id asc limit %s offset %s" in query


def test_list_products_score_columns_still_present_alongside_filters():
    """The three score columns are part of the fixed SELECT list, not
    conditionally built like the WHERE clauses below them -- they must
    survive regardless of which list_products filters are active."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, brand_id="some-brand-id", missing_core=True, sort="newest", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.popularity_score" in query
    assert "p.total_daily_movement" in query
    assert "p.demand_score" in query


# --- common-sense sort options (Al's ask: "lets add some common sense
# sort options for both the admin and consumer UIs") -- newest/oldest,
# alphabetical by name. See service.py's _SORT_ORDER_BY.
#
# REAL BUG, Al: "sorted by oldest the newest aren't at the end." newest/
# oldest used to sort on `p.release_date` alone with `nulls last` in
# both directions -- since release_date is sparse (most of the catalog
# has none), that dumped the majority of the catalog into one block
# after every dated row, tie-broken only by a random UUID (p.id), with
# zero real chronological ordering inside that block. Fixed to sort on
# `coalesce(p.release_date, p.first_seen_at::date)` instead -- see
# _SORT_ORDER_BY's own comment in service.py for the full writeup. These
# two tests now assert the fixed SQL text (they used to assert the buggy
# `p.release_date ... nulls last` text directly, which is exactly what
# let this bug ship unnoticed).

def test_list_products_sort_newest_orders_by_coalesced_release_date_desc():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="newest", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by coalesce(p.release_date, p.first_seen_at::date) desc, p.id asc limit %s offset %s" in query


def test_list_products_sort_oldest_orders_by_coalesced_release_date_asc():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="oldest", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by coalesce(p.release_date, p.first_seen_at::date) asc, p.id asc limit %s offset %s" in query


def test_list_products_sort_newest_no_longer_uses_bare_release_date_nulls_last():
    """Regression guard for the bug itself: `nulls last` on bare
    p.release_date is exactly the pattern that segregated undated rows
    into one randomly-UUID-ordered block. Confirms the fix actually
    replaced it rather than just adding coalesce() alongside the old
    text somehow."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="newest", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.release_date desc nulls last" not in query


def test_list_products_sort_name_asc_orders_alphabetically():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="name_asc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.name asc, p.id asc limit %s offset %s" in query


def test_list_products_sort_name_desc_orders_reverse_alphabetically():
    conn = _QueryCapturingConnection()
    service.list_products(conn, sort="name_desc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "order by p.name desc, p.id asc limit %s offset %s" in query


# (duplicate test_list_products_sort_total_daily_movement_orders_by_column_desc
# removed here -- see the materialized-columns block above, which now
# covers this same sort option reading the real p.total_daily_movement
# column instead of a select-list alias.)


def test_list_products_every_sort_option_keeps_id_tiebreaker():
    conn = _QueryCapturingConnection()
    for sort_value in service._SORT_ORDER_BY:
        conn.cursor().queries.clear()
        service.list_products(conn, sort=sort_value, limit=50, offset=0)
        query = conn.cursor().queries[0]
        assert ", p.id asc limit %s offset %s" in query, f"sort={sort_value!r} missing id tiebreaker"


# --- count_products -- direct follow-up to the oldest/newest sort bug
# report, Al: "it doesn't have number of pages and first and last
# buttons." Backs GET /products' new `total` response field. Shares
# _build_products_where with list_products (see that helper's own
# docstring) rather than hand-duplicating the filter branches, so these
# tests focus on the parts unique to count_products (the count(*) shape,
# no order/limit/offset) plus a couple of representative filters to
# confirm the shared helper actually got wired in on this side too --
# full per-filter coverage already exists above for list_products,
# and _build_products_where guarantees the two can't drift apart.

class _CountQueryCapturingCursor:
    def __init__(self):
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.queries.append(" ".join(query.split()))

    def fetchone(self):
        # (0,) rather than _QueryCapturingCursor's bare None -- unlike
        # every other function reusing that fake, count_products
        # unconditionally does cur.fetchone()[0], so the fake needs to be
        # a real subscriptable single-row result, not "no row found".
        return (0,)


class _CountQueryCapturingConnection:
    def __init__(self):
        self._cursor = _CountQueryCapturingCursor()

    def cursor(self):
        return self._cursor


def test_count_products_base_query_shape():
    conn = _CountQueryCapturingConnection()
    service.count_products(conn)

    query = conn.cursor().queries[0]
    assert query == "select count(*) from products p where 1=1"


def test_count_products_returns_the_row_value():
    conn = _CountQueryCapturingConnection()
    result = service.count_products(conn)
    assert result == 0


def test_count_products_no_order_by_limit_or_offset():
    """count_products never needs sort/limit/offset -- how many rows
    match a filter set doesn't depend on how they're ordered or which
    page is being viewed. Confirms the shared _build_products_where
    fragment doesn't accidentally carry any of list_products' own
    order-by/limit/offset suffix along with it."""
    conn = _CountQueryCapturingConnection()
    service.count_products(conn, status="current")

    query = conn.cursor().queries[0]
    assert "order by" not in query
    assert "limit" not in query
    assert "offset" not in query


def test_count_products_applies_status_filter():
    conn = _CountQueryCapturingConnection()
    service.count_products(conn, status="retired")

    query = conn.cursor().queries[0]
    assert "and p.status = %s" in query


def test_count_products_applies_missing_core_filter():
    conn = _CountQueryCapturingConnection()
    service.count_products(conn, missing_core=True)

    query = conn.cursor().queries[0]
    assert "and p.core_id is null" in query


def test_count_products_applies_search_filter():
    conn = _CountQueryCapturingConnection()
    service.count_products(conn, search="Phaze")

    query = conn.cursor().queries[0]
    assert "and p.name ilike %s" in query


def test_count_products_and_list_products_share_the_same_where_builder():
    """Guards against the two filter sets drifting apart by hand --
    directly confirms both call through _build_products_where rather
    than each maintaining their own copy of the 11 filter branches."""
    where_sql, params = service._build_products_where(
        brand_id="some-brand-id", missing_core=True, status="current",
    )
    assert "and p.brand_id = %s" in where_sql
    assert "and p.core_id is null" in where_sql
    assert "and p.status = %s" in where_sql
    assert params == ["some-brand-id", "current"]


# --- list_products: p.release_date column -- real ask from Al ("can we
# pull in the available date from the motiv product page as a release
# date column on products"). Every scraper already parsed and persisted
# this (see 003_date_tracking_and_bowwwl.sql + each *_product_scraper
# module's parse_release_date/upsert_product), it just wasn't in this
# curated SELECT list or rendered anywhere -- this confirms it's actually
# selected now. No filter/params involved, so a plain query-text check is
# enough, same convention as the cores-join test above.

def test_list_products_selects_release_date():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.release_date" in query


# --- list_cores / get_core: the "other direction" view of core_name/
# core_type (GET /cores, GET /cores/{id}) -- see service.list_cores'
# docstring for why this exists (multiple products can share one core,
# invisible from the Products tab alone). SQL-text-capturing tests only,
# same convention as list_products' filter tests above -- no real Postgres
# in this sandbox to exercise the actual join/group-by/count behavior
# against. get_core itself (like get_product, get_review_item, etc.) isn't
# otherwise unit tested beyond its not-found path, for the same reason.

def test_list_cores_default_query_joins_brands_and_counts_products():
    conn = _QueryCapturingConnection()
    service.list_cores(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "join brands b on b.id = c.brand_id" in query
    assert "left join products p on p.core_id = c.id" in query
    assert "count(p.id) as product_count" in query
    assert "group by c.id, b.name" in query
    assert "order by product_count desc, c.name asc, c.id asc" in query
    assert "c.brand_id = %s" not in query  # not real SQL, guards against copy-paste
    assert "c.name ilike %s" not in query


def test_list_cores_brand_id_filter_adds_clause():
    conn = _QueryCapturingConnection()
    service.list_cores(conn, brand_id="brand-abc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "and c.brand_id = %s" in query


def test_list_cores_search_filter_adds_ilike_clause():
    conn = _QueryCapturingConnection()
    service.list_cores(conn, search="Collision", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "and c.name ilike %s" in query


def test_get_core_returns_none_for_missing_id():
    """_QueryCapturingCursor.fetchone() defaults to None (see that class'
    own comment) -- get_core's early `if row is None: return None` means
    the second (products-by-core_id) query never even runs, which this
    also confirms by checking only one query was issued."""
    conn = _QueryCapturingConnection()

    result = service.get_core(conn, "does-not-exist")

    assert result is None
    queries = conn.cursor().queries
    assert len(queries) == 1
    assert "join brands b on b.id = c.brand_id" in queries[0]
    assert "where c.id = %s" in queries[0]


# --- list_categories (migration 031 -- Learn-site content taxonomy) --

def test_list_categories_queries_categories_and_article_types_tables():
    """Al: 'having Categories with one being Bowling balls and Ball
    review being a type of article' -- two separate lookup tables read
    (not one denormalized query), same nest-in-Python shape as public_
    api's own list_categories (see that module's own test coverage)."""
    conn = _QueryCapturingConnection()
    service.list_categories(conn)

    queries = conn.cursor().queries
    assert len(queries) == 2
    assert "from categories" in queries[0]
    assert "order by c.display_order, c.name" in queries[0]
    assert "from article_types" in queries[1]
    assert "order by display_order, name" in queries[1]


def test_list_categories_selects_product_type_hint():
    """admin_api's copy includes categories.product_type (public_api's
    Learn-facing copy doesn't need it) -- this is the optional hint back
    to products.product_type that resolve_category_and_article_type
    joins on, and the Articles review tab will eventually want to show
    it. Deliberately NOT a foreign key (see migration 031's own header
    comment) -- just a plain column, so no join needed to select it."""
    conn = _QueryCapturingConnection()
    service.list_categories(conn)

    query = conn.cursor().queries[0]
    assert "product_type" in query


# --- list_products: missing_coverstock filter + coverstock_id/name
# columns (migration 008) -- Al's direct follow-up to the cores work,
# "can we do the same thing we did for cores for covers, those are also
# shared across many balls".

def test_list_products_selects_coverstock_id_and_name():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.coverstock_id" in query
    assert "p.coverstock_name" in query


def test_list_products_missing_coverstock_adds_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_coverstock=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.coverstock_id is null" in query


def test_list_products_omits_missing_coverstock_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.coverstock_id is null" not in query


# --- list_products: missing_skus filter -- real incident, Al: product
# 56897c0b-e3ec-4314-a8dc-238e1b8b7a75 (Storm Tropical Surge Black/Cherry)
# had zero product_skus despite its real page clearly showing weight/RG/
# differential values (root cause: commercebuild_product_scraper's
# parse_tech_data_pdf_url missing a "Tech Sheet" wording variant, now
# fixed). Unlike missing_core/missing_coverstock (a nullable column
# directly on products), product_skus is a separate table, so this is a
# `not exists` subquery.

def test_list_products_missing_skus_adds_not_exists_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_skus=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_skus ps where ps.product_id = p.id)" in query


def test_list_products_omits_missing_skus_filter_by_default():
    # Scoped to the specific NOT EXISTS filter clause rather than a
    # blanket "product_skus" substring check --
    # _TOTAL_DAILY_MOVEMENT_SQL now legitimately joins product_skus
    # (aliased ps_dm) unconditionally on every call to compute the Total
    # Daily Movement column, so a bare "product_skus" absence check
    # would false-positive now that it's a normal part of every query,
    # filter or not.
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_skus ps where ps.product_id = p.id)" not in query


def test_list_products_missing_skus_combines_with_source_platform():
    # scripts/rescrape_commercebuild_products.py's exact call shape --
    # both filters must AND together, not override each other.
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_skus=True, source_platform="commercebuild", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_skus ps where ps.product_id = p.id)" in query
    assert "p.source_platform = %s" in query


# --- list_products: html_fallback_skus filter -- later real follow-up,
# Al: "viking still only has 1 sku". commercebuild_product_scraper's
# _html_fallback_skus stopgap (missing_skus' own fix) gives an
# image-based-PDF product exactly one source='html' product_skus row --
# a nonzero count, so it stops matching missing_skus above at all, even
# though it's still missing the other real weights until Amazon Textract
# OCR (parse_tech_data_pdf_via_textract) recovers the full table on a
# rescrape. This filter is how to find that specific in-between state
# again: at least one product_skus row exists, AND none of them are
# anything other than source='html'.
#
# REAL BUG, caught live via the batch panel itself: without a
# source_platform scope, this filter matched roughly the entire non-
# commercebuild catalog -- Al pasted a batch log of 1034 "matches" that
# turned out to be real Hammer/Track/Ebonite ball names (Black Widow,
# Raw Hammer, Theorem Delta, Paradox, Scandal, all confirmed against
# this repo's own tests/fixtures/hammer_*.json/track_*.json), because
# every non-commercebuild scraper writes source='html' as its SKUs'
# ONLY, correct, healthy source -- "every row is html" only means
# "still needs OCR" on commercebuild specifically.

def test_list_products_html_fallback_skus_adds_exists_and_not_exists_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, html_fallback_skus=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "exists (select 1 from product_skus ps3 where ps3.product_id = p.id)" in query
    assert "not exists (select 1 from product_skus ps4 where ps4.product_id = p.id and ps4.source <> 'html')" in query


def test_list_products_html_fallback_skus_scoped_to_commercebuild():
    """Real regression test for the Hammer/Track/Ebonite false-positive
    bug above -- this filter must ALWAYS restrict to commercebuild, even
    when the caller doesn't pass source_platform explicitly, since "all
    SKU rows are source='html'" is the normal, correct, healthy state on
    every other platform."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, html_fallback_skus=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "p.source_platform = 'commercebuild'" in query


def test_list_products_omits_html_fallback_skus_filter_by_default():
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "ps4.source <> 'html'" not in query


def test_list_products_html_fallback_skus_distinct_from_missing_skus():
    """The two filters must add DIFFERENT where-clause text -- a zero-row
    product should match missing_skus but not html_fallback_skus (there's
    no row to be all-html), and a product with one source='html' row
    should match html_fallback_skus but not missing_skus (it has a row).
    This only asserts the generated SQL text differs when each filter is
    used alone -- the actual row-level semantics aren't exercised here
    (FakeCursor doesn't model NOT EXISTS/EXISTS subqueries), same
    limitation as every other missing_*/html_fallback_skus test in this
    file, all of which check generated SQL text via
    _QueryCapturingConnection rather than real query execution."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_skus=True, limit=50, offset=0)
    missing_skus_query = conn.cursor().queries[0]

    conn2 = _QueryCapturingConnection()
    service.list_products(conn2, html_fallback_skus=True, limit=50, offset=0)
    html_fallback_query = conn2.cursor().queries[0]

    assert "not exists (select 1 from product_skus ps where ps.product_id = p.id)" in missing_skus_query
    assert "not exists (select 1 from product_skus ps where ps.product_id = p.id)" not in html_fallback_query
    assert "ps4.source <> 'html'" in html_fallback_query
    assert "ps4.source <> 'html'" not in missing_skus_query


def test_list_products_html_fallback_skus_combines_with_source_platform():
    """Passing source_platform explicitly alongside html_fallback_skus is
    redundant (the filter already hardcodes the commercebuild scope) but
    harmless -- both the hardcoded literal and the parameterized clause
    end up in the query, ANDed together, not conflicting."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, html_fallback_skus=True, source_platform="commercebuild", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "ps4.source <> 'html'" in query
    assert "p.source_platform = 'commercebuild'" in query
    assert "p.source_platform = %s" in query


# --- list_products: missing_video_candidates filter -- Al's ask after
# learning VideoDiscoveryFunction's search job (the thing that actually
# calls YouTube's search.list to find candidate review videos) is
# deliberately manual/invoke-only, not scheduled, because search.list is
# capped at 100 calls/day for this project -- there's no automatic
# "search every new product" step. This filter finds every product with
# ZERO product_videos rows of any status, i.e. never searched at all
# (indistinguishable here from "searched and came up empty" -- same
# `not exists` shape as missing_skus, product_videos is a separate table).

def test_list_products_missing_video_candidates_adds_not_exists_filter_sql():
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_video_candidates=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_videos pv where pv.product_id = p.id)" in query


def test_list_products_omits_missing_video_candidates_filter_by_default():
    # Checks for the exact WHERE-clause text this filter adds (a plain,
    # unscoped `not exists`), not just any mention of product_videos --
    # other filters below (needs_video_summary_refresh/has_approved_
    # video_summaries) also reference product_videos with their own,
    # differently-scoped `exists` clauses.
    conn = _QueryCapturingConnection()
    service.list_products(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_videos pv where pv.product_id = p.id)" not in query


def test_list_products_missing_video_candidates_combines_with_status():
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_video_candidates=True, status="current", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "not exists (select 1 from product_videos pv where pv.product_id = p.id)" in query
    assert "p.status = %s" in query


def test_list_products_missing_video_candidates_distinct_from_needs_video_summary_refresh():
    """Not the same filter as needs_video_summary_refresh/has_approved_
    video_summaries -- those both require an EXISTING approved+summarized
    video (an `exists` check with pv.status/pv.summary conditions inside
    it); this one requires the opposite, zero product_videos rows of any
    status at all -- the WHERE-clause text this filter adds has no
    status/summary condition inside it (unlike needs_video_summary_
    refresh/has_approved_video_summaries' own `exists` clauses, which
    do)."""
    conn = _QueryCapturingConnection()
    service.list_products(conn, missing_video_candidates=True, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "and not exists (select 1 from product_videos pv where pv.product_id = p.id)" in query
    # needs_video_summary_refresh/has_approved_video_summaries' own `exists`
    # clause text (single-spaced, matching how _QueryCapturingCursor
    # normalizes whitespace) -- must NOT be present, confirming this is a
    # genuinely different WHERE condition, not the same filter reused.
    assert "and exists ( select 1 from product_videos pv where pv.product_id = p.id and pv.status = 'approved' and pv.summary is not null )" not in query


# --- list_coverstocks / get_coverstock: the exact same "other direction"
# view as list_cores/get_core above, one migration later (008). Same
# SQL-text-capturing convention, same reasoning (no real Postgres in this
# sandbox).

def test_list_coverstocks_default_query_joins_brands_and_counts_products():
    conn = _QueryCapturingConnection()
    service.list_coverstocks(conn, limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "join brands b on b.id = cs.brand_id" in query
    assert "left join products p on p.coverstock_id = cs.id" in query
    assert "count(p.id) as product_count" in query
    assert "group by cs.id, b.name" in query
    assert "order by product_count desc, cs.name asc, cs.id asc" in query
    assert "cs.brand_id = %s" not in query  # not real SQL, guards against copy-paste
    assert "cs.name ilike %s" not in query


def test_list_coverstocks_brand_id_filter_adds_clause():
    conn = _QueryCapturingConnection()
    service.list_coverstocks(conn, brand_id="brand-abc", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "and cs.brand_id = %s" in query


def test_list_coverstocks_search_filter_adds_ilike_clause():
    conn = _QueryCapturingConnection()
    service.list_coverstocks(conn, search="Pearl Reactive", limit=50, offset=0)

    query = conn.cursor().queries[0]
    assert "and cs.name ilike %s" in query


def test_get_coverstock_returns_none_for_missing_id():
    """Same not-found short-circuit convention as get_core."""
    conn = _QueryCapturingConnection()

    result = service.get_coverstock(conn, "does-not-exist")

    assert result is None
    queries = conn.cursor().queries
    assert len(queries) == 1
    assert "join brands b on b.id = cs.brand_id" in queries[0]
    assert "where cs.id = %s" in queries[0]


# --- get_product: real ask from Al -- surface every column from every
# related table (not a curated subset) so a data-quality pass can see
# gaps by inspection. See service.get_product's docstring for the full
# reasoning (discovered_urls/bowlerdepot_matches/bowwwl_matches are newly
# exposed here; product_skus/product_images went from a hand-picked
# column list to `select *`).

def test_get_product_returns_none_for_missing_id():
    """Same not-found short-circuit convention as get_core -- the second
    (skus) query and everything after it never runs."""
    conn = _QueryCapturingConnection()

    result = service.get_product(conn, "does-not-exist")

    assert result is None
    queries = conn.cursor().queries
    assert len(queries) == 1
    assert "left join cores c on c.id = p.core_id" in queries[0]
    assert "left join brands b on b.id = p.brand_id" in queries[0]
    assert "left join manufacturers m on m.id = b.manufacturer_id" in queries[0]
    assert "where p.id = %s" in queries[0]


class _SequencedCursor:
    """Fakes a real cursor's fetchone()/fetchall()/description across a
    KNOWN, fixed sequence of queries -- unlike FakeCursor above (which
    matches on query text so call order doesn't matter), this exists
    specifically to test get_product's assembly logic: does each of its
    six sequential queries land in the right key of the final dict. Query
    text itself isn't inspected here (see test_get_product_returns_none_
    for_missing_id above for that, via _QueryCapturingConnection) -- this
    is a complementary test, not a replacement."""
    def __init__(self, results):
        self._results = list(results)
        self._current = None
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.queries.append(" ".join(query.split()))
        self._current = self._results.pop(0)

    @property
    def description(self):
        return [(col,) for col in self._current["columns"]]

    def fetchone(self):
        return self._current.get("one")

    def fetchall(self):
        return self._current.get("all", [])


class _SequencedConnection:
    def __init__(self, results):
        self._cursor = _SequencedCursor(results)

    def cursor(self):
        return self._cursor


def test_get_product_assembles_all_related_data():
    conn = _SequencedConnection([
        {  # main products+cores+brands+manufacturers row
            "columns": ["id", "name", "url", "core_id", "core_name", "core_type",
                        "brand_id", "brand_name", "manufacturer_name"],
            "one": ("prod-1", "Absolute", "https://storm.com/absolute", "core-1",
                    "Collision", "asymmetric", "brand-1", "Storm", "Storm Products"),
        },
        {  # product_skus, select *
            "columns": ["id", "product_id", "weight_lbs", "rg", "differential",
                        "mass_bias", "part_number", "source", "needs_review",
                        "created_at", "updated_at"],
            "all": [("sku-1", "prod-1", 15, "2.500", "0.050", None, None,
                     "html", False, "t0", "t0")],
        },
        {  # product_images, select *
            "columns": ["id", "product_id", "image_type", "weight_lbs_context",
                        "source_url", "stored_url", "created_at"],
            "all": [("img-1", "prod-1", "main", None, "https://cdn/x.jpg", None, "t0")],
        },
        {  # discovered_urls, matched by url -- found this time
            "columns": ["id", "brand_id", "url", "status_path", "sitemap_lastmod",
                        "first_seen_at", "last_seen_at", "last_scraped_at",
                        "scrape_status", "created_at"],
            "one": ("du-1", "brand-1", "https://storm.com/absolute", "current",
                    "t0", "t0", "t0", "t0", "scraped", "t0"),
        },
        {  # bowlerdepot_products
            "columns": ["id", "product_id", "bigcommerce_product_id", "bigcommerce_sku",
                        "match_status", "last_synced_at", "created_at"],
            "all": [],
        },
        {  # bowwwl_products
            "columns": ["id", "product_id", "bowwwl_url", "match_status",
                        "last_checked_at", "created_at"],
            "all": [],
        },
        {  # 034_product_article_generation_status.sql -- get_product's
           # trailing get_article_generation_status(conn, product_id) call,
           # reusing this same fake cursor for its own query. "one": None
           # here is the normal "nothing in flight" case.
            "columns": ["started_at", "mode"],
            "one": None,
        },
    ])

    result = service.get_product(conn, "prod-1")

    assert result["name"] == "Absolute"
    assert result["brand_name"] == "Storm"
    assert result["manufacturer_name"] == "Storm Products"
    assert result["core_name"] == "Collision"
    assert len(result["skus"]) == 1
    assert result["skus"][0]["rg"] == "2.500"
    assert result["skus"][0]["id"] == "sku-1"  # id is present now -- select * , not a curated list
    assert len(result["images"]) == 1
    assert result["images"][0]["id"] == "img-1"
    assert result["discovered_url"]["scrape_status"] == "scraped"
    assert result["bowlerdepot_matches"] == []
    assert result["bowwwl_matches"] == []


def test_get_product_discovered_url_is_none_when_never_crawled():
    """A product inserted by hand rather than through the normal sitemap/
    collection crawl (e.g. the Hammerhead product from an earlier
    session's manual Lambda invoke) has no discovered_urls row at all --
    this must come back as None, not KeyError or a missing key."""
    conn = _SequencedConnection([
        {"columns": ["id", "name", "url"], "one": ("prod-1", "Hammerhead", "https://hammerbowling.com/products/hammerhead")},
        {"columns": ["id"], "all": []},
        {"columns": ["id"], "all": []},
        {"columns": ["id"], "one": None},
        {"columns": ["id"], "all": []},
        {"columns": ["id"], "all": []},
        {"columns": ["started_at", "mode"], "one": None},
    ])

    result = service.get_product(conn, "prod-1")

    assert result["discovered_url"] is None


# --- Product image curation (migration 010): display_order/is_thumbnail/
# is_visible -- Al, looking ahead to a customer-facing site: "once we
# actually have a customer facing site we will want to order the images,
# set a thumbnail image and control visibility." See service.
# update_product_image/reorder_product_images docstrings for the full
# reasoning.

def _fake_db_with_product_images():
    return {
        "product_images": {
            "img-1": {"id": "img-1", "product_id": "prod-1", "display_order": 0, "is_thumbnail": True, "is_visible": True},
            "img-2": {"id": "img-2", "product_id": "prod-1", "display_order": 1, "is_thumbnail": False, "is_visible": True},
            "img-3": {"id": "img-3", "product_id": "prod-1", "display_order": 2, "is_thumbnail": False, "is_visible": True},
            "img-other": {"id": "img-other", "product_id": "prod-2", "display_order": 0, "is_thumbnail": True, "is_visible": True},
        },
    }


def test_update_product_image_sets_visibility_only():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    result = service.update_product_image(conn, "prod-1", "img-2", is_visible=False)

    assert result == {"image_id": "img-2", "product_id": "prod-1", "is_visible": False}
    assert db["product_images"]["img-2"]["is_visible"] is False
    assert db["product_images"]["img-2"]["is_thumbnail"] is False  # untouched
    assert conn.committed is True


def test_update_product_image_setting_thumbnail_unsets_others_on_same_product():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    result = service.update_product_image(conn, "prod-1", "img-2", is_thumbnail=True)

    assert result == {"image_id": "img-2", "product_id": "prod-1", "is_thumbnail": True}
    assert db["product_images"]["img-1"]["is_thumbnail"] is False  # was the old thumbnail
    assert db["product_images"]["img-2"]["is_thumbnail"] is True
    assert db["product_images"]["img-3"]["is_thumbnail"] is False  # was already false, stays false


def test_update_product_image_setting_thumbnail_does_not_touch_other_products():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    service.update_product_image(conn, "prod-1", "img-2", is_thumbnail=True)

    assert db["product_images"]["img-other"]["is_thumbnail"] is True  # different product, untouched


def test_update_product_image_can_set_both_fields_in_one_call():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    result = service.update_product_image(conn, "prod-1", "img-2", is_visible=False, is_thumbnail=True)

    assert result == {"image_id": "img-2", "product_id": "prod-1", "is_visible": False, "is_thumbnail": True}
    assert db["product_images"]["img-2"]["is_visible"] is False
    assert db["product_images"]["img-2"]["is_thumbnail"] is True
    assert db["product_images"]["img-1"]["is_thumbnail"] is False


def test_update_product_image_missing_image_raises():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)
    try:
        service.update_product_image(conn, "prod-1", "does-not-exist", is_visible=False)
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_update_product_image_wrong_product_scoping_raises():
    """img-other belongs to prod-2, not prod-1 -- a caller passing a
    mismatched (product_id, image_id) pair must not be able to mutate a
    different product's image."""
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)
    try:
        service.update_product_image(conn, "prod-1", "img-other", is_visible=False)
        assert False, "expected LookupError"
    except LookupError:
        pass
    assert db["product_images"]["img-other"]["is_visible"] is True  # untouched


def test_update_product_image_no_fields_provided_still_validates_existence():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    result = service.update_product_image(conn, "prod-1", "img-2")

    assert result == {"image_id": "img-2", "product_id": "prod-1"}


def test_reorder_product_images_rewrites_display_order_by_position():
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    result = service.reorder_product_images(conn, "prod-1", ["img-3", "img-1", "img-2"])

    assert result == {"product_id": "prod-1", "image_ids": ["img-3", "img-1", "img-2"]}
    assert db["product_images"]["img-3"]["display_order"] == 0
    assert db["product_images"]["img-1"]["display_order"] == 1
    assert db["product_images"]["img-2"]["display_order"] == 2
    assert conn.committed is True


def test_reorder_product_images_ignores_ids_from_other_products():
    """A stray/mistyped id belonging to a different product must not have
    its display_order repointed by this product's reorder call."""
    db = _fake_db_with_product_images()
    conn = FakeConnection(db)

    service.reorder_product_images(conn, "prod-1", ["img-2", "img-other", "img-1"])

    assert db["product_images"]["img-other"]["display_order"] == 0  # untouched, still its original value
    assert db["product_images"]["img-2"]["display_order"] == 0
    assert db["product_images"]["img-1"]["display_order"] == 2


# --- Plotter position (migrations 011/012): oil_rating/motion_rating plus
# oil_motion_source ('chart' | 'estimated' | 'manual'). See service.
# set_plotter_position's docstring -- source defaults to 'manual' (an
# admin's correction), scripts/backfill_plotter_chart_positions.py passes
# 'chart' explicitly.

def test_set_plotter_position_writes_both_fields():
    db = {"products": {"prod-1": {"id": "prod-1"}}}
    conn = FakeConnection(db)

    result = service.set_plotter_position(conn, "prod-1", 6, 18)

    assert db["products"]["prod-1"]["oil_rating"] == 6
    assert db["products"]["prod-1"]["motion_rating"] == 18
    assert db["products"]["prod-1"]["oil_motion_source"] == "manual"  # default, no source given
    assert result == {"product_id": "prod-1", "oil_rating": 6, "motion_rating": 18, "oil_motion_source": "manual"}
    assert conn.committed


def test_set_plotter_position_writes_given_source():
    """scripts/backfill_plotter_chart_positions.py's real call shape --
    passes source='chart' explicitly rather than taking the 'manual'
    default."""
    db = {"products": {"prod-1": {"id": "prod-1"}}}
    conn = FakeConnection(db)

    result = service.set_plotter_position(conn, "prod-1", 6, 18, source="chart")

    assert db["products"]["prod-1"]["oil_motion_source"] == "chart"
    assert result["oil_motion_source"] == "chart"


def test_set_plotter_position_missing_product_raises():
    db = {"products": {}}
    conn = FakeConnection(db)

    try:
        service.set_plotter_position(conn, "no-such-id", 6, 18)
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- estimate_oil_motion / _reference_sku: duplicated from public_api/
# service.py, must behave identically -- spot checks, not the full
# exhaustive sweep (that already lives in test_public_api_service.py).

def test_reference_sku_prefers_15lb():
    skus = [
        {"weight_lbs": 14, "differential": 0.01},
        {"weight_lbs": 15, "differential": 0.05},
        {"weight_lbs": 16, "differential": 0.09},
    ]
    assert service._reference_sku(skus)["weight_lbs"] == 15


# --- backfill_estimated_plotter_positions: the "once" half of Al's ask
# ("back fill the values once in the DB and then estimate on scrape if
# not set") -- covers every product that predates the scrapers' own
# estimate-on-scrape hook.

def test_backfill_estimated_plotter_positions_fills_missing_only():
    db = {
        "products": {
            "prod-1": {
                "id": "prod-1", "core_type": "asymmetric", "coverstock_type": "solid",
                "coverstock_material": "reactive_resin", "has_particle": False,
            },
            "prod-2": {
                "id": "prod-2", "oil_rating": 6, "motion_rating": 18, "oil_motion_source": "chart",
                "core_type": "symmetric", "coverstock_type": "pearl", "coverstock_material": "urethane",
                "has_particle": False,
            },
        },
        "product_skus_plotter": [
            {"product_id": "prod-1", "weight_lbs": 15, "differential": 0.055},
        ],
    }
    conn = FakeConnection(db)

    result = service.backfill_estimated_plotter_positions(conn)

    assert result == {"products_missing_position": 1, "products_updated": 1}
    assert db["products"]["prod-1"]["oil_rating"] is not None
    assert db["products"]["prod-1"]["oil_motion_source"] == "estimated"
    # prod-2 already had a chart position -- untouched.
    assert db["products"]["prod-2"]["oil_rating"] == 6
    assert db["products"]["prod-2"]["oil_motion_source"] == "chart"
    assert conn.committed


def test_backfill_estimated_plotter_positions_handles_no_usable_skus():
    """A product with no differential data anywhere still gets a real
    (rounder, less-informed) estimate -- estimate_oil_motion always
    returns a usable position, never skips a product for lack of SKU
    data."""
    db = {
        "products": {
            "prod-1": {"id": "prod-1", "core_type": None, "coverstock_type": None, "coverstock_material": None, "has_particle": False},
        },
        "product_skus_plotter": [],
    }
    conn = FakeConnection(db)

    result = service.backfill_estimated_plotter_positions(conn)

    assert result["products_updated"] == 1
    assert db["products"]["prod-1"]["oil_rating"] is not None
    assert db["products"]["prod-1"]["motion_rating"] is not None


def test_backfill_estimated_plotter_positions_no_op_when_nothing_missing():
    db = {
        "products": {
            "prod-1": {"id": "prod-1", "oil_rating": 6, "motion_rating": 18, "oil_motion_source": "manual"},
        },
        "product_skus_plotter": [],
    }
    conn = FakeConnection(db)

    result = service.backfill_estimated_plotter_positions(conn)

    assert result == {"products_missing_position": 0, "products_updated": 0}


# --- reestimate_plotter_positions: the "go fix everything the OLD formula
# already got wrong" pass -- Al: "i feel like it is way off for most
# balls". Unlike backfill_estimated_plotter_positions above, this
# OVERWRITES existing oil_motion_source='estimated' rows rather than only
# filling nulls.

def test_reestimate_plotter_positions_handles_no_usable_skus():
    db = {
        "products": {
            "prod-1": {
                "id": "prod-1", "oil_rating": 9, "motion_rating": 9, "oil_motion_source": "estimated",
                "core_type": None, "coverstock_type": None, "coverstock_material": None, "has_particle": False,
            },
        },
        "product_skus_plotter": [],
    }
    conn = FakeConnection(db)

    result = service.reestimate_plotter_positions(conn)

    assert result["products_updated"] == 1
    assert db["products"]["prod-1"]["oil_rating"] is not None
    assert db["products"]["prod-1"]["motion_rating"] is not None


# ---------------------------------------------------------------------
# Price tracking (migration 014/015) -- Al: "id like to start a price
# tracker... configurable to have site setup so that it will pull the
# current price from a number of sites... store this in a way that
# would allow for charting that price over time."
#
# DESIGN CORRECTION mid-build: "site setup" means choosing which real
# retailers to track, with each product's URL found AUTOMATICALLY by
# price_checker's discovery job (mirroring video_discovery's YouTube
# search) -- and after weighing auto-track-immediately against a
# pending-review gate, Al settled on "the reccomended path is best":
# mirror product_videos' pending/approved/rejected review workflow
# exactly, including undo/restore. See service.py's own "Price tracking"
# section header comment for the full design summary.
#
# list_price_sites/list_product_price_sources/list_price_sources/
# get_price_history are read-only joins with no branching logic to speak
# of -- exercised via _QueryCapturingConnection (SQL-shape assertions),
# same convention list_cores/list_coverstocks already use, rather than
# fully modeled in FakeCursor. approve_price_source/reject_price_source/
# restore_price_source are exercised the same way approve/reject/
# restore_video_candidate are above (status-transition assertions
# against FakeCursor/FakeConnection). Everything else that mutates
# (create/update/delete, the four queue_price_*/queue_price_discovery*
# Lambda triggers) is exercised against FakeCursor/FakeConnection or
# _FakeLambdaClient like the rest of this file.
# ---------------------------------------------------------------------

def test_list_price_sites_orders_by_name():
    conn = _QueryCapturingConnection()
    service.list_price_sites(conn)
    query = conn.cursor().queries[0]
    assert "from price_sites" in query
    assert "order by name asc" in query


def test_list_product_price_sources_joins_price_sites_and_computes_latest_price():
    conn = _QueryCapturingConnection()
    service.list_product_price_sources(conn, "prod-1")
    query = conn.cursor().queries[0]
    assert "from product_price_sources pps" in query
    assert "join price_sites ps on ps.id = pps.price_site_id" in query
    assert "where pps.product_id = %s" in query
    # status=None (the default, unlike GET /price-sources' catalog-wide
    # default of "pending") returns every status -- see this function's
    # own docstring, mirroring list_video_candidates' status=None case.
    assert "pps.status = %s" not in query
    # The "latest price" convenience fields (see service.
    # list_product_price_sources' docstring) are live-computed via a
    # correlated subquery, not a stored column.
    assert "from product_price_history h" in query
    assert "order by h.checked_at desc limit 1" in query


def test_list_product_price_sources_status_filter_when_given():
    conn = _QueryCapturingConnection()
    service.list_product_price_sources(conn, "prod-1", status="pending")
    query = conn.cursor().queries[0]
    assert "pps.status = %s" in query


def test_list_product_price_sources_includes_fetch_method_and_cost_stock():
    # 016_price_tracking_bigcommerce.sql -- ps.fetch_method plus two more
    # correlated subqueries (latest_cost_price/latest_in_stock), same
    # pattern as the existing latest_price/latest_checked_at/latest_error
    # subqueries this function already had.
    conn = _QueryCapturingConnection()
    service.list_product_price_sources(conn, "prod-1")
    query = conn.cursor().queries[0]
    assert "ps.fetch_method" in query
    assert "h.cost_price" in query
    assert "h.in_stock" in query


def test_list_product_price_sources_includes_base_url():
    # Al: "the href in the admin ui on the price sources page is relative
    # so it is broken... it needs to be fully qualified for the site it
    # is for" -- ps.base_url lets the admin-site resolve a relative
    # product_url defensively at render time.
    conn = _QueryCapturingConnection()
    service.list_product_price_sources(conn, "prod-1")
    query = conn.cursor().queries[0]
    assert "ps.base_url" in query


def test_list_price_sources_includes_base_url():
    conn = _QueryCapturingConnection()
    service.list_price_sources(conn)
    query = conn.cursor().queries[0]
    assert "ps.base_url" in query


def test_list_price_sources_defaults_to_pending_and_orders_by_confidence():
    conn = _QueryCapturingConnection()
    service.list_price_sources(conn)
    query = conn.cursor().queries[0]
    assert "from product_price_sources pps" in query
    assert "join products p on p.id = pps.product_id" in query
    assert "join brands b on b.id = p.brand_id" in query
    assert "join price_sites ps on ps.id = pps.price_site_id" in query
    assert "pps.status = %s" in query
    assert "order by pps.match_confidence asc, pps.created_at asc, pps.id asc limit %s offset %s" in query


def test_list_price_sources_status_all_omits_filter():
    conn = _QueryCapturingConnection()
    service.list_price_sources(conn, status=None)
    query = conn.cursor().queries[0]
    assert "pps.status = %s" not in query


def test_get_price_history_scopes_by_product_id_and_days_window():
    conn = _QueryCapturingConnection()
    service.get_price_history(conn, "prod-1", days=30)
    queries = conn.cursor().queries
    assert len(queries) == 2  # sources query, then history query
    assert "where pps.product_id = %s and pps.status = 'approved'" in queries[0]
    assert "where pps.product_id = %s" in queries[1]
    assert "h.checked_at >= now() - (%s || ' days')::interval" in queries[1]


def test_get_price_history_selects_cost_price_and_in_stock():
    # 016_price_tracking_bigcommerce.sql -- both ride along in the same
    # history query, null for a scrape-sourced row, real values for a
    # BowlerDepot/'api' one.
    conn = _QueryCapturingConnection()
    service.get_price_history(conn, "prod-1", days=30)
    history_query = conn.cursor().queries[1]
    assert "h.cost_price" in history_query
    assert "h.in_stock" in history_query


# --- get_sku_stock_history: 017_price_tracking_sku_stock.sql read side.
# Al: "for the instock i was refering to actual number of each sku
# instock." Same two-query shape as get_price_history above. ---

def test_get_sku_stock_history_scopes_by_product_id_and_days_window():
    conn = _QueryCapturingConnection()
    service.get_sku_stock_history(conn, "prod-1", days=30)
    queries = conn.cursor().queries
    assert len(queries) == 2  # skus query, then history query
    assert "from product_skus" in queries[0]
    assert "where product_id = %s" in queries[0]
    assert "from product_sku_stock_history h" in queries[1]
    assert "join product_skus sk on sk.id = h.product_sku_id" in queries[1]
    assert "where sk.product_id = %s" in queries[1]
    assert "h.checked_at >= now() - (%s || ' days')::interval" in queries[1]


def test_get_sku_stock_history_selects_quantity_and_checked_at():
    conn = _QueryCapturingConnection()
    service.get_sku_stock_history(conn, "prod-1", days=30)
    history_query = conn.cursor().queries[1]
    assert "h.quantity" in history_query
    assert "h.checked_at" in history_query
    assert "h.price_source_id" in history_query


def _fake_db_with_price_site():
    return {
        "price_sites": {
            "site-1": {
                "id": "site-1", "name": "BowlerDepot",
                "search_url_template": "https://bowlerdepot.com/search?q={query}",
                "result_link_selector": ".product-link",
                "default_css_selector": ".price", "notes": None, "is_active": True,
            },
        },
    }


def test_create_price_site_inserts_row():
    db = {"price_sites": {}}
    conn = FakeConnection(db)

    result = service.create_price_site(
        conn, "BowlerDepot", "https://bowlerdepot.com/search?q={query}", ".product-link",
        ".price-item--sale", notes="BigCommerce store",
    )

    assert result["name"] == "BowlerDepot"
    new_id = result["id"]
    assert db["price_sites"][new_id]["search_url_template"] == "https://bowlerdepot.com/search?q={query}"
    assert db["price_sites"][new_id]["result_link_selector"] == ".product-link"
    assert db["price_sites"][new_id]["default_css_selector"] == ".price-item--sale"
    assert db["price_sites"][new_id]["notes"] == "BigCommerce store"
    assert conn.committed is True


def test_update_price_site_partial_update_only_touches_given_fields():
    db = _fake_db_with_price_site()
    conn = FakeConnection(db)

    service.update_price_site(conn, "site-1", default_css_selector=".new-price")

    assert db["price_sites"]["site-1"]["default_css_selector"] == ".new-price"
    assert db["price_sites"]["site-1"]["name"] == "BowlerDepot"  # untouched


def test_update_price_site_can_update_search_config():
    db = _fake_db_with_price_site()
    conn = FakeConnection(db)

    service.update_price_site(conn, "site-1", result_link_selector=".item-link")

    assert db["price_sites"]["site-1"]["result_link_selector"] == ".item-link"
    assert db["price_sites"]["site-1"]["search_url_template"] == "https://bowlerdepot.com/search?q={query}"  # untouched


def test_update_price_site_can_deactivate():
    db = _fake_db_with_price_site()
    conn = FakeConnection(db)

    service.update_price_site(conn, "site-1", is_active=False)

    assert db["price_sites"]["site-1"]["is_active"] is False


# --- 016_price_tracking_bigcommerce.sql: fetch_method/api_provider/
# base_url on price_sites, for the BowlerDepot/BigCommerce 'api' source
# type alongside the original 'scrape' design.

def test_create_price_site_defaults_fetch_method_to_scrape():
    db = {"price_sites": {}}
    conn = FakeConnection(db)

    result = service.create_price_site(
        conn, "BowlingBall.com", "https://bowlingball.com/search?q={query}", ".product-link", ".price",
    )

    assert result["fetch_method"] == "scrape"
    new_id = result["id"]
    assert db["price_sites"][new_id]["fetch_method"] == "scrape"
    assert db["price_sites"][new_id]["api_provider"] is None


def test_create_price_site_api_fetch_method_with_no_scrape_fields():
    db = {"price_sites": {}}
    conn = FakeConnection(db)

    result = service.create_price_site(
        conn, "BowlerDepot", fetch_method="api", api_provider="bigcommerce",
        base_url="https://www.bowlerdepot.com",
    )

    assert result["fetch_method"] == "api"
    assert result["api_provider"] == "bigcommerce"
    assert result["search_url_template"] is None
    new_id = result["id"]
    assert db["price_sites"][new_id]["api_provider"] == "bigcommerce"
    assert db["price_sites"][new_id]["base_url"] == "https://www.bowlerdepot.com"


def test_update_price_site_can_set_fetch_method_and_api_fields():
    db = _fake_db_with_price_site()
    conn = FakeConnection(db)

    service.update_price_site(conn, "site-1", fetch_method="api", api_provider="bigcommerce",
                               base_url="https://www.bowlerdepot.com")

    assert db["price_sites"]["site-1"]["fetch_method"] == "api"
    assert db["price_sites"]["site-1"]["api_provider"] == "bigcommerce"
    assert db["price_sites"]["site-1"]["base_url"] == "https://www.bowlerdepot.com"
    # Untouched -- not part of this partial update.
    assert db["price_sites"]["site-1"]["name"] == "BowlerDepot"


def test_update_price_site_missing_raises():
    db = {"price_sites": {}}
    conn = FakeConnection(db)
    try:
        service.update_price_site(conn, "no-such-site", name="X")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_delete_price_site_removes_row():
    db = _fake_db_with_price_site()
    conn = FakeConnection(db)

    result = service.delete_price_site(conn, "site-1")

    assert result == {"deleted": True, "id": "site-1"}
    assert "site-1" not in db["price_sites"]


def test_delete_price_site_missing_raises():
    db = {"price_sites": {}}
    conn = FakeConnection(db)
    try:
        service.delete_price_site(conn, "no-such-site")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- 021_blocked_video_channels.sql: competitor-channel filter feeding
# bowlerdepot_video_sync (Al: "some of these videos are from our
# competitors and we should avoid putting those on there"). Same
# list/create-with-dedupe/delete-by-id shape as price_sites above.

def test_list_blocked_channels_returns_all_most_recent_first():
    db = {"blocked_video_channels": {
        "b1": {"id": "b1", "channel_title": "Bowling.com", "note": None, "created_at": "2026-01-01"},
        "b2": {"id": "b2", "channel_title": "BowlingBall.com", "note": "competitor retailer", "created_at": "2026-02-01"},
    }}
    conn = FakeConnection(db)

    result = service.list_blocked_channels(conn)

    assert [r["id"] for r in result] == ["b2", "b1"]
    assert result[0] == {"id": "b2", "channel_title": "BowlingBall.com", "note": "competitor retailer", "created_at": "2026-02-01"}


def test_record_transcript_fetcher_run_inserts_row():
    """032_transcript_fetcher_runs.sql, backs POST /admin/transcript-
    fetcher-heartbeat -- see the function's own docstring for the real
    ask this answers (Al couldn't remember how often the Pi cron runs)."""
    db = {"transcript_fetcher_runs": {}}
    conn = FakeConnection(db)

    result = service.record_transcript_fetcher_run(conn, "browser", 4, 3, 1, 0)

    assert result["fetcher_name"] == "browser"
    assert result["total"] == 4
    assert result["got_transcript"] == 3
    assert result["no_captions"] == 1
    assert result["errors"] == 0
    new_id = result["id"]
    assert db["transcript_fetcher_runs"][new_id]["fetcher_name"] == "browser"
    assert conn.committed is True


def test_record_transcript_fetcher_run_accepts_zero_total():
    """0 is a normal, healthy result (empty backlog), not something to
    reject or special-case -- see 032's own column comment."""
    db = {"transcript_fetcher_runs": {}}
    conn = FakeConnection(db)

    result = service.record_transcript_fetcher_run(conn, "plain", 0, 0, 0, 0)

    assert result["total"] == 0
    assert len(db["transcript_fetcher_runs"]) == 1


def test_create_blocked_channel_inserts_row():
    db = {"blocked_video_channels": {}}
    conn = FakeConnection(db)

    result = service.create_blocked_channel(conn, "Bowling.com", note="competitor retailer")

    assert result["channel_title"] == "Bowling.com"
    assert result["note"] == "competitor retailer"
    new_id = result["id"]
    assert db["blocked_video_channels"][new_id]["channel_title"] == "Bowling.com"
    assert conn.committed is True


def test_create_blocked_channel_dedupes_case_insensitively():
    """Re-blocking an already-blocked channel (even with different
    casing) is a harmless no-op that returns the EXISTING row, not a
    second row or an error -- mirrors the case-insensitive unique index
    021_blocked_video_channels.sql adds."""
    db = {"blocked_video_channels": {
        "b1": {"id": "b1", "channel_title": "Bowling.com", "note": None, "created_at": "2026-01-01"},
    }}
    conn = FakeConnection(db)

    result = service.create_blocked_channel(conn, "BOWLING.COM", note="second attempt")

    assert result["id"] == "b1"
    assert len(db["blocked_video_channels"]) == 1
    # The original row's note is untouched -- create_blocked_channel's
    # ON CONFLICT DO NOTHING means the second call's note is simply
    # dropped, not merged.
    assert db["blocked_video_channels"]["b1"]["note"] is None


def test_delete_blocked_channel_removes_row():
    db = {"blocked_video_channels": {
        "b1": {"id": "b1", "channel_title": "Bowling.com", "note": None, "created_at": "2026-01-01"},
    }}
    conn = FakeConnection(db)

    result = service.delete_blocked_channel(conn, "b1")

    assert result == {"deleted": True, "id": "b1"}
    assert "b1" not in db["blocked_video_channels"]


def test_delete_blocked_channel_missing_raises():
    db = {"blocked_video_channels": {}}
    conn = FakeConnection(db)
    try:
        service.delete_blocked_channel(conn, "no-such-channel")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- 027_manual_seed_urls.sql: orphan-page catch (real Storm Equinox
# incident, 2026-09-04) -- list/create/delete_manual_seed_url ---

def test_list_manual_seed_urls_returns_all_most_recent_first_with_brand_name():
    db = {"manual_seed_urls": {
        "s1": {
            "id": "s1", "brand_id": "brand-storm", "brand_name": "Storm",
            "url": "https://www.stormbowling.com/storm-equinox-bowling-ball",
            "note": "orphaned on-site, superseded by Equinox Hybrid/Solid variants",
            "created_at": "2026-09-04",
        },
        "s2": {
            "id": "s2", "brand_id": "brand-rg", "brand_name": "Roto Grip",
            "url": "https://www.stormbowling.com/roto-grip-something-orphaned-bowling-ball",
            "note": None, "created_at": "2026-01-01",
        },
    }}
    conn = FakeConnection(db)

    result = service.list_manual_seed_urls(conn)

    assert [r["id"] for r in result] == ["s1", "s2"]
    assert result[0]["brand_name"] == "Storm"
    assert result[0]["url"] == "https://www.stormbowling.com/storm-equinox-bowling-ball"


def test_create_manual_seed_url_inserts_row():
    db = {"manual_seed_urls": {}}
    conn = FakeConnection(db)

    result = service.create_manual_seed_url(
        conn, "brand-storm", "https://www.stormbowling.com/storm-equinox-bowling-ball",
        note="orphaned on-site",
    )

    assert result["url"] == "https://www.stormbowling.com/storm-equinox-bowling-ball"
    assert result["brand_id"] == "brand-storm"
    assert result["note"] == "orphaned on-site"
    new_id = result["id"]
    assert db["manual_seed_urls"][new_id]["url"] == "https://www.stormbowling.com/storm-equinox-bowling-ball"
    assert conn.committed is True


def test_create_manual_seed_url_dedupes_by_exact_url():
    """Re-seeding an already-seeded URL is a harmless no-op that returns
    the EXISTING row -- mirrors the plain (not case-insensitive) unique
    constraint 027_manual_seed_urls.sql adds on url."""
    db = {"manual_seed_urls": {
        "s1": {
            "id": "s1", "brand_id": "brand-storm",
            "url": "https://www.stormbowling.com/storm-equinox-bowling-ball",
            "note": None, "created_at": "2026-09-04",
        },
    }}
    conn = FakeConnection(db)

    result = service.create_manual_seed_url(
        conn, "brand-storm", "https://www.stormbowling.com/storm-equinox-bowling-ball",
        note="second attempt",
    )

    assert result["id"] == "s1"
    assert len(db["manual_seed_urls"]) == 1
    # ON CONFLICT DO NOTHING means the second call's note is simply
    # dropped, not merged -- same as create_blocked_channel's own conflict path.
    assert db["manual_seed_urls"]["s1"]["note"] is None


def test_delete_manual_seed_url_removes_row():
    db = {"manual_seed_urls": {
        "s1": {"id": "s1", "brand_id": "brand-storm", "url": "https://www.stormbowling.com/storm-equinox-bowling-ball", "note": None, "created_at": "2026-09-04"},
    }}
    conn = FakeConnection(db)

    result = service.delete_manual_seed_url(conn, "s1")

    assert result == {"deleted": True, "id": "s1"}
    assert "s1" not in db["manual_seed_urls"]


def test_delete_manual_seed_url_missing_raises():
    db = {"manual_seed_urls": {}}
    conn = FakeConnection(db)
    try:
        service.delete_manual_seed_url(conn, "no-such-seed")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- 022_product_articles.sql: ball-review article review workflow --
# Al: "this could be the backend that pulls together all the creative and
# content for the frontend." Same list/get/approve/reject shape as
# video-candidates and price-sources above (list_articles/get_article/
# approve_article/reject_article mirror list_price_sources/get_video_
# candidate/approve_price_source/reject_price_source almost exactly --
# see those functions' own docstrings in service.py).

def _fake_article_row(**overrides):
    row = {
        "id": "art-1", "product_id": "prod-1", "product_name": "Equinox Solid", "brand_name": "Storm",
        "status": "pending", "title": "The Storm Equinox Solid: A Heavy-Oil Workhorse",
        "hook": "Picture this...", "performance_summary": "Strong midlane read.",
        "who_should_buy": ["Heavy oil bowlers"], "who_should_skip": ["Light oil bowlers"],
        "pros": ["Strong backend"], "cons": ["Not for light oil"], "buying_tips": "Drill for control.",
        "verdict": "A solid heavy-oil piece.", "faq": [{"question": "Q", "answer": "A"}],
        "comparison_table": [], "sibling_product_ids": [], "source_video_ids": ["vid-1"],
        "generated_at": "2026-08-01", "reviewed_at": None, "resolved_by": None,
        "created_at": "2026-08-01",
        # 033_product_articles_first_published_at.sql -- default to "never
        # approved yet" so existing tests that don't care about the
        # published/updated-date distinction don't need to know this
        # column exists.
        "first_published_at": None,
        # 023_product_article_images.sql -- default to "not generated yet"
        # (all null) so existing tests that don't care about images don't
        # need to know these columns exist at all.
        "action_shot_image_key": None, "action_shot_image_url": None,
        "product_shot_image_key": None, "product_shot_image_url": None,
        "images_generated_at": None,
        # 028_product_articles_bigcommerce_sync.sql -- default to "not
        # opted in, never synced" so existing tests that don't care about
        # BigCommerce sync don't need to know these columns exist.
        "sync_to_bigcommerce": False, "bigcommerce_post_id": None, "bowlerdepot_synced_at": None,
        # 036_product_articles_slug.sql -- default to "no slug yet" so
        # existing tests that don't care about slugs don't need to know
        # this column exists.
        "slug": None,
    }
    row.update(overrides)
    return row


def test_list_articles_filters_by_status_and_orders_most_recent_first():
    db = {"product_articles": {
        "art-1": _fake_article_row(id="art-1", status="pending", created_at="2026-08-01"),
        "art-2": _fake_article_row(id="art-2", status="approved", created_at="2026-08-02"),
        "art-3": _fake_article_row(id="art-3", status="pending", created_at="2026-08-03"),
    }}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status="pending")

    assert [r["id"] for r in result] == ["art-3", "art-1"]  # most recent first, approved excluded


def test_list_articles_status_none_returns_every_status():
    db = {"product_articles": {
        "art-1": _fake_article_row(id="art-1", status="pending"),
        "art-2": _fake_article_row(id="art-2", status="rejected"),
    }}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status=None)

    assert {r["id"] for r in result} == {"art-1", "art-2"}


def test_list_articles_product_id_filter():
    db = {"product_articles": {
        "art-1": _fake_article_row(id="art-1", product_id="prod-1"),
        "art-2": _fake_article_row(id="art-2", product_id="prod-2"),
    }}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status=None, product_id="prod-2")

    assert [r["id"] for r in result] == ["art-2"]


def test_get_article_returns_full_detail():
    db = {"product_articles": {"art-1": _fake_article_row()}}
    conn = FakeConnection(db)

    result = service.get_article(conn, "art-1")

    assert result["title"] == "The Storm Equinox Solid: A Heavy-Oil Workhorse"
    assert result["faq"] == [{"question": "Q", "answer": "A"}]
    assert result["product_name"] == "Equinox Solid"
    assert result["brand_name"] == "Storm"


def test_get_article_returns_none_for_missing_id():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    assert service.get_article(conn, "does-not-exist") is None


def test_list_articles_includes_image_fields():
    """023_product_article_images.sql -- list_articles' select was
    extended to include both image URLs plus images_generated_at so the
    admin-site Articles tab can show a thumbnail/badge without opening
    each row (see that tab's own renderArticles change)."""
    db = {"product_articles": {
        "art-1": _fake_article_row(
            id="art-1",
            action_shot_image_url="https://bucket.s3.amazonaws.com/article-images/prod-1/action_shot.png",
            product_shot_image_url="https://bucket.s3.amazonaws.com/article-images/prod-1/product_shot.png",
            images_generated_at="2026-08-01",
        ),
    }}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status="pending")

    assert result[0]["action_shot_image_url"] == "https://bucket.s3.amazonaws.com/article-images/prod-1/action_shot.png"
    assert result[0]["product_shot_image_url"] == "https://bucket.s3.amazonaws.com/article-images/prod-1/product_shot.png"
    assert result[0]["images_generated_at"] == "2026-08-01"


def test_get_article_includes_all_image_columns():
    """get_article's own `select pa.*` picks up whatever columns exist on
    the row with no code change needed -- this just confirms the fake's
    default row (and therefore the real migration 023 columns) actually
    round-trip through, including the null case."""
    db = {"product_articles": {"art-1": _fake_article_row(
        action_shot_image_key="article-images/prod-1/action_shot.png",
        action_shot_image_url="https://bucket.s3.amazonaws.com/article-images/prod-1/action_shot.png",
    )}}
    conn = FakeConnection(db)

    result = service.get_article(conn, "art-1")

    assert result["action_shot_image_key"] == "article-images/prod-1/action_shot.png"
    assert result["action_shot_image_url"] == "https://bucket.s3.amazonaws.com/article-images/prod-1/action_shot.png"
    # Neither image was generated for the product-shot variant in this row.
    assert result["product_shot_image_key"] is None
    assert result["product_shot_image_url"] is None


def test_approve_article_sets_status_and_resolved_by():
    db = {"product_articles": {"art-1": _fake_article_row(status="pending")}}
    conn = FakeConnection(db)

    result = service.approve_article(conn, "art-1", "al@bringyourbest.co")

    assert result == {"article_id": "art-1", "status": "approved", "slug": "storm-equinox-solid"}
    assert db["product_articles"]["art-1"]["status"] == "approved"
    assert db["product_articles"]["art-1"]["resolved_by"] == "al@bringyourbest.co"
    assert conn.committed is True


# --- 036_product_articles_slug.sql -- Al: "can we make the slugs for the
# pages more human readable, does google still prefer that?" Brand + full
# product name format (his own explicit choice, qualifier words like
# Solid/Pearl/Hybrid deliberately kept in), set once on an article's
# first-ever approval and never touched again -- see approve_article's own
# docstring for the full reasoning (same coalesce-once posture as
# first_published_at, but needing a DB round-trip of its own).

def test_slugify_product_name_lowercases_and_hyphenates():
    assert service.slugify_product_name("Storm", "Phaze II Pearl") == "storm-phaze-ii-pearl"


def test_slugify_product_name_collapses_non_alphanumeric_runs():
    # An apostrophe (or any other punctuation) collapses into the
    # surrounding hyphen run same as any other non-alphanumeric character --
    # no special-casing needed.
    assert service.slugify_product_name("900 Global", "Freeze!") == "900-global-freeze"


def test_generate_unique_article_slug_no_collision_returns_base():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    assert service.generate_unique_article_slug(conn, "Storm", "Equinox Solid") == "storm-equinox-solid"


def test_generate_unique_article_slug_appends_suffix_on_collision():
    db = {"product_articles": {"art-existing": _fake_article_row(id="art-existing", slug="storm-equinox-solid")}}
    conn = FakeConnection(db)
    assert service.generate_unique_article_slug(conn, "Storm", "Equinox Solid") == "storm-equinox-solid-2"


def test_generate_unique_article_slug_keeps_incrementing_past_multiple_collisions():
    db = {"product_articles": {
        "art-1": _fake_article_row(id="art-1", slug="storm-equinox-solid"),
        "art-2": _fake_article_row(id="art-2", slug="storm-equinox-solid-2"),
    }}
    conn = FakeConnection(db)
    assert service.generate_unique_article_slug(conn, "Storm", "Equinox Solid") == "storm-equinox-solid-3"


def test_approve_article_generates_slug_on_first_approval():
    db = {"product_articles": {"art-1": _fake_article_row(status="pending", slug=None)}}
    conn = FakeConnection(db)

    service.approve_article(conn, "art-1", "al@bringyourbest.co")

    assert db["product_articles"]["art-1"]["slug"] == "storm-equinox-solid"


def test_approve_article_never_changes_existing_slug():
    """The regenerate+re-approve case -- same reasoning as first_published_
    at's own equivalent test: a second approval must never recompute or
    overwrite a slug an article already has, or it would orphan any
    external link/bookmark/search-index entry/301-redirect-mapping entry
    already pointing at the old one."""
    db = {"product_articles": {"art-1": _fake_article_row(status="pending", slug="storm-equinox-solid-original")}}
    conn = FakeConnection(db)

    service.approve_article(conn, "art-1", "al@bringyourbest.co")

    assert db["product_articles"]["art-1"]["slug"] == "storm-equinox-solid-original"


def test_backfill_article_slugs_fills_in_missing_slugs_on_approved_rows_only():
    db = {"product_articles": {
        "art-1": _fake_article_row(id="art-1", status="approved", slug=None, brand_name="Storm", product_name="Equinox Solid"),
        "art-2": _fake_article_row(id="art-2", status="pending", slug=None, brand_name="Storm", product_name="Phaze II Pearl"),
        "art-3": _fake_article_row(id="art-3", status="approved", slug="already-set", brand_name="Storm", product_name="Something Else"),
    }}
    conn = FakeConnection(db)

    result = service.backfill_article_slugs(conn)

    assert result == {"approved_articles_missing_slug": 1, "articles_updated": 1}
    assert db["product_articles"]["art-1"]["slug"] == "storm-equinox-solid"
    assert db["product_articles"]["art-2"]["slug"] is None  # not approved, untouched
    assert db["product_articles"]["art-3"]["slug"] == "already-set"  # already had one, untouched
    assert conn.committed is True


def test_backfill_article_slugs_no_missing_rows_is_a_no_op():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1", status="approved", slug="already-set")}}
    conn = FakeConnection(db)

    result = service.backfill_article_slugs(conn)

    assert result == {"approved_articles_missing_slug": 0, "articles_updated": 0}


# --- 033_product_articles_first_published_at.sql -- Al: "can we add
# published dates and last updated dates to the articles." reviewed_at
# alone couldn't answer this once an article had ever been regenerated
# and re-approved, since approve_article re-stamps it on EVERY approval.
# first_published_at fixes that: set via coalesce(first_published_at,
# now()), so only the article's FIRST-EVER approval writes it.

def test_approve_article_sets_first_published_at_on_first_approval():
    db = {"product_articles": {"art-1": _fake_article_row(status="pending", first_published_at=None)}}
    conn = FakeConnection(db)

    service.approve_article(conn, "art-1", "al@bringyourbest.co")

    assert db["product_articles"]["art-1"]["first_published_at"] is not None


def test_approve_article_never_overwrites_existing_first_published_at():
    """The regenerate+re-approve case this column exists to fix: an
    article that's already been published once, gets regenerated (which
    puts it back to 'pending' -- see product_article_generator/app.py),
    and is re-approved. reviewed_at moves forward (it's the "Updated"
    signal); first_published_at must NOT -- it's the honest "Published"
    date and this is exactly the scenario that used to silently corrupt
    it before this migration."""
    original_published_at = "2026-01-15T10:00:00"
    db = {"product_articles": {
        "art-1": _fake_article_row(status="pending", first_published_at=original_published_at),
    }}
    conn = FakeConnection(db)

    service.approve_article(conn, "art-1", "al@bringyourbest.co")

    assert db["product_articles"]["art-1"]["first_published_at"] == original_published_at


def test_approve_article_missing_raises():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    try:
        service.approve_article(conn, "does-not-exist", "al@bringyourbest.co")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_get_article_includes_first_published_at():
    """get_article's `select pa.*` picks up first_published_at with no
    code change needed -- confirms it round-trips, including the "never
    approved yet" null case."""
    db = {"product_articles": {"art-1": _fake_article_row(first_published_at="2026-01-15T10:00:00")}}
    conn = FakeConnection(db)

    result = service.get_article(conn, "art-1")

    assert result["first_published_at"] == "2026-01-15T10:00:00"


def test_approve_article_already_resolved_raises():
    """Same "fails closed on a bad state transition" guard as
    approve_price_source -- an already-approved/rejected row can't be
    silently re-stamped."""
    db = {"product_articles": {"art-1": _fake_article_row(status="approved")}}
    conn = FakeConnection(db)
    try:
        service.approve_article(conn, "art-1", "al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_reject_article_sets_status_and_resolved_by():
    db = {"product_articles": {"art-1": _fake_article_row(status="pending")}}
    conn = FakeConnection(db)

    result = service.reject_article(conn, "art-1", "al@bringyourbest.co", reason="FAQ was too generic")

    assert result == {"article_id": "art-1", "status": "rejected"}
    assert db["product_articles"]["art-1"]["status"] == "rejected"
    assert db["product_articles"]["art-1"]["resolved_by"] == "al@bringyourbest.co"


def test_reject_article_already_resolved_raises():
    db = {"product_articles": {"art-1": _fake_article_row(status="rejected")}}
    conn = FakeConnection(db)
    try:
        service.reject_article(conn, "art-1", "al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass


# --- set_article_bigcommerce_sync (PATCH /articles/{id}/bigcommerce-sync,
# 028_product_articles_bigcommerce_sync.sql) -- Al: "lets add a flag to
# each article that would sync them to bigcommerce if on." Mirrors
# set_product_published's own test shape (no status-gate tests needed --
# this toggle works on an article of any status, unlike approve/reject).

def test_list_articles_includes_bigcommerce_sync_fields():
    db = {"product_articles": {
        "art-1": _fake_article_row(
            sync_to_bigcommerce=True,
            bigcommerce_post_id="789",
            bowlerdepot_synced_at="2026-09-04",
        ),
    }}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status="pending")

    assert result[0]["sync_to_bigcommerce"] is True
    assert result[0]["bigcommerce_post_id"] == "789"
    assert result[0]["bowlerdepot_synced_at"] == "2026-09-04"



# --- 034_product_article_generation_status.sql -- Al: "images take
# forever to get generated... is there a way to show the status in the
# UI? is it in the queue how many ahead etc." No literal queue exists
# (queue_article_generation does a direct lambda:InvokeFunction); this
# table is a live "is a generation in flight right now" marker, upserted
# by queue_article_generation and cleared by product_article_generator's
# handler() in a try/finally.

def test_list_articles_includes_generation_status_fields():
    """list_articles' LEFT JOIN onto product_article_generation_status
    surfaces the live marker per-row so ArticlesPage can show a
    "Generating..." badge without a second round-trip per article."""
    db = {
        "product_articles": {"art-1": _fake_article_row(id="art-1", product_id="prod-1")},
        "product_article_generation_status": {"prod-1": {"started_at": "2026-09-11T18:00:00", "mode": "images"}},
    }
    conn = FakeConnection(db)

    result = service.list_articles(conn, status="pending")

    assert result[0]["generation_started_at"] == "2026-09-11T18:00:00"
    assert result[0]["generation_mode"] == "images"


def test_list_articles_generation_status_none_when_not_generating():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1", product_id="prod-1")}}
    conn = FakeConnection(db)

    result = service.list_articles(conn, status="pending")

    assert result[0]["generation_started_at"] is None
    assert result[0]["generation_mode"] is None


def test_get_article_generation_status_returns_generating_false_when_no_row():
    db = {"product_article_generation_status": {}}
    conn = FakeConnection(db)

    result = service.get_article_generation_status(conn, "prod-1")

    assert result == {"generating": False}


def test_get_article_generation_status_returns_generating_true_with_row():
    db = {"product_article_generation_status": {"prod-1": {"started_at": "2026-09-11T18:00:00", "mode": "both"}}}
    conn = FakeConnection(db)

    result = service.get_article_generation_status(conn, "prod-1")

    assert result == {"generating": True, "started_at": "2026-09-11T18:00:00", "mode": "both"}


def test_set_article_generation_status_upserts_row():
    db = {"product_article_generation_status": {}}
    conn = FakeConnection(db)

    service.set_article_generation_status(conn, "prod-1", "images")

    assert db["product_article_generation_status"]["prod-1"]["mode"] == "images"
    assert conn.committed is True


def test_set_article_generation_status_overwrites_existing_row():
    """Upsert, not insert -- a second regenerate call on a product that's
    already mid-generation (shouldn't normally happen since the UI
    disables the buttons, but the backend doesn't rely on that) replaces
    the row's mode/started_at rather than erroring on a duplicate key."""
    db = {"product_article_generation_status": {"prod-1": {"started_at": "old", "mode": "text"}}}
    conn = FakeConnection(db)

    service.set_article_generation_status(conn, "prod-1", "images")

    assert db["product_article_generation_status"]["prod-1"]["mode"] == "images"
    assert db["product_article_generation_status"]["prod-1"]["started_at"] != "old"


def test_clear_article_generation_status_deletes_row():
    db = {"product_article_generation_status": {"prod-1": {"started_at": "now", "mode": "images"}}}
    conn = FakeConnection(db)

    service.clear_article_generation_status(conn, "prod-1")

    assert "prod-1" not in db["product_article_generation_status"]
    assert conn.committed is True


def test_clear_article_generation_status_missing_row_is_a_no_op():
    db = {"product_article_generation_status": {}}
    conn = FakeConnection(db)

    service.clear_article_generation_status(conn, "prod-1")  # should not raise


def test_queue_article_generation_sets_status_before_invoking():
    """set_article_generation_status is called before the lambda:Invoke,
    not after -- see that function's own comment in service.py on why
    ordering barely matters for InvocationType="Event" but the try/except
    around the invoke call still needs the row to already exist so it has
    something to clean up if the invoke itself raises. Follows this
    file's own sys.modules["boto3"] patching convention (see
    test_queue_article_generation_invokes_function_with_singular_product_id
    above) since queue_article_generation does `import boto3` locally,
    not at module scope.
    """
    db = _fake_db_with_product()
    db["product_article_generation_status"] = {}
    conn = FakeConnection(db)

    class _FakeLambdaClientChecksOrdering:
        def invoke(self, **kwargs):
            # By the time invoke() is called, the status row must already
            # be set -- confirms set-before-invoke ordering.
            assert db["product_article_generation_status"]["prod-1"]["mode"] == "both"
            return {}

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return _FakeLambdaClientChecksOrdering()

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "fn-name"
    try:
        result = service.queue_article_generation(conn, "prod-1", mode="both")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert result["queued"] is True
    assert db["product_article_generation_status"]["prod-1"]["mode"] == "both"


def test_queue_article_generation_clears_status_if_invoke_raises():
    """A boto3/IAM/throttling failure on the invoke call itself (not a
    failure inside the generator Lambda, which this function never waits
    for) must not leave a stale "generating" row behind for a generation
    that never actually started."""
    db = _fake_db_with_product()
    db["product_article_generation_status"] = {}
    conn = FakeConnection(db)

    class _FailingLambdaClient:
        def invoke(self, **kwargs):
            raise RuntimeError("boto3 explosion")

    class _FakeBoto3:
        def client(self, name):
            return _FailingLambdaClient()

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "fn-name"
    try:
        try:
            service.queue_article_generation(conn, "prod-1", mode="both")
            assert False, "expected the invoke's RuntimeError to propagate"
        except RuntimeError:
            pass
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert "prod-1" not in db["product_article_generation_status"]


def test_get_article_includes_bigcommerce_sync_columns():
    """Same `select pa.*` round-trip guarantee as the image-column test
    above -- confirms migration 028's columns come through get_article
    with no code change needed there."""
    db = {"product_articles": {"art-1": _fake_article_row(sync_to_bigcommerce=True)}}
    conn = FakeConnection(db)

    result = service.get_article(conn, "art-1")

    assert result["sync_to_bigcommerce"] is True
    assert result["bigcommerce_post_id"] is None
    assert result["bowlerdepot_synced_at"] is None


def test_set_article_bigcommerce_sync_turns_flag_on():
    db = {"product_articles": {"art-1": _fake_article_row(sync_to_bigcommerce=False)}}
    conn = FakeConnection(db)

    result = service.set_article_bigcommerce_sync(conn, "art-1", True)

    assert result == {"article_id": "art-1", "sync_to_bigcommerce": True}
    assert db["product_articles"]["art-1"]["sync_to_bigcommerce"] is True
    assert conn.committed is True


def test_set_article_bigcommerce_sync_turns_flag_off():
    """Turning it off must NOT touch status, bigcommerce_post_id, or
    bowlerdepot_synced_at -- see the migration's own header comment for
    why a previously-synced post isn't implicitly taken down by this."""
    db = {"product_articles": {"art-1": _fake_article_row(
        status="approved", sync_to_bigcommerce=True,
        bigcommerce_post_id="789", bowlerdepot_synced_at="2026-09-04",
    )}}
    conn = FakeConnection(db)

    result = service.set_article_bigcommerce_sync(conn, "art-1", False)

    assert result == {"article_id": "art-1", "sync_to_bigcommerce": False}
    row = db["product_articles"]["art-1"]
    assert row["sync_to_bigcommerce"] is False
    assert row["status"] == "approved"
    assert row["bigcommerce_post_id"] == "789"
    assert row["bowlerdepot_synced_at"] == "2026-09-04"


def test_set_article_bigcommerce_sync_works_on_pending_article():
    """Unlike approve_article/reject_article, this toggle has no status
    gate at all -- an admin can opt a still-pending article in before it's
    even reviewed."""
    db = {"product_articles": {"art-1": _fake_article_row(status="pending", sync_to_bigcommerce=False)}}
    conn = FakeConnection(db)

    result = service.set_article_bigcommerce_sync(conn, "art-1", True)

    assert result == {"article_id": "art-1", "sync_to_bigcommerce": True}
    assert db["product_articles"]["art-1"]["status"] == "pending"


def test_set_article_bigcommerce_sync_missing_raises():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    try:
        service.set_article_bigcommerce_sync(conn, "does-not-exist", True)
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- queue_article_sync (POST /articles/{id}/sync-to-bigcommerce) -- Al
# flipped sync_to_bigcommerce on for a real article via curl, got a clean
# 200, and reported "i don't see it in bigcommerce": correct, since the
# flag alone does nothing but set a column. This on-demand trigger invokes
# BowlerdepotArticleSyncFunction directly instead of making Al wait for
# its hourly schedule. Same direct-lambda-invoke-no-queue shape as
# queue_article_generation immediately below, but scoped to an article_id
# (not a product_id) and with no status/flag gate of its own -- see
# service.queue_article_sync's own docstring.

def test_queue_article_sync_invokes_function_with_article_id():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1")}}
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["ARTICLE_SYNC_FUNCTION_NAME"] = "bowling-scraper-bowlerdepot-article-sync"
    try:
        result = service.queue_article_sync(conn, "art-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["ARTICLE_SYNC_FUNCTION_NAME"]

    assert result == {"queued": True, "article_id": "art-1"}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-bowlerdepot-article-sync"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"article_id": "art-1"}


def test_queue_article_sync_missing_article_raises():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    try:
        service.queue_article_sync(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_article_sync_missing_function_name_returns_not_queued():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1")}}
    conn = FakeConnection(db)
    os.environ.pop("ARTICLE_SYNC_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_article_sync(conn, "art-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "ARTICLE_SYNC_FUNCTION_NAME is not configured on this deployment"}


# --- queue_article_resync (POST /articles/{id}/resync-to-bigcommerce) --
# Added right after the WebDAV Digest-auth fix made thumbnail_path
# actually work: an article synced before that fix has no thumbnail, and
# queue_article_sync's own invokee-side query (list_articles_needing_
# sync) explicitly excludes anything already synced, so re-flagging does
# nothing. This invokes the SAME BowlerdepotArticleSyncFunction (same
# ARTICLE_SYNC_FUNCTION_NAME env var, no new IAM/template wiring needed)
# but with resync: true in the payload, which routes bowlerdepot_
# article_sync/app.py's handler to its update (PUT), not create (POST),
# branch -- see service.queue_article_resync's own docstring.

def test_queue_article_resync_invokes_function_with_resync_flag():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1")}}
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["ARTICLE_SYNC_FUNCTION_NAME"] = "bowling-scraper-bowlerdepot-article-sync"
    try:
        result = service.queue_article_resync(conn, "art-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["ARTICLE_SYNC_FUNCTION_NAME"]

    assert result == {"queued": True, "article_id": "art-1", "resync": True}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-bowlerdepot-article-sync"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"article_id": "art-1", "resync": True}


def test_queue_article_resync_missing_article_raises():
    db = {"product_articles": {}}
    conn = FakeConnection(db)
    try:
        service.queue_article_resync(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_article_resync_missing_function_name_returns_not_queued():
    db = {"product_articles": {"art-1": _fake_article_row(id="art-1")}}
    conn = FakeConnection(db)
    os.environ.pop("ARTICLE_SYNC_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_article_resync(conn, "art-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "ARTICLE_SYNC_FUNCTION_NAME is not configured on this deployment"}


# --- queue_article_generation (POST /products/{id}/generate-article) --
# Same direct-lambda-invoke-no-queue shape as queue_video_discovery above,
# but the payload key is `product_id` (singular), not `product_ids` -- see
# service.queue_article_generation's own docstring for why that distinction
# actually matters (product_article_generator's on-demand handler path
# checks event.get("product_id") specifically).

def test_queue_article_generation_invokes_function_with_singular_product_id():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "bowling-scraper-product-article-generator"
    try:
        result = service.queue_article_generation(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    # v7: mode defaults to "both" and is echoed back in the result, but the
    # Lambda payload itself is unchanged from before v7 existed -- no
    # regenerate_text/regenerate_images keys at all for the default mode
    # (see queue_article_generation's own v7 docstring).
    assert result == {"queued": True, "product_id": "prod-1", "mode": "both"}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-product-article-generator"
    assert call["InvocationType"] == "Event"
    # Singular "product_id", NOT a "product_ids" list -- see this test
    # section's own comment for why that distinction matters here.
    assert json.loads(call["Payload"]) == {"product_id": "prod-1"}


def test_queue_article_generation_mode_text_sets_regenerate_flags_in_payload():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "bowling-scraper-product-article-generator"
    try:
        result = service.queue_article_generation(conn, "prod-1", mode="text")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1", "mode": "text"}
    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {
        "product_id": "prod-1", "regenerate_text": True, "regenerate_images": False,
    }


def test_queue_article_generation_mode_images_sets_regenerate_flags_in_payload():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "bowling-scraper-product-article-generator"
    try:
        result = service.queue_article_generation(conn, "prod-1", mode="images")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1", "mode": "images"}
    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {
        "product_id": "prod-1", "regenerate_text": False, "regenerate_images": True,
    }


def test_queue_article_generation_mode_action_shot_sets_regenerate_flags_and_image_variants():
    """v8 (Al: "missing some product shots still. can we add the ability
    to just generate a new product or action shot individually") --
    mode="action_shot" behaves like mode="images" but additionally scopes
    the payload's image_variants to just that one shot."""
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "bowling-scraper-product-article-generator"
    try:
        result = service.queue_article_generation(conn, "prod-1", mode="action_shot")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1", "mode": "action_shot"}
    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {
        "product_id": "prod-1", "regenerate_text": False, "regenerate_images": True,
        "image_variants": ["action_shot"],
    }


def test_queue_article_generation_mode_product_shot_sets_regenerate_flags_and_image_variants():
    """Symmetric sibling of the action_shot test above, for product_shot."""
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"] = "bowling-scraper-product-article-generator"
    try:
        result = service.queue_article_generation(conn, "prod-1", mode="product_shot")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1", "mode": "product_shot"}
    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {
        "product_id": "prod-1", "regenerate_text": False, "regenerate_images": True,
        "image_variants": ["product_shot"],
    }


def test_queue_article_generation_rejects_unknown_mode():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_article_generation(conn, "prod-1", mode="bogus")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_queue_article_generation_missing_product_raises():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_article_generation(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_article_generation_missing_function_name_returns_not_queued():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    os.environ.pop("PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_article_generation(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME is not configured on this deployment"}


def _fake_db_with_price_source():
    db = _fake_db_with_price_site()
    db["products"] = {"prod-1": {"id": "prod-1"}}
    db["product_price_sources"] = {
        "src-1": {
            "id": "src-1", "product_id": "prod-1", "price_site_id": "site-1",
            "product_url": "https://bowlerdepot.com/p/fury", "css_selector": None, "is_active": True,
            "status": "pending", "source": "site_search", "match_query": "Brunswick Fury",
            "match_confidence": "high", "resolved_by": None,
        },
    }
    return db


# --- create_product_price_source: manual-override path only -- Al:
# "admin can fix mismatches manually after the fact if a match is
# wrong." Always lands as status='approved', source='manual' -- there's
# no candidate to review here, an admin supplied the exact URL directly.

def test_create_product_price_source_inserts_approved_manual_row():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.create_product_price_source(conn, "prod-1", "site-1", "https://bowlerdepot.com/p/fury2")

    new_id = result["id"]
    assert db["product_price_sources"][new_id]["product_id"] == "prod-1"
    assert db["product_price_sources"][new_id]["price_site_id"] == "site-1"
    assert db["product_price_sources"][new_id]["product_url"] == "https://bowlerdepot.com/p/fury2"
    assert db["product_price_sources"][new_id]["status"] == "approved"
    assert db["product_price_sources"][new_id]["source"] == "manual"
    assert result["status"] == "approved"
    assert result["source"] == "manual"


def test_create_product_price_source_records_resolved_by():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.create_product_price_source(
        conn, "prod-1", "site-1", "https://bowlerdepot.com/p/fury2", resolved_by="al@bringyourbest.co",
    )

    new_id = result["id"]
    assert db["product_price_sources"][new_id]["resolved_by"] == "al@bringyourbest.co"


def test_create_product_price_source_records_external_product_id():
    # 016_price_tracking_bigcommerce.sql -- a manual override against an
    # 'api'-fetch_method site (e.g. attaching a BowlerDepot product id
    # discovery missed) can carry the platform's own native id.
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.create_product_price_source(
        conn, "prod-1", "site-1", "https://www.bowlerdepot.com/storm-alpha-crux/",
        external_product_id="100",
    )

    new_id = result["id"]
    assert db["product_price_sources"][new_id]["external_product_id"] == "100"
    assert result["external_product_id"] == "100"


def test_create_product_price_source_external_product_id_defaults_to_none():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.create_product_price_source(conn, "prod-1", "site-1", "https://bowlerdepot.com/p/fury2")

    new_id = result["id"]
    assert db["product_price_sources"][new_id]["external_product_id"] is None
    assert result["external_product_id"] is None


def test_create_product_price_source_missing_product_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.create_product_price_source(conn, "no-such-product", "site-1", "https://example.com/p")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_create_product_price_source_missing_site_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.create_product_price_source(conn, "prod-1", "no-such-site", "https://example.com/p")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_update_product_price_source_partial_update():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    service.update_product_price_source(conn, "src-1", css_selector=".override")

    assert db["product_price_sources"]["src-1"]["css_selector"] == ".override"
    assert db["product_price_sources"]["src-1"]["product_url"] == "https://bowlerdepot.com/p/fury"  # untouched


def test_update_product_price_source_can_deactivate():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    service.update_product_price_source(conn, "src-1", is_active=False)

    assert db["product_price_sources"]["src-1"]["is_active"] is False


def test_update_product_price_source_is_active_clears_inactive_reason():
    # 6fz: price_checker only switches a source back on while inactive_reason
    # is 'listing_unavailable' -- an admin's is_active choice clears it, so
    # an admin pause is never undone by the listing coming back.
    for is_active in (False, True):
        db = _fake_db_with_price_source()
        db["product_price_sources"]["src-1"].update(is_active=False, inactive_reason="listing_unavailable")
        conn = FakeConnection(db)
        service.update_product_price_source(conn, "src-1", is_active=is_active)
        assert db["product_price_sources"]["src-1"]["is_active"] is is_active
        assert db["product_price_sources"]["src-1"]["inactive_reason"] is None


def test_update_product_price_source_url_only_keeps_inactive_reason():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-1"].update(is_active=False, inactive_reason="listing_unavailable")
    service.update_product_price_source(FakeConnection(db), "src-1", product_url="https://x.example/p")
    assert db["product_price_sources"]["src-1"]["inactive_reason"] == "listing_unavailable"


def test_update_product_price_source_missing_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.update_product_price_source(conn, "no-such-source", product_url="https://x.example")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_delete_product_price_source_removes_row():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.delete_product_price_source(conn, "src-1")

    assert result == {"deleted": True, "id": "src-1"}
    assert "src-1" not in db["product_price_sources"]


def test_delete_product_price_source_missing_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.delete_product_price_source(conn, "no-such-source")
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- approve_price_source / reject_price_source / restore_price_source:
# the actual review workflow Al's "the reccomended path is best" locked
# in -- same one-way pending->approved/rejected guard, and the same
# undo-back-to-pending escape hatch, as approve/reject/restore_video_
# candidate, but built in from the start here (see this section's own
# header comment for why that matters).

def test_approve_price_source_marks_approved():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.approve_price_source(conn, "src-1", resolved_by="al@bringyourbest.co")

    assert result == {"source_id": "src-1", "status": "approved"}
    assert db["product_price_sources"]["src-1"]["status"] == "approved"
    assert db["product_price_sources"]["src-1"]["resolved_by"] == "al@bringyourbest.co"
    assert conn.committed is True


def test_approve_price_source_already_resolved_raises():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-1"]["status"] = "approved"
    conn = FakeConnection(db)
    try:
        service.approve_price_source(conn, "src-1", resolved_by="al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_approve_price_source_missing_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.approve_price_source(conn, "does-not-exist", resolved_by="al@bringyourbest.co")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_reject_price_source_marks_rejected():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)

    result = service.reject_price_source(conn, "src-1", resolved_by="al@bringyourbest.co")

    assert result == {"source_id": "src-1", "status": "rejected"}
    assert db["product_price_sources"]["src-1"]["status"] == "rejected"


def test_reject_price_source_already_resolved_raises():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-1"]["status"] = "rejected"
    conn = FakeConnection(db)
    try:
        service.reject_price_source(conn, "src-1", resolved_by="al@bringyourbest.co")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_restore_price_source_from_rejected_marks_pending_and_clears_resolution():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-1"]["status"] = "rejected"
    db["product_price_sources"]["src-1"]["resolved_by"] = "al@bringyourbest.co"
    db["product_price_sources"]["src-1"]["resolved_at"] = "2026-08-01T00:00:00Z"
    conn = FakeConnection(db)

    result = service.restore_price_source(conn, "src-1")

    assert result == {"source_id": "src-1", "status": "pending"}
    row = db["product_price_sources"]["src-1"]
    assert row["status"] == "pending"
    assert row["resolved_by"] is None
    assert row["resolved_at"] is None


def test_restore_price_source_from_approved_marks_pending():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-1"]["status"] = "approved"
    conn = FakeConnection(db)

    result = service.restore_price_source(conn, "src-1")

    assert result["status"] == "pending"
    assert db["product_price_sources"]["src-1"]["status"] == "pending"


def test_restore_price_source_from_pending_raises():
    # Not a silent no-op -- usually means stale UI state, worth
    # surfacing, same as restore_video_candidate.
    db = _fake_db_with_price_source()  # status defaults to 'pending'
    conn = FakeConnection(db)
    try:
        service.restore_price_source(conn, "src-1")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_restore_price_source_missing_raises():
    db = _fake_db_with_price_source()
    conn = FakeConnection(db)
    try:
        service.restore_price_source(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_get_pending_price_source_count_counts_only_pending():
    db = _fake_db_with_price_source()
    db["product_price_sources"]["src-2"] = dict(db["product_price_sources"]["src-1"])
    db["product_price_sources"]["src-2"]["id"] = "src-2"
    db["product_price_sources"]["src-2"]["status"] = "approved"
    conn = FakeConnection(db)

    assert service.get_pending_price_source_count(conn) == 1


# --- dedupe_product_price_sources: cleanup for the real duplicate-row bug
# (Al: "there are duplicates now, the ones before having the baseurl and
# now the ones that have it... same record just has different link").

def _fake_db_with_duplicate_price_sources():
    db = _fake_db_with_price_site()
    db["products"] = {"prod-1": {"id": "prod-1"}}
    db["product_price_sources"] = {
        "src-old": {
            "id": "src-old", "product_id": "prod-1", "price_site_id": "site-1",
            "product_url": "/storm-alpha-crux/", "status": "approved", "is_active": True,
            "source": "bigcommerce_api", "created_at": "2026-07-01",
        },
        "src-new": {
            "id": "src-new", "product_id": "prod-1", "price_site_id": "site-1",
            "product_url": "https://www.bowlerdepot.com/storm-alpha-crux/", "status": "pending",
            "is_active": True, "source": "bigcommerce_api", "created_at": "2026-08-01",
        },
    }
    db["product_price_history"] = [
        {"id": "h-1", "price_source_id": "src-old", "price": 129.99},
        {"id": "h-2", "price_source_id": "src-old", "price": 124.99},
    ]
    db["product_sku_stock_history"] = [
        {"id": "s-1", "price_source_id": "src-old", "quantity": 3},
    ]
    return db


def test_dedupe_keeps_approved_active_row_as_survivor():
    db = _fake_db_with_duplicate_price_sources()
    conn = FakeConnection(db)
    result = service.dedupe_product_price_sources(conn)

    assert result == {"groups_merged": 1, "rows_deleted": 1}
    assert "src-old" in db["product_price_sources"]
    assert "src-new" not in db["product_price_sources"]


def test_dedupe_migrates_price_and_sku_stock_history_onto_survivor():
    db = _fake_db_with_duplicate_price_sources()
    conn = FakeConnection(db)
    service.dedupe_product_price_sources(conn)

    # The redundant row (src-new) never actually had history in this
    # fixture, but the survivor (src-old) did -- confirming nothing was
    # lost and the migration logic runs even when there's nothing to move
    # for THIS particular group's non-survivor.
    assert [h["price_source_id"] for h in db["product_price_history"]] == ["src-old", "src-old"]
    assert [h["price_source_id"] for h in db["product_sku_stock_history"]] == ["src-old"]


def test_dedupe_corrects_survivor_url_to_absolute_variant():
    # The actual bug: the approved survivor (src-old) is the one stuck
    # with the stale relative URL; the discarded duplicate (src-new) is
    # the one with the correct absolute link. The survivor's product_url
    # must end up corrected, not left relative.
    db = _fake_db_with_duplicate_price_sources()
    conn = FakeConnection(db)
    service.dedupe_product_price_sources(conn)

    assert db["product_price_sources"]["src-old"]["product_url"] == "https://www.bowlerdepot.com/storm-alpha-crux/"


def test_dedupe_migrates_history_when_the_non_survivor_has_it_instead():
    # Flip which row carries history -- src-old is pending (loses the
    # approved/active tiebreak) and src-new is the approved+active
    # survivor. History attached to the non-survivor (src-old) must still
    # move onto whichever row actually wins.
    db = _fake_db_with_price_site()
    db["products"] = {"prod-1": {"id": "prod-1"}}
    db["product_price_sources"] = {
        "src-old": {
            "id": "src-old", "product_id": "prod-1", "price_site_id": "site-1",
            "product_url": "/storm-alpha-crux/", "status": "pending", "is_active": True,
            "source": "bigcommerce_api", "created_at": "2026-07-01",
        },
        "src-new": {
            "id": "src-new", "product_id": "prod-1", "price_site_id": "site-1",
            "product_url": "https://www.bowlerdepot.com/storm-alpha-crux/", "status": "approved",
            "is_active": True, "source": "bigcommerce_api", "created_at": "2026-08-01",
        },
    }
    db["product_price_history"] = [{"id": "h-1", "price_source_id": "src-old", "price": 129.99}]
    db["product_sku_stock_history"] = []
    conn = FakeConnection(db)

    result = service.dedupe_product_price_sources(conn)

    assert result == {"groups_merged": 1, "rows_deleted": 1}
    assert "src-new" in db["product_price_sources"]
    assert "src-old" not in db["product_price_sources"]
    assert db["product_price_history"][0]["price_source_id"] == "src-new"


def test_dedupe_no_duplicates_is_a_noop():
    db = _fake_db_with_price_source()  # single row, single (product_id, price_site_id)
    db["product_price_history"] = []
    db["product_sku_stock_history"] = []
    conn = FakeConnection(db)

    result = service.dedupe_product_price_sources(conn)

    assert result == {"groups_merged": 0, "rows_deleted": 0}
    assert list(db["product_price_sources"].keys()) == ["src-1"]


def test_dedupe_leaves_distinct_products_and_sites_alone():
    # Rows for different products, or the same product against different
    # sites, are never duplicates of each other -- only an exact
    # (product_id, price_site_id) match counts.
    db = _fake_db_with_price_site()
    db["products"] = {"prod-1": {"id": "prod-1"}, "prod-2": {"id": "prod-2"}}
    db["product_price_sources"] = {
        "src-1": {"id": "src-1", "product_id": "prod-1", "price_site_id": "site-1",
                  "product_url": "https://a.example/p1", "status": "approved", "is_active": True,
                  "source": "bigcommerce_api", "created_at": "2026-07-01"},
        "src-2": {"id": "src-2", "product_id": "prod-2", "price_site_id": "site-1",
                  "product_url": "https://a.example/p2", "status": "approved", "is_active": True,
                  "source": "bigcommerce_api", "created_at": "2026-07-01"},
    }
    db["product_price_history"] = []
    db["product_sku_stock_history"] = []
    conn = FakeConnection(db)

    result = service.dedupe_product_price_sources(conn)

    assert result == {"groups_merged": 0, "rows_deleted": 0}
    assert set(db["product_price_sources"].keys()) == {"src-1", "src-2"}


# --- queue_price_check / queue_price_check_batch: same invoke-Lambda-
# directly, fire-and-forget shape as queue_video_discovery/queue_video_
# stats_refresh above (see those tests for the pattern this mirrors).

def test_queue_price_check_invokes_function_with_product_ids_scope():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        result = service.queue_price_check(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1"}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-price-checker"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"product_ids": ["prod-1"]}


def test_queue_price_check_missing_product_raises():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_price_check(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_price_check_missing_function_name_returns_not_queued():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    os.environ.pop("PRICE_CHECKER_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_price_check(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "PRICE_CHECKER_FUNCTION_NAME is not configured on this deployment"}


def test_queue_price_check_batch_invokes_function_with_limit():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        result = service.queue_price_check_batch(limit=50)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    assert result == {"queued": True, "limit": 50}
    assert len(fake_lambda.invocations) == 1
    call = fake_lambda.invocations[0]
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"limit": 50}


# --- queue_price_discovery / queue_price_discovery_batch: same invoke-
# Lambda-directly, fire-and-forget shape as queue_price_check/queue_price_
# check_batch immediately above, just with a {"discover": true, ...}
# payload instead -- see service.queue_price_discovery's docstring.

def test_queue_price_discovery_invokes_function_with_discover_and_product_ids():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        result = service.queue_price_discovery(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    assert result == {"queued": True, "product_id": "prod-1"}
    call = fake_lambda.invocations[0]
    assert call["FunctionName"] == "bowling-scraper-price-checker"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"discover": True, "product_ids": ["prod-1"]}


def test_queue_price_discovery_missing_product_raises():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    try:
        service.queue_price_discovery(conn, "does-not-exist")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_price_discovery_missing_function_name_returns_not_queued():
    db = _fake_db_with_product()
    conn = FakeConnection(db)
    os.environ.pop("PRICE_CHECKER_FUNCTION_NAME", None)

    class _ExplodingBoto3:
        def client(self, name):
            raise AssertionError("should never be called when the function name isn't configured")

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _ExplodingBoto3()
    try:
        result = service.queue_price_discovery(conn, "prod-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]

    assert result == {"queued": False, "reason": "PRICE_CHECKER_FUNCTION_NAME is not configured on this deployment"}


def test_queue_price_discovery_batch_invokes_function_with_discover_and_limit():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        result = service.queue_price_discovery_batch(limit=25)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    assert result == {"queued": True, "limit": 25, "scrape_only": False}
    call = fake_lambda.invocations[0]
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"discover": True, "limit": 25}


def test_queue_price_discovery_batch_no_limit_omits_it_from_payload():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        service.queue_price_discovery_batch()
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {"discover": True}


# --- queue_price_discovery_batch: scrape_only, real request, Al: "can we
# not run the bowlerdepot price sources in this one, they have inventory
# numbers too" -> "maybe just scrape sources" ---

def test_queue_price_discovery_batch_scrape_only_included_in_payload():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        result = service.queue_price_discovery_batch(scrape_only=True)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    assert result == {"queued": True, "limit": None, "scrape_only": True}
    call = fake_lambda.invocations[0]
    assert json.loads(call["Payload"]) == {"discover": True, "scrape_only": True}


def test_queue_price_discovery_batch_scrape_only_false_omits_it_from_payload():
    fake_lambda = _FakeLambdaClient()

    class _FakeBoto3:
        def client(self, name):
            assert name == "lambda"
            return fake_lambda

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["PRICE_CHECKER_FUNCTION_NAME"] = "bowling-scraper-price-checker"
    try:
        service.queue_price_discovery_batch(limit=10, scrape_only=False)
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["PRICE_CHECKER_FUNCTION_NAME"]

    call = fake_lambda.invocations[0]
    # Default behavior unchanged -- omitted entirely, not sent as false,
    # so an already-deployed price_checker without the scrape_only branch
    # still gets exactly the payload shape it always has.
    assert json.loads(call["Payload"]) == {"discover": True, "limit": 10}


# --- User management (Cognito) tests ---
#
# See service.py's own "User management (Cognito)" section header
# comment for the full design. _FakeCognitoClient is a hand-built fake
# of exactly the cognito-idp Admin*/List* calls those functions use --
# passed in directly as each function's own cognito_client argument
# (not a sys.modules["boto3"] swap like the other AWS-touching tests in
# this file need), since service.py's user-management functions take an
# already-built client as a parameter rather than importing boto3
# internally -- see that section's own header comment for why.
class _FakeCognitoClient:
    def __init__(self, users=None, groups=None):
        # users: username -> {"email", "enabled", "status", "created_at"}
        self.users = users or {}
        # groups: group name -> set of usernames
        self.groups = groups if groups is not None else {"Admins": set(), "Editors": set()}
        self.calls = []

    def list_users(self, UserPoolId, PaginationToken=None):
        self.calls.append(("list_users", PaginationToken))
        items = [
            {
                "Username": username,
                "UserStatus": data.get("status", "CONFIRMED"),
                "Enabled": data.get("enabled", True),
                "UserCreateDate": data.get("created_at", "2026-01-01"),
                "Attributes": [{"Name": "email", "Value": data.get("email", username)}],
            }
            for username, data in self.users.items()
        ]
        return {"Users": items}

    def list_users_in_group(self, UserPoolId, GroupName, NextToken=None):
        self.calls.append(("list_users_in_group", GroupName))
        return {"Users": [{"Username": u} for u in self.groups.get(GroupName, set())]}

    def admin_create_user(self, UserPoolId, Username, UserAttributes, MessageAction, TemporaryPassword):
        self.calls.append(("admin_create_user", Username, MessageAction))
        email = next(a["Value"] for a in UserAttributes if a["Name"] == "email")
        self.users[Username] = {"email": email, "enabled": True, "status": "FORCE_CHANGE_PASSWORD"}

    def admin_set_user_password(self, UserPoolId, Username, Password, Permanent):
        self.calls.append(("admin_set_user_password", Username, Permanent))
        if Permanent:
            self.users[Username]["status"] = "CONFIRMED"

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        self.calls.append(("admin_add_user_to_group", Username, GroupName))
        self.groups.setdefault(GroupName, set()).add(Username)

    def admin_remove_user_from_group(self, UserPoolId, Username, GroupName):
        self.calls.append(("admin_remove_user_from_group", Username, GroupName))
        self.groups.get(GroupName, set()).discard(Username)

    def admin_list_groups_for_user(self, UserPoolId, Username):
        self.calls.append(("admin_list_groups_for_user", Username))
        member_of = [g for g, members in self.groups.items() if Username in members]
        return {"Groups": [{"GroupName": g} for g in member_of]}

    def admin_enable_user(self, UserPoolId, Username):
        self.calls.append(("admin_enable_user", Username))
        self.users[Username]["enabled"] = True

    def admin_disable_user(self, UserPoolId, Username):
        self.calls.append(("admin_disable_user", Username))
        self.users[Username]["enabled"] = False

    def admin_delete_user(self, UserPoolId, Username):
        self.calls.append(("admin_delete_user", Username))
        del self.users[Username]
        for members in self.groups.values():
            members.discard(Username)


def test_require_admin_role_allows_admin():
    service.require_admin_role({"role": "admin"})  # does not raise


def test_require_admin_role_rejects_editor_and_missing_role():
    for caller in [{"role": "editor"}, {}, {"role": None}]:
        try:
            service.require_admin_role(caller)
            assert False, f"expected PermissionError for {caller!r}"
        except PermissionError:
            pass


def test_require_user_pool_id_reads_env_var():
    os.environ["COGNITO_USER_POOL_ID"] = "us-west-1_abc123"
    try:
        assert service.require_user_pool_id() == "us-west-1_abc123"
    finally:
        del os.environ["COGNITO_USER_POOL_ID"]


def test_require_user_pool_id_raises_when_unset():
    os.environ.pop("COGNITO_USER_POOL_ID", None)
    try:
        service.require_user_pool_id()
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass


def test_list_users_annotates_group_membership_and_sorts_by_email():
    client = _FakeCognitoClient(
        users={
            "zed@example.com": {"email": "zed@example.com"},
            "al@example.com": {"email": "al@example.com"},
            "unassigned@example.com": {"email": "unassigned@example.com"},
        },
        groups={"Admins": {"al@example.com"}, "Editors": {"zed@example.com"}},
    )

    result = service.list_users(client, "pool-1")

    assert [u["email"] for u in result] == ["al@example.com", "unassigned@example.com", "zed@example.com"]
    by_email = {u["email"]: u for u in result}
    assert by_email["al@example.com"]["group"] == "Admins"
    assert by_email["zed@example.com"]["group"] == "Editors"
    # An account that exists but was never added to either group must
    # come back with group=None, not silently defaulted to something
    # permissive -- see resolve_role_from_groups' own docstring on why
    # that's a real, valid "no access" state, not an oversight.
    assert by_email["unassigned@example.com"]["group"] is None


def test_create_user_rejects_unknown_group():
    client = _FakeCognitoClient()
    try:
        service.create_user(client, "pool-1", "new@example.com", "SuperAdmins")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert client.calls == []  # rejected before any Cognito call was made


def test_create_user_sets_permanent_password_and_adds_to_group():
    client = _FakeCognitoClient()

    result = service.create_user(client, "pool-1", "new@example.com", "Editors")

    assert result["email"] == "new@example.com"
    assert result["group"] == "Editors"
    assert len(result["password"]) >= 16
    assert "new@example.com" in client.groups["Editors"]
    assert client.users["new@example.com"]["status"] == "CONFIRMED"  # not FORCE_CHANGE_PASSWORD
    call_names = [c[0] for c in client.calls]
    assert call_names == ["admin_create_user", "admin_set_user_password", "admin_add_user_to_group"]


def test_set_user_group_moves_user_between_groups():
    client = _FakeCognitoClient(
        users={"editor@example.com": {"email": "editor@example.com"}},
        groups={"Admins": {"admin@example.com"}, "Editors": {"editor@example.com"}},
    )

    result = service.set_user_group(client, "pool-1", "editor@example.com", "Admins")

    assert result == {"username": "editor@example.com", "group": "Admins"}
    assert "editor@example.com" not in client.groups["Editors"]
    assert "editor@example.com" in client.groups["Admins"]


def test_set_user_group_rejects_unknown_group():
    client = _FakeCognitoClient()
    try:
        service.set_user_group(client, "pool-1", "someone@example.com", "SuperAdmins")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_set_user_group_blocks_removing_the_last_admin():
    client = _FakeCognitoClient(
        users={"al@example.com": {"email": "al@example.com"}},
        groups={"Admins": {"al@example.com"}, "Editors": set()},
    )

    try:
        service.set_user_group(client, "pool-1", "al@example.com", "Editors")
        assert False, "expected ValueError"
    except ValueError:
        pass
    # Rejected before any mutating call -- al@example.com must still be
    # exactly where they started.
    assert "al@example.com" in client.groups["Admins"]
    assert "admin_remove_user_from_group" not in [c[0] for c in client.calls]


def test_set_user_group_allows_moving_an_admin_when_others_remain():
    """The guard is specifically "the LAST Admin", not "any Admin" --
    moving one of two Admins to Editors must still succeed."""
    client = _FakeCognitoClient(
        users={"al@example.com": {"email": "al@example.com"}},
        groups={"Admins": {"al@example.com", "other-admin@example.com"}, "Editors": set()},
    )

    result = service.set_user_group(client, "pool-1", "al@example.com", "Editors")

    assert result["group"] == "Editors"
    assert "al@example.com" in client.groups["Editors"]
    assert "al@example.com" not in client.groups["Admins"]
    assert "other-admin@example.com" in client.groups["Admins"]


def test_set_user_enabled_toggles_both_directions():
    client = _FakeCognitoClient(users={"al@example.com": {"email": "al@example.com", "enabled": True}})

    disabled = service.set_user_enabled(client, "pool-1", "al@example.com", False)
    assert disabled == {"username": "al@example.com", "enabled": False}
    assert client.users["al@example.com"]["enabled"] is False

    enabled = service.set_user_enabled(client, "pool-1", "al@example.com", True)
    assert enabled == {"username": "al@example.com", "enabled": True}
    assert client.users["al@example.com"]["enabled"] is True


def test_delete_user_removes_the_account():
    client = _FakeCognitoClient(
        users={"editor@example.com": {"email": "editor@example.com"}},
        groups={"Admins": set(), "Editors": {"editor@example.com"}},
    )

    result = service.delete_user(client, "pool-1", "editor@example.com")

    assert result == {"username": "editor@example.com", "deleted": True}
    assert "editor@example.com" not in client.users
    assert "editor@example.com" not in client.groups["Editors"]


def test_delete_user_blocks_deleting_the_last_admin():
    client = _FakeCognitoClient(
        users={"al@example.com": {"email": "al@example.com"}},
        groups={"Admins": {"al@example.com"}, "Editors": set()},
    )

    try:
        service.delete_user(client, "pool-1", "al@example.com")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert "al@example.com" in client.users  # still there, nothing deleted


def test_delete_user_allows_deleting_a_non_admin():
    client = _FakeCognitoClient(
        users={"al@example.com": {"email": "al@example.com"}, "editor@example.com": {"email": "editor@example.com"}},
        groups={"Admins": {"al@example.com"}, "Editors": {"editor@example.com"}},
    )

    result = service.delete_user(client, "pool-1", "editor@example.com")

    assert result["deleted"] is True
    assert "editor@example.com" not in client.users


# --- delete_article_image_candidate (Al: "can we add support to delete
# unwanted ai generated images", immediately followed by "make it so you
# cant delete the one currently being used") -- no prior test coverage
# existed for this table at all (list_article_image_candidates/select_
# article_image_candidate are untested too, see the FakeCursor branches
# added above), so the fixture below is new, not an extension of one.

def _fake_db_with_image_candidate(is_selected=False, image_key="article-images/prod-1/action_shot_1.png"):
    return {
        "product_article_image_candidates": {
            "cand-1": {
                "article_id": "art-1",
                "variant": "action_shot",
                "image_key": image_key,
                "is_selected": is_selected,
            },
        },
    }


def test_delete_article_image_candidate_raises_lookuperror_when_missing():
    conn = FakeConnection({"product_article_image_candidates": {}})
    try:
        service.delete_article_image_candidate(conn, "nope")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_delete_article_image_candidate_blocks_deleting_the_selected_one():
    # Al's own immediate follow-up constraint -- this is the case it exists
    # for. Confirms both the raise AND that the row survives untouched
    # (no partial delete before the guard).
    db = _fake_db_with_image_candidate(is_selected=True)
    conn = FakeConnection(db)
    try:
        service.delete_article_image_candidate(conn, "cand-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "select a different candidate first" in str(e)
    assert "cand-1" in db["product_article_image_candidates"]


def test_delete_article_image_candidate_deletes_row_and_s3_object():
    # Same fake-boto3-via-sys.modules technique as queue_video_discovery's
    # own tests above, adapted for an s3 client instead of lambda/bedrock.
    db = _fake_db_with_image_candidate(is_selected=False)
    conn = FakeConnection(db)

    class _FakeS3Client:
        def __init__(self):
            self.deleted = []

        def delete_object(self, Bucket, Key):
            self.deleted.append((Bucket, Key))

    fake_s3 = _FakeS3Client()

    class _FakeBoto3:
        def client(self, name):
            assert name == "s3"
            return fake_s3

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["IMAGE_BUCKET"] = "bowleriq-images"
    try:
        result = service.delete_article_image_candidate(conn, "cand-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["IMAGE_BUCKET"]

    assert result == {
        "candidate_id": "cand-1", "article_id": "art-1", "variant": "action_shot",
        "image_key": "article-images/prod-1/action_shot_1.png", "s3_object_deleted": True,
    }
    assert "cand-1" not in db["product_article_image_candidates"]
    assert conn.committed is True
    assert fake_s3.deleted == [("bowleriq-images", "article-images/prod-1/action_shot_1.png")]


def test_delete_article_image_candidate_still_deletes_row_when_s3_delete_fails():
    # Best-effort posture (mirrors product_scraper's delete_orphaned_image_
    # objects) -- a real S3 failure shouldn't leave the DB row (and the
    # admin's delete click) stuck in limbo.
    db = _fake_db_with_image_candidate(is_selected=False)
    conn = FakeConnection(db)

    class _FakeS3Client:
        def delete_object(self, Bucket, Key):
            raise RuntimeError("simulated S3 outage")

    class _FakeBoto3:
        def client(self, name):
            return _FakeS3Client()

    real_boto3 = sys.modules.get("boto3")
    sys.modules["boto3"] = _FakeBoto3()
    os.environ["IMAGE_BUCKET"] = "bowleriq-images"
    try:
        result = service.delete_article_image_candidate(conn, "cand-1")
    finally:
        if real_boto3 is not None:
            sys.modules["boto3"] = real_boto3
        else:
            del sys.modules["boto3"]
        del os.environ["IMAGE_BUCKET"]

    assert result["s3_object_deleted"] is False
    assert "cand-1" not in db["product_article_image_candidates"]


def test_delete_article_image_candidate_skips_s3_when_bucket_not_configured():
    # No IMAGE_BUCKET at all (matches AdminApiFunction's state before this
    # feature's own template.yaml wiring) -- DB delete still succeeds,
    # s3_object_deleted comes back False, and boto3 is never even touched.
    db = _fake_db_with_image_candidate(is_selected=False)
    conn = FakeConnection(db)
    assert "IMAGE_BUCKET" not in os.environ

    result = service.delete_article_image_candidate(conn, "cand-1")

    assert result["s3_object_deleted"] is False
    assert "cand-1" not in db["product_article_image_candidates"]


if __name__ == "__main__":
    # Tiny monkeypatch shim so this file can run standalone the same way
    # as the other manual test runners in this repo, without pytest.
    class _MonkeyPatch:
        def __init__(self):
            self._sets = []
            self._env_sets = []

        def setattr(self, obj, name, value):
            self._sets.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def delenv(self, name, raising=True):
            had_it = name in os.environ
            self._env_sets.append((name, os.environ.get(name), had_it))
            if had_it:
                del os.environ[name]
            elif raising:
                raise KeyError(name)

        def undo(self):
            for obj, name, value in reversed(self._sets):
                setattr(obj, name, value)
            for name, value, had_it in reversed(self._env_sets):
                if had_it:
                    os.environ[name] = value
                else:
                    os.environ.pop(name, None)

    tests = [(k, v) for k, v in list(globals().items()) if k.startswith("test_")]
    passed = 0
    for name, t in tests:
        mp = _MonkeyPatch()
        try:
            if "monkeypatch" in t.__code__.co_varnames[: t.__code__.co_argcount]:
                t(mp)
            else:
                t()
            print(f"PASS: {name}")
            passed += 1
        finally:
            mp.undo()
    print(f"\n{passed}/{len(tests)} tests passed")


# --- Category management (migration 037) -- Al: "create a category
# 'Bowling Tips' and then that can have sub categories".

class _RuleCursor:
    """Answers fetchone/fetchall from (query-substring, result) rules,
    first match wins; records every (query, params) for assertions."""

    def __init__(self, rules):
        self._rules = rules
        self._last = None
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        self.executed.append((q, params))
        self._last = q

    def _result(self):
        for fragment, result in self._rules:
            if fragment in self._last:
                return result
        return None

    def fetchone(self):
        return self._result()

    def fetchall(self):
        return self._result() or []


class _RuleConnection:
    def __init__(self, rules):
        self._cursor = _RuleCursor(rules)
        self.committed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True


def test_list_categories_selects_parent_id_and_article_count():
    conn = _QueryCapturingConnection()
    service.list_categories(conn)

    query = conn.cursor().queries[0]
    assert "c.parent_id" in query
    assert "as article_count" in query


def test_slugify_category_name():
    assert service.slugify_category_name("Bowling Tips") == "bowling-tips"
    assert service.slugify_category_name("  Spare Shooting & Corners! ") == "spare-shooting-corners"


def test_create_category_defaults_slug_and_appends_to_siblings():
    conn = _RuleConnection([
        ("coalesce(max(display_order) + 1, 0)", (3,)),
        ("insert into categories", ("new-id",)),
    ])
    result = service.create_category(conn, "Bowling Tips")

    assert result["slug"] == "bowling-tips"
    assert result["display_order"] == 3
    assert result["parent_id"] is None
    insert = [e for e in conn.cursor().executed if "insert into categories" in e[0]][0]
    assert insert[1] == ("Bowling Tips", "bowling-tips", None, None, None, 3)
    assert conn.committed


def test_create_category_unknown_parent_raises_lookup_error():
    conn = _RuleConnection([("select id from categories where id = %s", None)])
    try:
        service.create_category(conn, "Spare Shooting", parent_id="missing")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_create_category_rejects_name_with_no_slug_characters():
    conn = _RuleConnection([])
    try:
        service.create_category(conn, "!!!")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_update_category_unset_parent_leaves_parent_alone():
    conn = _RuleConnection([("select id from categories where id = %s", ("cat-1",))])
    service.update_category(conn, "cat-1", name="Tips")

    update = [e for e in conn.cursor().executed if e[0].startswith("update categories")][0]
    assert "parent_id" not in update[0]
    assert update[1] == ["Tips", "cat-1"]


def test_update_category_parent_none_moves_to_top_level():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("coalesce(max(display_order) + 1, 0)", (2,)),
    ])
    service.update_category(conn, "cat-1", parent_id=None)

    update = [e for e in conn.cursor().executed if e[0].startswith("update categories")][0]
    assert "parent_id = %s" in update[0]
    assert update[1] == [None, 2, "cat-1"]


def test_update_category_rejects_moving_under_own_descendant():
    conn = _RuleConnection([
        ("with recursive subtree", (1,)),
        ("select id from categories where id = %s", ("exists",)),
    ])
    try:
        service.update_category(conn, "parent", parent_id="child")
        assert False, "expected ValueError"
    except ValueError:
        pass
    assert not any(e[0].startswith("update categories") for e in conn.cursor().executed)


def test_update_category_missing_raises_lookup_error():
    conn = _RuleConnection([("select id from categories where id = %s", None)])
    try:
        service.update_category(conn, "missing", name="x")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_update_category_blank_description_clears_it():
    conn = _RuleConnection([("select id from categories where id = %s", ("cat-1",))])
    service.update_category(conn, "cat-1", description="")

    update = [e for e in conn.cursor().executed if e[0].startswith("update categories")][0]
    assert update[1] == [None, "cat-1"]


def test_delete_category_refuses_when_it_has_subcategories():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from categories where parent_id = %s", (2,)),
    ])
    try:
        service.delete_category(conn, "cat-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "2 subcategories" in str(e)


def test_delete_category_refuses_when_it_has_articles():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from categories where parent_id = %s", (0,)),
        ("from product_articles where category_id = %s", (1,)),
    ])
    try:
        service.delete_category(conn, "cat-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "1 article " in str(e)


def test_delete_category_deletes_empty_category():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from categories where parent_id = %s", (0,)),
        ("from product_articles where category_id = %s", (0,)),
        ("from learn_videos where category_id = %s", (0,)),
    ])
    assert service.delete_category(conn, "cat-1") == {"deleted": True, "id": "cat-1"}
    assert any(e[0] == "delete from categories where id = %s" for e in conn.cursor().executed)
    assert conn.committed


def test_reorder_categories_sets_display_order_by_position():
    conn = _RuleConnection([("where parent_id is not distinct from %s", [("a",), ("b",)])])
    service.reorder_categories(conn, None, ["b", "a"])

    updates = [e[1] for e in conn.cursor().executed if e[0].startswith("update categories")]
    assert updates == [(0, "b"), (1, "a")]


def test_reorder_categories_rejects_incomplete_group():
    conn = _RuleConnection([("where parent_id is not distinct from %s", [("a",), ("b",)])])
    try:
        service.reorder_categories(conn, None, ["a"])
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_delete_category_refuses_when_it_has_learn_videos():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from categories where parent_id = %s", (0,)),
        ("from product_articles where category_id = %s", (0,)),
        ("from learn_videos where category_id = %s", (3,)),
    ])
    try:
        service.delete_category(conn, "cat-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "3 videos" in str(e)


def test_list_categories_selects_video_count():
    conn = _QueryCapturingConnection()
    service.list_categories(conn)
    assert "as video_count" in conn.cursor().queries[0]


# --- Learn videos (migration 038) -- phase 2 of Bowling Tips.

def test_parse_youtube_video_id_accepts_common_link_shapes():
    vid = "dQw4w9WgXcQ"
    for value in [
        vid,
        f"https://www.youtube.com/watch?v={vid}",
        f"https://youtube.com/watch?v={vid}&t=42s&list=PL123",
        f"youtube.com/watch?v={vid}",
        f"https://m.youtube.com/watch?v={vid}",
        f"https://youtu.be/{vid}",
        f"https://youtu.be/{vid}?si=abc",
        f"https://www.youtube.com/shorts/{vid}",
        f"https://www.youtube.com/embed/{vid}",
        f"https://www.youtube.com/live/{vid}?feature=share",
        f"  https://www.youtube.com/watch?v={vid}  ",
    ]:
        assert service.parse_youtube_video_id(value) == vid, value


def test_parse_youtube_video_id_rejects_non_video_links():
    for value in ["", "https://vimeo.com/12345", "https://www.youtube.com/@stormbowling",
                  "https://www.youtube.com/playlist?list=PL123", "https://youtube.com/watch?v=short", "not a url"]:
        try:
            service.parse_youtube_video_id(value)
            assert False, f"expected ValueError for {value!r}"
        except ValueError:
            pass


def test_parse_youtube_video_item_maps_snippet_and_duration():
    item = {
        "id": "dQw4w9WgXcQ",
        "snippet": {
            "title": "How to Pick Up the 10 Pin", "channelTitle": "Bowling This Month", "channelId": "UC1",
            "publishedAt": "2025-03-01T12:00:00Z", "description": "Spare tips",
            "thumbnails": {"high": {"url": "https://i.ytimg.com/hq.jpg"}, "default": {"url": "https://i.ytimg.com/d.jpg"}},
        },
        "contentDetails": {"duration": "PT1H2M3S"},
    }
    details = service.parse_youtube_video_item(item)
    assert details == {
        "title": "How to Pick Up the 10 Pin", "channel_title": "Bowling This Month", "channel_id": "UC1",
        "published_at": "2025-03-01T12:00:00Z", "thumbnail_url": "https://i.ytimg.com/hq.jpg",
        "duration_seconds": 3723, "description": "Spare tips",
    }


def test_parse_iso8601_duration_edge_cases():
    assert service._parse_iso8601_duration("PT45S") == 45
    assert service._parse_iso8601_duration("PT10M") == 600
    assert service._parse_iso8601_duration("P1DT1S") == 86401
    assert service._parse_iso8601_duration("P0D") == 0 or service._parse_iso8601_duration("P0D") is None
    assert service._parse_iso8601_duration(None) is None
    assert service._parse_iso8601_duration("garbage") is None


def test_create_learn_video_inserts_with_details_and_added_by():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from learn_videos lv join categories c", None),
        ("insert into learn_videos", ("lv-1",)),
    ])
    details = {"title": "T", "channel_title": "C", "channel_id": "UC1", "published_at": None,
               "thumbnail_url": None, "duration_seconds": 60, "description": None}
    result = service.create_learn_video(conn, "https://youtu.be/dQw4w9WgXcQ", "cat-1",
                                        added_by="al@example.com", details=details)

    assert result["id"] == "lv-1"
    assert result["youtube_video_id"] == "dQw4w9WgXcQ"
    insert = [e for e in conn.cursor().executed if "insert into learn_videos" in e[0]][0]
    assert insert[1][0] == "dQw4w9WgXcQ"
    assert insert[1][1] == "cat-1"
    assert insert[1][-1] == "al@example.com"
    assert conn.committed


def test_create_learn_video_rejects_duplicate_before_calling_youtube():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-1",)),
        ("from learn_videos lv join categories c", ("Spare Shooting",)),
    ])
    # details=None would trigger a real YouTube call -- the duplicate check
    # must raise first.
    try:
        service.create_learn_video(conn, "dQw4w9WgXcQ", "cat-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "already added" in str(e)
        assert "Spare Shooting" in str(e)


def test_create_learn_video_unknown_category_raises_lookup_error():
    conn = _RuleConnection([("select id from categories where id = %s", None)])
    try:
        service.create_learn_video(conn, "dQw4w9WgXcQ", "missing", details={})
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_create_learn_video_bad_link_raises_value_error_without_db_access():
    conn = _RuleConnection([])
    try:
        service.create_learn_video(conn, "https://vimeo.com/1", "cat-1", details={})
        assert False, "expected ValueError"
    except ValueError as e:
        assert "YouTube" in str(e)
    assert conn.cursor().executed == []


def test_list_learn_videos_category_filter_includes_subtree():
    conn = _QueryCapturingConnection()
    service.list_learn_videos(conn, category_id="tips")
    query = conn.cursor().queries[0]
    assert "with recursive subtree" in query
    assert "order by lv.created_at desc" in query


def test_list_learn_videos_needs_transcript_includes_due_retries_oldest_first():
    """Migration 039: never-attempted rows, plus player-error rows with
    attempts left whose last attempt is old enough."""
    conn = _QueryCapturingConnection()
    service.list_learn_videos(conn, needs_transcript=True)
    query = conn.cursor().queries[0]
    assert "lv.transcript is null and ( lv.transcript_note is null" in query
    assert "lv.transcript_note in ('video_player_error_transcript_unavailable')" in query
    assert f"lv.transcript_attempts < {service.LEARN_VIDEO_MAX_TRANSCRIPT_ATTEMPTS}" in query
    assert f"make_interval(hours => {service.LEARN_VIDEO_RETRY_MIN_HOURS})" in query
    assert "order by lv.created_at asc" in query
    assert "lv.youtube_video_id" in query


def test_list_learn_videos_does_not_select_full_transcript():
    conn = _QueryCapturingConnection()
    service.list_learn_videos(conn)
    query = conn.cursor().queries[0]
    select_list = query.split(" from learn_videos ")[0]
    # Only lv.transcript_note / length(lv.transcript) / the status CASE may
    # reference it -- never the bare column as a selected value.
    assert not re.search(r"lv\.transcript\s*,", select_list)
    assert "length(lv.transcript) as transcript_chars" in select_list


def test_submit_learn_video_transcript_stores_text():
    conn = _RuleConnection([("update learn_videos set transcript", (1,))])
    result = service.submit_learn_video_transcript(conn, "lv-1", "hello world", None)
    update = conn.cursor().executed[0]
    assert "transcript_attempts = transcript_attempts + 1" in update[0]
    assert update[1] == ("hello world", None, "pi", "lv-1")
    assert result["transcript_status"] == "ready"


def test_submit_learn_video_transcript_empty_without_note_marks_attempted():
    """An empty transcript with no note would look "never attempted" and
    get re-fetched every day -- record it as empty_transcript instead."""
    conn = _RuleConnection([("update learn_videos set transcript", (1,))])
    result = service.submit_learn_video_transcript(conn, "lv-1", "", None)
    assert conn.cursor().executed[0][1] == (None, "empty_transcript", None, "lv-1")
    assert result["transcript_status"] == "unavailable"


def test_submit_learn_video_transcript_missing_raises_lookup_error():
    conn = _RuleConnection([("update learn_videos set transcript", None)])
    try:
        service.submit_learn_video_transcript(conn, "missing", "text", None)
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_retry_learn_video_transcript_clears_transcript_and_note():
    conn = _RuleConnection([("update learn_videos set transcript = null", ("lv-1",))])
    assert service.retry_learn_video_transcript(conn, "lv-1")["transcript_status"] == "awaiting"
    assert "transcript_note = null" in conn.cursor().executed[0][0]
    assert "transcript_attempts = 0" in conn.cursor().executed[0][0]


def test_update_learn_video_moves_category():
    conn = _RuleConnection([
        ("select id from categories where id = %s", ("cat-2",)),
        ("select id from learn_videos where id = %s", ("lv-1",)),
    ])
    service.update_learn_video(conn, "lv-1", category_id="cat-2")
    assert conn.cursor().executed[-1] == ("update learn_videos set category_id = %s where id = %s", ("cat-2", "lv-1"))


# --- Learn video transcript retries + manual paste (migration 039) ---

def test_submit_learn_video_transcript_player_error_with_attempts_left_is_retrying():
    conn = _RuleConnection([("update learn_videos set transcript", (1,))])
    result = service.submit_learn_video_transcript(conn, "lv-1", "", "video_player_error_transcript_unavailable")
    assert result["transcript_status"] == "retrying"


def test_submit_learn_video_transcript_player_error_on_last_attempt_is_unavailable():
    conn = _RuleConnection([("update learn_videos set transcript", (service.LEARN_VIDEO_MAX_TRANSCRIPT_ATTEMPTS,))])
    result = service.submit_learn_video_transcript(conn, "lv-1", "", "video_player_error_transcript_unavailable")
    assert result["transcript_status"] == "unavailable"


def test_submit_learn_video_transcript_no_captions_is_final_immediately():
    conn = _RuleConnection([("update learn_videos set transcript", (1,))])
    result = service.submit_learn_video_transcript(conn, "lv-1", "", "no_captions_available")
    assert result["transcript_status"] == "unavailable"


def test_learn_video_status_sql_has_retrying_state():
    conn = _QueryCapturingConnection()
    service.list_learn_videos(conn, transcript_status="retrying")
    query, params = conn.cursor().queries[0], None
    assert "then 'retrying'" in query


def test_normalize_pasted_transcript_strips_youtube_panel_timestamps():
    pasted = """0:00
0 seconds
so today we're going to talk about
0:04
4 seconds
the mental game in bowling
1:02
1 minute, 2 seconds
and how to stay positive
1:02:03
1 hour, 2 minutes, 3 seconds
last line"""
    assert service.normalize_pasted_transcript(pasted) == (
        "so today we're going to talk about the mental game in bowling and how to stay positive last line"
    )


def test_normalize_pasted_transcript_strips_inline_leading_timestamps():
    pasted = "0:00 so today we're going to\n0:04 talk about spares\n\n"
    assert service.normalize_pasted_transcript(pasted) == "so today we're going to talk about spares"


def test_normalize_pasted_transcript_leaves_plain_text_alone():
    text = "Keep your eyes on the arrows, not the pins. Breathe before every shot."
    assert service.normalize_pasted_transcript(text) == text


def test_normalize_pasted_transcript_keeps_numbers_inside_sentences():
    text = "Aim at board 10 and hit 3:1 ratio\nmove 2 boards left"
    assert service.normalize_pasted_transcript(text) == "Aim at board 10 and hit 3:1 ratio move 2 boards left"


def test_set_manual_learn_video_transcript_stores_cleaned_text_as_manual():
    conn = _RuleConnection([("update learn_videos set transcript", ("lv-1",))])
    text = "0:00\n" + "spare shooting tip " * 10
    result = service.set_manual_learn_video_transcript(conn, "lv-1", text)
    query, params = conn.cursor().executed[0]
    assert "transcript_source = 'manual'" in query
    assert "transcript_note = null" in query
    assert params[0] == ("spare shooting tip " * 10).strip()
    assert result["transcript_status"] == "ready"
    assert conn.committed


def test_set_manual_learn_video_transcript_rejects_too_short_paste():
    conn = _RuleConnection([])
    try:
        service.set_manual_learn_video_transcript(conn, "lv-1", "0:00\nhttps://youtu.be/abc")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "characters" in str(e)
    assert conn.cursor().executed == []


def test_set_manual_learn_video_transcript_missing_raises_lookup_error():
    conn = _RuleConnection([("update learn_videos set transcript", None)])
    try:
        service.set_manual_learn_video_transcript(conn, "missing", "word " * 50)
        assert False, "expected LookupError"
    except LookupError:
        pass


# --- Video articles (migration 040) ---

def test_list_articles_left_joins_products_and_learn_videos():
    """An inner join to products would hide every video article from the
    Articles review tab."""
    conn = _QueryCapturingConnection()
    service.list_articles(conn, status=None)
    query = conn.cursor().queries[0]
    assert "left join products p on p.id = pa.product_id" in query
    assert "left join learn_videos lv on lv.id = pa.learn_video_id" in query
    assert " join products p" not in query.replace("left join products p", "")
    assert "as article_kind" in query
    assert "coalesce(pags.started_at, lv.article_generation_started_at) as generation_started_at" in query


def test_get_article_left_joins_for_video_articles():
    conn = _QueryCapturingConnection()
    service.get_article(conn, "art-1")
    query = conn.cursor().queries[0]
    assert "left join products p" in query and "left join learn_videos lv" in query


def test_approve_video_article_slugs_its_title():
    db = {"product_articles": {"art-1": {"status": "pending", "slug": None, "learn_video_id": "lv-1",
                                         "title": "Three Mental-Game Habits That Add Pins"}}}
    conn = FakeConnection(db)
    result = service.approve_article(conn, "art-1", "al@example.com")
    assert result["slug"] == "three-mental-game-habits-that-add-pins"


def test_approve_video_article_dedupes_slug():
    db = {"product_articles": {
        "art-1": {"status": "pending", "slug": None, "learn_video_id": "lv-1", "title": "Spare Shooting 101"},
        "art-0": {"status": "approved", "slug": "spare-shooting-101", "learn_video_id": "lv-0", "title": "x"},
    }}
    conn = FakeConnection(db)
    assert service.approve_article(conn, "art-1", "al")["slug"] == "spare-shooting-101-2"


def test_queue_learn_video_article_generation_requires_transcript():
    conn = _RuleConnection([("select transcript from learn_videos where id = %s", ("",))])
    try:
        service.queue_learn_video_article_generation(conn, "lv-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "transcript" in str(e)


def test_queue_learn_video_article_generation_unknown_video():
    conn = _RuleConnection([("select transcript from learn_videos where id = %s", None)])
    try:
        service.queue_learn_video_article_generation(conn, "missing")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_queue_learn_video_article_generation_rejects_unknown_mode():
    try:
        service.queue_learn_video_article_generation(_RuleConnection([]), "lv-1", mode="everything")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "Unknown mode" in str(e)


def test_queue_learn_video_article_generation_invokes_with_learn_video_payload(monkeypatch):
    invoked = []

    class _FakeLambda:
        def invoke(self, **kwargs):
            invoked.append(kwargs)

    import types
    fake_boto3 = types.SimpleNamespace(client=lambda name: _FakeLambda())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("PRODUCT_ARTICLE_GENERATOR_FUNCTION_NAME", "gen-fn")
    conn = _RuleConnection([("select transcript from learn_videos where id = %s", ("a real transcript",))])

    result = service.queue_learn_video_article_generation(conn, "lv-1", mode="action_shot")

    assert result == {"queued": True, "learn_video_id": "lv-1", "mode": "action_shot"}
    assert invoked[0]["FunctionName"] == "gen-fn" and invoked[0]["InvocationType"] == "Event"
    assert json.loads(invoked[0]["Payload"]) == {
        "learn_video_id": "lv-1", "regenerate_text": False, "regenerate_images": True, "image_variants": ["action_shot"],
    }
    assert any("article_generation_started_at = now()" in e[0] for e in conn.cursor().executed)


def test_list_learn_videos_includes_article_status():
    conn = _QueryCapturingConnection()
    service.list_learn_videos(conn)
    query = conn.cursor().queries[0]
    assert "left join product_articles pa on pa.learn_video_id = lv.id" in query
    assert "pa.status as article_status" in query
    assert "lv.article_generation_started_at" in query


# --- Article social posts (migration 042) ---

_SOCIAL_ROW_COLUMNS = ["id", "slug", "status", "title", "hook", "performance_summary", "pros", "cons", "verdict",
                       "sections", "key_takeaways", "author_name", "product_name", "brand_name", "coverstock_type",
                       "video_channel_title", "article_kind"]


class _SocialCursor(_RuleCursor):
    @property
    def description(self):
        return [(c,) for c in _SOCIAL_ROW_COLUMNS]


class _SocialConnection(_RuleConnection):
    def __init__(self, rules):
        super().__init__(rules)
        self._cursor = _SocialCursor(rules)


def _ball_social_row(slug="storm-phaze-ii"):
    return ("art-1", slug, "approved", "Phaze II: The Benchmark", "Hook.", "Smooth and strong.", ["Strong mid"], ["Pricey"],
            "Buy it.", [], [], None, "Phaze II", "Storm", "solid", None, "product")


class _FakeSocialBedrock:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def invoke_model(self, **kwargs):
        self.calls.append(kwargs)
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)

        class _Body:
            def read(self_inner):
                return json.dumps({"content": [{"text": text}]}).encode()

        return {"body": _Body()}


_GOOD_POSTS = {"facebook": "FB post https://learn.bowlerdepot.com/articles/storm-phaze-ii/", "instagram": "IG\nlink in bio\n\n#bowling",
               "x": "Short post https://learn.bowlerdepot.com/articles/storm-phaze-ii/", "tiktok_hook": "Hook!", "tiktok_caption": "Cap #bowling"}


def test_x_post_length_counts_links_as_23():
    assert service.x_post_length("hi https://learn.bowlerdepot.com/articles/a-very-long-slug-indeed/") == 3 + 23


def test_fit_x_post_trims_prose_and_keeps_link():
    url = "https://learn.bowlerdepot.com/articles/storm-phaze-ii/"
    long_text = ("word " * 80).strip() + " " + url
    fitted = service._fit_x_post(long_text, url)
    assert fitted.endswith(url)
    assert service.x_post_length(fitted) <= service.X_MAX_CHARS
    assert "…" in fitted


def test_fit_x_post_leaves_short_post_alone():
    assert service._fit_x_post("short https://x.co/a", "https://x.co/a") == "short https://x.co/a"


def test_social_prompt_for_ball_article_uses_article_and_link_and_bans_prices():
    article = dict(zip(_SOCIAL_ROW_COLUMNS, _ball_social_row()))
    prompt = service.build_social_posts_prompt(article, "https://learn.bowlerdepot.com/articles/storm-phaze-ii/")
    assert "Storm Phaze II" in prompt and "Smooth and strong." in prompt and "Strong mid" in prompt
    assert "https://learn.bowlerdepot.com/articles/storm-phaze-ii/" in prompt
    assert "Never mention prices" in prompt
    assert "#Storm" in prompt
    for key in service.SOCIAL_POST_FIELDS:
        assert key + ":" in prompt


def test_social_prompt_without_url_uses_link_placeholder():
    article = dict(zip(_SOCIAL_ROW_COLUMNS, _ball_social_row(slug=None)))
    assert "{LINK}" in service.build_social_posts_prompt(article, None)


def test_social_prompt_for_partner_video_article_credits_author():
    row = list(_ball_social_row())
    row[-1] = "video"
    row[11] = "Brad and Kyle"
    row[9] = [{"heading": "Visualize", "body": "b"}]
    article = dict(zip(_SOCIAL_ROW_COLUMNS, row))
    prompt = service.build_social_posts_prompt(article, "https://x.co/a")
    assert "#bowlingtips" in prompt and "Visualize" in prompt and "Brad and Kyle" in prompt


def test_parse_social_posts_json_requires_all_fields():
    assert service.parse_social_posts_json("```json\n" + json.dumps(_GOOD_POSTS) + "\n```")["tiktok_hook"] == "Hook!"
    for bad in [{k: v for k, v in _GOOD_POSTS.items() if k != "x"}, dict(_GOOD_POSTS, facebook="  ")]:
        try:
            service.parse_social_posts_json(json.dumps(bad))
            assert False, "expected ValueError"
        except ValueError:
            pass


def test_generate_article_social_posts_stores_and_returns_url():
    conn = _SocialConnection([("from product_articles pa", _ball_social_row())])
    bedrock = _FakeSocialBedrock(_GOOD_POSTS)
    result = service.generate_article_social_posts(conn, "art-1", bedrock_client=bedrock, model_id="haiku")
    assert result["article_url"] == "https://learn.bowlerdepot.com/articles/storm-phaze-ii/"
    assert result["social_posts"]["facebook"].startswith("FB post")
    update = [e for e in conn.cursor().executed if e[0].startswith("update product_articles set social_posts")][0]
    assert json.loads(update[1][0]) == result["social_posts"]
    assert "social_posts_generated_at = now()" in update[0]
    assert conn.committed


def test_generate_article_social_posts_missing_article():
    conn = _SocialConnection([("from product_articles pa", None)])
    try:
        service.generate_article_social_posts(conn, "missing", bedrock_client=_FakeSocialBedrock(_GOOD_POSTS), model_id="m")
        assert False, "expected LookupError"
    except LookupError:
        pass


def test_update_article_social_posts_keeps_only_known_fields():
    conn = _RuleConnection([("update product_articles set social_posts", ("art-1",))])
    result = service.update_article_social_posts(conn, "art-1", {"facebook": " edited ", "evil": "x", "x": "post"})
    assert result["social_posts"] == {"facebook": "edited", "instagram": "", "x": "post", "tiktok_hook": "", "tiktok_caption": ""}


# --- Plotter estimator v3 (2026-10-04): 15lb RG/diff/mass bias, finish,
# highest price; plastic pinned to (1, 1) per Brunswick's Sept 2026 chart.

def _v3(**kw):
    return service.estimate_oil_motion(**kw)


def test_v3_plastic_is_pinned_to_one_one_even_with_a_performance_core():
    """Brunswick's Sept 2026 chart puts the Black Widow Spare+ (Black Widow
    core, plastic cover) at (1, 1) -- Al: "it looks like they pin the
    widow spare+ to the bottom left 1 & 1"."""
    spare_plus = _v3(coverstock_material="polyester_plastic", core_type="asymmetric", rg15=2.48, diff15=0.058,
                     mass_bias15=0.018, finish_category="polished", price=149.0)
    plain_spare = _v3(coverstock_material="polyester_plastic")
    assert spare_plus == plain_spare == {"oil": 1, "motion": 1, "basis": "plastic_pinned"}


def test_v3_uses_price_model_only_when_price_known():
    common = dict(coverstock_material="reactive_resin", coverstock_type="solid", core_type="asymmetric",
                  finish_category="dull", rg15=2.49, diff15=0.055, mass_bias15=0.015)
    assert _v3(**common)["basis"] == "no_price"
    assert _v3(**common, price=199.0)["basis"] == "price"
    assert _v3(**common, price=0)["basis"] == "no_price"


def test_v3_higher_price_means_more_oil_and_never_changes_motion():
    common = dict(coverstock_material="reactive_resin", coverstock_type="hybrid", core_type="asymmetric",
                  finish_category="dull", finish_grit=4000, rg15=2.50, diff15=0.050, mass_bias15=0.015)
    cheap, pricey = _v3(**common, price=110.0), _v3(**common, price=195.0)
    assert pricey["oil"] > cheap["oil"]
    assert pricey["motion"] == cheap["motion"] == _v3(**common)["motion"]


def test_v3_duller_finish_means_more_oil_and_smoother_motion():
    common = dict(coverstock_material="reactive_resin", coverstock_type="solid", core_type="symmetric",
                  rg15=2.50, diff15=0.045, price=170.0)
    polished, dull = _v3(**common, finish_category="polished"), _v3(**common, finish_category="dull")
    assert dull["oil"] >= polished["oil"]
    assert dull["motion"] < polished["motion"]


def test_v3_higher_differential_means_more_oil_and_motion():
    common = dict(coverstock_material="reactive_resin", coverstock_type="solid", core_type="symmetric",
                  finish_category="dull", finish_grit=4000, rg15=2.50)
    low, high = _v3(**common, diff15=0.020), _v3(**common, diff15=0.055)
    assert high["oil"] > low["oil"] and high["motion"] > low["motion"]


def test_v3_urethane_rates_smooth_like_the_chart():
    """Hammer Purple Pearl Urethane sits at motion 2 on the chart."""
    purple_pearl = _v3(coverstock_material="urethane", coverstock_type="pearl", core_type="symmetric",
                       finish_category="dull", rg15=2.65, diff15=0.015, price=149.95)
    assert purple_pearl["motion"] <= 4


def test_low_friction_reactive_sits_halfway_to_the_plastic_pin():
    """Al: "low friction reactive is between polyester and the furys
    reactive cover. so they should be down closer to a polyester ball"."""
    axe = dict(coverstock_material="reactive_resin", coverstock_type="pearl", finish_category="polished", price=134.95)
    as_reactive = _v3(**axe)
    for cover in ("Low Friction Reactive", "Turmoil LFP Reactive", "low-friction pearl"):
        lf = _v3(**axe, coverstock_name=cover)
        assert lf["basis"] == "low_friction"
        assert lf["oil"] == pytest.approx(1 + (as_reactive["oil"] - 1) / 2, abs=0.1 + 1e-9)
        assert lf["motion"] == pytest.approx(1 + (as_reactive["motion"] - 1) / 2, abs=0.1 + 1e-9)
    # An ordinary reactive cover name is untouched.
    assert _v3(**axe, coverstock_name="PK-26 Pearl Reactive") == as_reactive


def test_low_friction_rule_leaves_plastic_and_urethane_alone():
    assert _v3(coverstock_material="polyester_plastic", coverstock_name="Low Friction Poly")["basis"] == "plastic_pinned"
    assert _v3(coverstock_material="urethane", coverstock_name="Low Friction Urethane")["basis"] != "low_friction"


def test_v3_clamps_inputs_to_the_training_range():
    """Out-of-range specs (other brands' outliers) mustn't extrapolate."""
    common = dict(coverstock_material="reactive_resin", coverstock_type="solid", core_type="asymmetric",
                  finish_category="dull", finish_grit=4000, price=170.0)
    assert _v3(**common, rg15=2.30, diff15=0.090) == _v3(**common, rg15=2.462, diff15=0.058)
    specs = dict(rg15=2.50, diff15=0.050)
    assert _v3(**{**common, **specs, "price": 400.0}) == _v3(**{**common, **specs, "price": 194.95})


def test_v3_always_returns_in_range_values_with_no_inputs():
    result = _v3()
    assert 1 <= result["oil"] <= 16 and 1 <= result["motion"] <= 18


def test_v3_particle_keeps_oil_bonus():
    common = dict(coverstock_material="reactive_resin", coverstock_type="solid", core_type="symmetric",
                  finish_category="dull", finish_grit=4000, rg15=2.50, diff15=0.040)
    # Within one tenth: the bonus is added before rounding to 0.1.
    assert _v3(**common, has_particle=True)["oil"] == pytest.approx(
        min(16, _v3(**common)["oil"] + service.PLOTTER_PARTICLE_OIL_BONUS), abs=0.1 + 1e-9
    )


def test_v3_positions_are_to_one_tenth():
    """Migration 043 / runbook 6by -- Al: "can we make these accurate down
    to on tenth so that we can support zooming in on the motion plotter?"
    """
    seen_fractional = False
    for diff in (0.020, 0.031, 0.044, 0.052):
        for rg in (2.47, 2.51, 2.56):
            r = _v3(coverstock_material="reactive_resin", coverstock_type="solid", core_type="asymmetric",
                    finish_category="dull", finish_grit=4000, rg15=rg, diff15=diff, price=165.0)
            for v in (r["oil"], r["motion"]):
                assert isinstance(v, float) and round(v, 1) == v
                seen_fractional |= v != int(v)
    assert seen_fractional


def test_set_plotter_position_rounds_to_tenths():
    db = {"products": {"prod-1": {"id": "prod-1", "oil_rating": None, "motion_rating": None,
                                  "oil_motion_source": None}}}
    result = service.set_plotter_position(FakeConnection(db), "prod-1", 7.36, 12.04)
    assert (result["oil_rating"], result["motion_rating"]) == (7.4, 12.0)


def test_reestimate_plotter_positions_overwrites_estimated_fills_null_never_chart_or_manual():
    db = {
        "products": {
            # Stale v2 estimate -> recomputed with v3 from its 15lb SKU + price.
            "prod-1": {"id": "prod-1", "oil_rating": 13, "motion_rating": 16, "oil_motion_source": "estimated",
                       "core_type": "asymmetric", "coverstock_type": "solid", "coverstock_material": "reactive_resin",
                       "has_particle": False, "finish_category": "dull", "max_price": 199.0},
            # No position yet -> filled.
            "prod-4": {"id": "prod-4", "oil_rating": None, "motion_rating": None, "oil_motion_source": None,
                       "coverstock_material": "polyester_plastic", "has_particle": False},
            "prod-2": {"id": "prod-2", "oil_rating": 6, "motion_rating": 18, "oil_motion_source": "chart",
                       "core_type": "asymmetric", "coverstock_type": "solid", "coverstock_material": "reactive_resin",
                       "has_particle": False},
            "prod-3": {"id": "prod-3", "oil_rating": 9, "motion_rating": 17, "oil_motion_source": "manual",
                       "core_type": "asymmetric", "coverstock_type": "pearl", "coverstock_material": "reactive_resin",
                       "has_particle": False},
            "bag-1": {"id": "bag-1", "product_type": "bag", "oil_rating": None, "motion_rating": None},
        },
        "product_skus_plotter": [
            {"product_id": "prod-1", "weight_lbs": 14, "rg": 2.55, "differential": 0.040, "mass_bias": 0.010},
            {"product_id": "prod-1", "weight_lbs": 15, "rg": 2.49, "differential": 0.055, "mass_bias": 0.015},
        ],
    }
    conn = FakeConnection(db)
    expected = service.estimate_oil_motion(coverstock_material="reactive_resin", coverstock_type="solid",
                                           has_particle=False, core_type="asymmetric", finish_category="dull",
                                           rg15=2.49, diff15=0.055, mass_bias15=0.015, price=199.0)

    result = service.reestimate_plotter_positions(conn)

    assert (db["products"]["prod-1"]["oil_rating"], db["products"]["prod-1"]["motion_rating"]) == (expected["oil"], expected["motion"])
    assert (db["products"]["prod-4"]["oil_rating"], db["products"]["prod-4"]["motion_rating"]) == (1, 1)
    assert db["products"]["prod-4"]["oil_motion_source"] == "estimated"
    assert db["products"]["prod-2"]["oil_rating"] == 6 and db["products"]["prod-2"]["oil_motion_source"] == "chart"
    assert db["products"]["prod-3"]["oil_rating"] == 9 and db["products"]["prod-3"]["oil_motion_source"] == "manual"
    assert db["products"]["bag-1"]["oil_rating"] is None  # balls only
    assert result["products_considered"] == 2
    assert result["products_updated"] == 2
    assert result["products_newly_estimated"] == 1
    assert result["by_basis"] == {"price": 1, "plastic_pinned": 1}
    assert result["mean_oil_shift"] == pytest.approx(abs(expected["oil"] - 13))
    assert conn.committed


def test_reestimate_plotter_positions_no_op_when_nothing_estimated():
    db = {
        "products": {"prod-1": {"id": "prod-1", "oil_rating": 6, "motion_rating": 18, "oil_motion_source": "chart"}},
        "product_skus_plotter": [],
    }
    result = service.reestimate_plotter_positions(FakeConnection(db))
    assert result["products_considered"] == 0 and result["products_updated"] == 0


# --- In-store signage (migration 045, runbook 6cn) ---

def test_signage_running_job_goes_stale_after_twenty_minutes():
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
    fresh = {"status": "animating", "job_started_at": now - timedelta(minutes=5)}
    stale = {"status": "animating", "job_started_at": now - timedelta(minutes=25)}
    assert service.signage_effective_status(fresh, now) == "animating"
    assert service.signage_effective_status(stale, now) == "failed"
    assert service.signage_effective_status({"status": "ready", "job_started_at": None}, now) == "ready"
    assert service.signage_effective_status({}, now) == "idle"


# --- Announcement posts + images (migration 048, runbook 6dd) -----------

def _announce_product(description="The Vexed Variant pairs the DynamiCore with an HK22 pearl cover.",
                      url=None, product_type="ball"):
    import datetime
    return ("p-1", "Vexed Variant", "Radical", product_type, "current", description, "HK22 Pearl",
            "reactive_resin", "pearl", None, datetime.datetime(2026, 10, 13), "Vexed", "symmetric", url, None,
            {"weight_lbs": 15, "rg": 2.49, "differential": 0.046, "mass_bias": None})


def _announce_dict(**kw):
    keys = ("product_id", "name", "brand", "product_type", "status", "description", "coverstock_name",
            "coverstock_material", "coverstock_type", "release_date", "created_at", "core_name", "core_type",
            "bowlerdepot_url", "article_status", "reference_sku")
    return dict(zip(keys, _announce_product(**kw)))


def test_announcement_prompt_links_the_bowlerdepot_listing_when_there_is_one():
    p = service.build_announcement_posts_prompt(_announce_dict(url="https://www.bowlerdepot.com/radical-vexed-variant/"))
    assert "https://www.bowlerdepot.com/radical-vexed-variant/" in p
    assert "DynamiCore" in p and "RG 2.49" in p and "Never mention prices" in p and "nobody has thrown it yet" in p


def test_announcement_prompt_without_a_listing_says_coming_soon_and_no_link():
    # Al: "BowlerDepot product page if available or just no link with coming soon".
    p = service.build_announcement_posts_prompt(_announce_dict(url=None))
    assert "coming soon" in p.lower() and "do NOT include any link" in p and "{LINK}" not in p


def test_generate_announcement_posts_needs_a_description():
    conn = _RuleConnection([("from products p", _announce_product(description="  "))])
    try:
        service.generate_product_announcement_posts(conn, "p-1", bedrock_client=_FakeSocialBedrock(_GOOD_POSTS), model_id="m")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "no manufacturer description" in str(e)


def test_generate_announcement_posts_stores_posts_and_link():
    conn = _RuleConnection([("from products p", _announce_product(url="https://www.bowlerdepot.com/x/")),
                            ("from product_announcements", None)])
    bedrock = _FakeSocialBedrock(_GOOD_POSTS)
    out = service.generate_product_announcement_posts(conn, "p-1", bedrock_client=bedrock, model_id="haiku")
    upsert = [e for e in conn.cursor().executed if e[0].startswith("insert into product_announcements")][0]
    assert "social_posts" in upsert[0] and "link_url" in upsert[0]
    assert json.loads(upsert[1][1])["facebook"].startswith("FB post") and upsert[1][2] == "https://www.bowlerdepot.com/x/"
    assert conn.committed and out["has_description"] and out["ball"] == "Radical Vexed Variant"


def test_queue_announcement_images_refuses_without_description():
    conn = _RuleConnection([("from products p", _announce_product(description=None)),
                            ("from product_announcements", None)])
    try:
        service.queue_announcement_images(conn, "p-1")
        assert False, "expected ValueError"
    except ValueError as e:
        assert "description" in str(e)


def test_stale_announcement_image_job_shows_failed():
    import datetime
    started = datetime.datetime(2026, 10, 13, 12, 0, tzinfo=datetime.timezone.utc)
    row = (None, None, None, None, "generating", started, None, None, None, None, started)
    conn = _RuleConnection([("from products p", _announce_product()), ("from product_announcements", row)])
    d = service.get_product_announcement(conn, "p-1", now=started + datetime.timedelta(minutes=30))
    assert d["image_status"] == "failed" and "didn't finish" in d["image_error"]


def test_new_balls_list_excludes_approved_articles():
    conn = _RuleConnection([("from products p", [])])
    conn.cursor().fetchall = lambda: []
    service.list_new_balls_for_social(conn, 30)
    q, params = conn.cursor().executed[0]
    assert "pa.status::text <> 'approved'" in q and "p.status = 'current'" in q and params == (30,)


def test_drilled_price_is_listing_plus_50_04_rounded_to_cents():
    # Runbook 6di: "$50.04 more than the bowlerdepot.com price". 199.95 + 50.04
    # is 249.98999... in floating point; rounded so it equals a rendered MP4's
    # numeric(10,2) mp4_price (otherwise admin would flag every MP4 stale).
    from decimal import Decimal
    conn = _RuleConnection([
        ("from product_articles pa", ("a1", "p1", "hammer-reckoning", "approved", None, None)),
        ("from article_signage", None),
        ("from product_price_sources", (Decimal("199.95"),)),
    ])
    d = service.get_article_signage(conn, "a1")
    assert service.SIGNAGE_DRILLING_UPCHARGE == 50.04 and d["drilled_price"] == 249.99


# --- Partner API access management (runbook 6eg) ---

import hashlib as _hashlib  # noqa: E402
import json as _json  # noqa: E402


class _FakeSecrets:
    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, keys=None):
        self.value = None if keys is None else _json.dumps({"keys": keys})
        self.puts = 0

    def get_secret_value(self, SecretId):
        if self.value is None:
            raise self.exceptions.ResourceNotFoundException()
        return {"SecretString": self.value}

    def put_secret_value(self, SecretId, SecretString):
        self.value = SecretString
        self.puts += 1

    def keys(self):
        return _json.loads(self.value)["keys"]


class _PartnerCursor:
    """Just enough of partner_api_partners for the service functions."""

    def __init__(self, rows):
        self.rows, self._result, self.rowcount = rows, None, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _tuple(self, name):
        r = self.rows[name]
        return tuple(r.get(c) for c in service._PARTNER_COLUMNS)

    def execute(self, sql, params=None):
        q = " ".join(sql.split()).lower()
        if q.startswith("select") and "where name = %s" in q:
            self._result = [self._tuple(params[0])] if params[0] in self.rows else []
        elif q.startswith("select"):
            self._result = [self._tuple(n) for n in sorted(self.rows, key=str.lower)]
        elif q.startswith("insert") and "contact, notes, key_last4" in q:  # create
            name, contact, notes, last4, by = params
            r = self.rows.setdefault(name, {"name": name, "created_at": "now", "created_by": by})
            r.update(key_last4=last4, revoked_at=None, revoked_by=None)
            r["contact"] = contact or r.get("contact")
            r["notes"] = notes or r.get("notes")
        elif q.startswith("insert") and "rotated_at" in q:  # rotate
            name, last4, _created_by, by = params
            self.rows.setdefault(name, {"name": name}).update(key_last4=last4, rotated_at="now", rotated_by=by)
        elif q.startswith("insert") and "revoked_at" in q:  # revoke
            name, by = params
            self.rows.setdefault(name, {"name": name}).update(revoked_at="now", revoked_by=by)
        elif q.startswith("update partner_api_partners set contact"):
            contact, notes, name = params
            self.rowcount = 1 if name in self.rows else 0
            if self.rowcount:
                self.rows[name].update(contact=contact, notes=notes)
        else:
            raise AssertionError(f"unexpected SQL: {q}")

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return self._result


class _PartnerConn:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else {}
        self.commits = 0

    def cursor(self):
        return _PartnerCursor(self.rows)

    def commit(self):
        self.commits += 1


def test_create_partner_writes_the_authorizers_secret_shape_and_returns_the_key_once():
    sm, conn = _FakeSecrets({"drilld": "h1"}), _PartnerConn()
    out = service.create_partner(conn, sm, "Virtue_Bowling_Supply", contact="Jane", notes="pro shop", created_by="al@x")
    key = out["key"]
    assert key.startswith("biq_partner_") and out["status"] == "active" and out["key_last4"] == key[-4:]
    # Same format the script writes; only the hash is stored, drilld untouched.
    assert sm.keys() == {"drilld": "h1", "Virtue_Bowling_Supply": _hashlib.sha256(key.encode()).hexdigest()}
    assert key not in _json.dumps(conn.rows) and key not in sm.value
    assert conn.rows["Virtue_Bowling_Supply"]["created_by"] == "al@x"


def test_create_partner_rejects_bad_names_and_existing_active_partners():
    sm, conn = _FakeSecrets({"drilld": "h1"}), _PartnerConn()
    for bad in ("", "a", "has space", "x" * 65, "semi;colon"):
        try:
            service.create_partner(conn, sm, bad)
            assert False, bad
        except ValueError:
            pass
    try:
        service.create_partner(conn, sm, "drilld")
        assert False
    except ValueError as e:
        assert "Rotate" in str(e)
    assert sm.puts == 0  # nothing written on a rejected request


def test_rotate_replaces_the_hash_and_revoke_removes_it():
    sm, conn = _FakeSecrets({"drilld": "old"}), _PartnerConn({"drilld": {"name": "drilld"}})
    out = service.rotate_partner_key(conn, sm, "drilld", rotated_by="al@x")
    assert sm.keys()["drilld"] == _hashlib.sha256(out["key"].encode()).hexdigest() != "old"
    assert conn.rows["drilld"]["rotated_by"] == "al@x"
    rev = service.revoke_partner(conn, sm, "drilld", revoked_by="al@x")
    assert sm.keys() == {} and rev["status"] == "revoked" and conn.rows["drilld"]["revoked_by"] == "al@x"
    for fn in (service.rotate_partner_key, service.revoke_partner):
        try:
            fn(conn, sm, "drilld")
            assert False
        except LookupError:
            pass


def test_revoked_partner_can_be_issued_a_key_again():
    sm = _FakeSecrets({})
    conn = _PartnerConn({"acme": {"name": "acme", "revoked_at": "then", "revoked_by": "al@x", "notes": "old note"}})
    out = service.create_partner(conn, sm, "acme")
    assert "acme" in sm.keys() and conn.rows["acme"]["revoked_at"] is None and conn.rows["acme"]["notes"] == "old note"
    assert out["status"] == "active"


def test_list_partners_status_comes_from_the_secret_and_includes_script_issued_names():
    sm = _FakeSecrets({"drilld": "h1", "from_script": "h2"})
    conn = _PartnerConn({"drilld": {"name": "drilld"}, "gone": {"name": "gone", "revoked_at": "then"}})
    rows = service.list_partners(conn, sm)
    assert [(r["name"], r["status"]) for r in rows] == [("drilld", "active"), ("from_script", "active"), ("gone", "revoked")]


def test_list_partners_when_the_secret_does_not_exist_yet():
    assert service.list_partners(_PartnerConn({"x1": {"name": "x1"}}), _FakeSecrets(None))[0]["status"] == "revoked"


def test_update_partner_details_edits_contact_and_notes_only():
    conn = _PartnerConn({"drilld": {"name": "drilld", "key_last4": "abcd"}})
    out = service.update_partner_details(conn, "drilld", contact="Bob", notes="")
    assert out["contact"] == "Bob" and out["notes"] is None and out["key_last4"] == "abcd"
    try:
        service.update_partner_details(conn, "nobody", contact="x")
        assert False
    except LookupError:
        pass


class _FakeLogs:
    def __init__(self, results, statuses=("Running", "Complete")):
        self.results, self.statuses, self.started = results, list(statuses), None

    def start_query(self, **kw):
        self.started = kw
        return {"queryId": "q1"}

    def get_query_results(self, queryId):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"status": status, "results": self.results if status == "Complete" else []}


def _row(partner, status, calls, day, last):
    return [{"field": "partner", "value": partner}, {"field": "status", "value": status},
            {"field": "calls", "value": str(calls)}, {"field": "day", "value": day}, {"field": "last_at", "value": last}]


def test_partner_usage_sums_calls_and_errors_by_window():
    import time as _time
    from datetime import datetime, timezone

    today = datetime.fromtimestamp((int(_time.time()) // 86400) * 86400, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
    old = datetime.fromtimestamp((int(_time.time()) // 86400 - 20) * 86400, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000")
    logs = _FakeLogs([
        _row("drilld", "200", 10, today, today[:10] + " 12:00:00.000"),
        _row("drilld", "429", 2, today, today[:10] + " 13:00:00.000"),
        _row("drilld", "200", 5, old, old[:10] + " 09:00:00.000"),
        _row("?", "200", 3, today, today),  # calls with no partner context are ignored
    ])
    usage = service.partner_usage(logs, sleep=lambda s: None)
    assert usage == {"drilld": {"last_call_at": today[:10] + "T13:00:00+00:00",
                                "calls_7d": 12, "calls_30d": 17, "errors_7d": 2, "errors_30d": 2}}
    assert logs.started["logGroupName"] == "/aws/lambda/bowling-scraper-partner-api"
    assert "parse @message" in logs.started["queryString"]


def test_partner_usage_times_out_instead_of_hanging():
    try:
        service.partner_usage(_FakeLogs([], statuses=("Running",)), timeout_seconds=3, sleep=lambda s: None)
        assert False
    except TimeoutError:
        pass


# --- Oil pattern catalog (runbook 6ej) ---

_ELITE48 = os.path.join(os.path.dirname(__file__), "fixtures", "pattern_elite48.json")


def _elite48_row(**over):
    with open(_ELITE48) as f:
        p = json.load(f)
    base = {c: None for c in service.PATTERN_COLUMNS}
    base.update(p, id="p1", review_status="pending", published=False, upload_key="patterns/p1/sheet.pdf")
    base.update(over)
    return base


class _PCur:
    def __init__(self, log, returning=None):
        self.log, self.returning, self.rowcount = log, returning, 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()).lower(), params))

    def fetchone(self):
        return (self.returning,)

    def fetchall(self):
        return []


class _PConn:
    def __init__(self, returning="p1"):
        self.log, self.returning, self.commits = [], returning, 0

    def cursor(self):
        return _PCur(self.log, self.returning)

    def commit(self):
        self.commits += 1


def test_approve_pattern_publishes_with_computed_fields(monkeypatch):
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row())
    monkeypatch.setattr(service, "get_pattern", lambda conn, pid, s3=None: {"id": pid})
    conn = _PConn()
    service.approve_pattern(conn, "p1", resolved_by="al@x")
    writes = [p for q, p in conn.log if q.startswith("update oil_patterns set steps")]
    assert writes, conn.log
    stored = writes[0]
    board_totals = json.loads(stored[1])
    assert board_totals["forward_ul"][19] == 450 and board_totals["reverse_ul"][19] == 650
    assert any("review_status = 'approved', published = true" in q for q, _ in conn.log)


def test_approve_pattern_is_blocked_by_failing_checks(monkeypatch):
    bad = _elite48_row()
    bad["steps"][2]["loads"] = 3
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: bad)
    conn = _PConn()
    try:
        service.approve_pattern(conn, "p1", resolved_by="al@x")
        assert False
    except ValueError as e:
        assert "Fix these before approving" in str(e) and "Crossed should be" in str(e)
    assert not any("approved" in q for q, _ in conn.log)


def test_update_refuses_to_break_a_live_pattern_but_saves_pending_ones(monkeypatch):
    monkeypatch.setattr(service, "get_pattern", lambda conn, pid, s3=None: {"id": pid})
    broken_steps = _elite48_row()["steps"]
    broken_steps[0]["loads"] = 9
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row(review_status="approved", published=True))
    try:
        service.update_pattern(_PConn(), "p1", {"steps": broken_steps})
        assert False
    except ValueError as e:
        assert "live" in str(e)
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row())
    conn = _PConn()
    service.update_pattern(conn, "p1", {"steps": broken_steps, "not_a_field": 1})
    assert conn.commits == 1 and not any("not_a_field" in q for q, _ in conn.log)


def test_reject_pattern_unpublishes(monkeypatch):
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row(review_status="approved", published=True))
    monkeypatch.setattr(service, "get_pattern", lambda conn, pid, s3=None: {"id": pid})
    conn = _PConn()
    service.reject_pattern(conn, "p1", resolved_by="al@x", note="  wrong sheet ")
    q, params = conn.log[-1]
    assert "review_status = 'rejected', published = false" in q and params == ("al@x", "wrong sheet", "p1")


def test_create_pattern_upload_needs_a_pdf_and_gives_a_presigned_put(monkeypatch):
    monkeypatch.setenv("PATTERN_SHEETS_BUCKET", "sheets")

    class S3:
        def generate_presigned_url(self, op_name, Params, ExpiresIn):
            return f"https://s3/{op_name}/{Params['Bucket']}/{Params['Key']}?ct={Params.get('ContentType')}"

    try:
        service.create_pattern_upload(_PConn(), S3(), "sheet.png")
        assert False
    except ValueError:
        pass
    out = service.create_pattern_upload(_PConn(returning="abc"), S3(), "Elite48.pdf", created_by="al@x")
    assert out["pattern_id"] == "abc"
    assert out["upload_url"] == "https://s3/put_object/sheets/patterns/abc/sheet.pdf?ct=application/pdf"


def test_queue_pattern_extraction_invokes_the_reader(monkeypatch):
    monkeypatch.setenv("PATTERN_INGEST_FUNCTION_NAME", "ingest-fn")
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row())
    calls = []

    class L:
        def invoke(self, **kw):
            calls.append(kw)

    out = service.queue_pattern_extraction(_PConn(), L(), "p1")
    assert out == {"queued": True, "pattern_id": "p1"}
    assert calls[0]["InvocationType"] == "Event" and json.loads(calls[0]["Payload"]) == {"pattern_id": "p1"}
    monkeypatch.setattr(service, "_load_pattern", lambda conn, pid: _elite48_row(review_status="approved"))
    try:
        service.queue_pattern_extraction(_PConn(), L(), "p1")
        assert False
    except ValueError:
        pass


def test_list_patterns_filters_sort_and_paging():
    """Runbook 6ev: filters, the sort dict, paging and tab counts for the
    oil pattern list (unknown band/sort values fall back safely)."""
    executed = []

    class Cur:
        def __init__(self):
            self.n = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(sql.split()), list(params or [])))

        def fetchall(self):
            sql = executed[-1][0]
            if "count(*) over ()" in sql:
                return [("11111111-1111-1111-1111-111111111111", "Big Ben", None, "challenge", "Landmark Patterns", "kegel",
                         "current", 44, 24.7, 7.33, 39, "pending", False, "Not bulk-approved: forward drop brush", "ready",
                         None, None, 9377, 37)]
            if "group by review_status" in sql:
                return [("pending", 137), ("approved", 1202)]
            return [("Landmark Patterns", 12)]

        def fetchone(self):
            return (28, 58, 5.25, 37.89, 1.0, 23.0)

    class Conn:
        def cursor(self):
            return Cur()

    out = service.list_patterns(Conn(), review_status="pending", source="kegel", length="long", oil="medium",
                                ratio="house", flag="forward_drop", sort="volume", limit=50, offset=100)
    main_sql, main_params = executed[0]
    assert "source = %s" in main_sql and "review_status = %s" in main_sql
    assert "length_feet >= 45" in main_sql and "volume_ml >= 22 and volume_ml <= 28" in main_sql and "ratio >= 7" in main_sql
    # The LIKE text is a parameter: a literal % in the SQL breaks psycopg2.
    assert "%forward drop brush%" in main_params and "%forward" not in main_sql
    assert all("%" not in sql.replace("%s", "") for sql, _ in service._PATTERN_FLAGS.values())
    assert "order by volume_ml desc nulls last" in main_sql and main_params[-2:] == [50, 100]
    # Tab counts ignore the status tab but keep the other filters.
    count_sql, count_params = executed[1]
    assert "review_status = %s" not in count_sql and "source = %s" in count_sql and "pending" not in count_params
    assert out["total"] == 37 and out["counts"] == {"pending": 137, "approved": 1202, "rejected": 0}
    assert out["items"][0]["ratio"] == 7.33 and out["series"] == [{"series": "Landmark Patterns", "count": 12}]

    executed.clear()
    service.list_patterns(Conn(), length="huge", sort="nonsense; drop table", limit=9999)
    sql, params = executed[0]
    assert "huge" not in sql and "drop table" not in sql and "review_status = 'pending') desc" in sql
    assert params[-2] == service.PATTERN_LIST_MAX_LIMIT


def test_list_patterns_slider_ranges():
    """Runbook 6ew: inclusive min/max ranges, and the data's own bounds
    for the sliders."""
    executed = []

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(sql.split()), list(params or [])))

        def fetchall(self):
            return []

        def fetchone(self):
            return (28, 58, 5.25, 37.89, 1.0, 23.0)

    class Conn:
        def cursor(self):
            return Cur()

    out = service.list_patterns(Conn(), length_min=40, length_max=44, oil_min=20.5, ratio_max=4)
    sql, params = executed[0]
    assert "length_feet >= %s" in sql and "length_feet <= %s" in sql and "volume_ml >= %s" in sql and "ratio <= %s" in sql
    assert "volume_ml <= %s" not in sql and params[:4] == [40.0, 44.0, 20.5, 4.0]
    assert out["ranges"] == {"length": {"min": 28.0, "max": 58.0}, "oil": {"min": 5.25, "max": 37.89},
                             "ratio": {"min": 1.0, "max": 23.0}}


def test_approved_video_listing_is_the_transcript_queue_order():
    """Runbook 6fa: the Pi walks GET /video-candidates?status=approved 25 a
    run; new balls' videos go first, confidence ranks high>medium>low
    (not the text order), and other statuses keep the old default."""
    seen = []

    class Cur:
        description = []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append(" ".join(sql.split()))

        def fetchall(self):
            return []

    class Conn:
        def cursor(self):
            return Cur()

    service.list_video_candidates(Conn(), status="approved")
    assert "p.release_date >= current_date - 90" in seen[-1]
    assert "when 'high' then 0 when 'medium' then 1 when 'low' then 2" in seen[-1]
    service.list_video_candidates(Conn(), status="pending")
    assert seen[-1].endswith("order by pv.match_confidence asc, pv.created_at asc, pv.id asc limit %s offset %s")
    service.list_video_candidates(Conn(), status="approved", sort="published_desc")
    assert "order by pv.published_at desc" in seen[-1]


def test_off_brand_site_filter():
    """Runbook 6fd: current balls whose page discovery hasn't seen for 14+
    days (or never) -- surfaced for review, never auto-retired."""
    where, params = service._build_products_where(off_brand_site=True)
    flat = " ".join(where.split())
    assert "p.status = 'current'" in flat
    assert "not exists (select 1 from discovered_urls du where du.url = p.url" in flat
    assert f"interval '{service.OFF_BRAND_SITE_DAYS} days'" in flat and params == []
    assert "discovered_urls" not in service._build_products_where()[0]


def test_review_item_can_retire_a_ball_but_only_with_a_real_status():
    plan = service.build_update_plan("status", "Retired")
    assert plan == {"table": "products", "column": "status", "value": "retired", "where": {}}
    import pytest
    with pytest.raises(ValueError):
        service.build_update_plan("status", "discontinued")


# --- Runbook 6fs: status override (migration 059) -----------------------------

class _RecordingCursor:
    def __init__(self, row=("retired", "retired")):
        self.sql, self.row = [], row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, q, params=()):
        self.sql.append((" ".join(q.split()), params))

    def fetchone(self):
        return self.row


class _RecordingConn:
    def __init__(self, cur):
        self.cur, self.committed = cur, False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True


def test_approving_a_status_review_item_sets_the_override_too():
    # Al: "identity are discontinued limited releases" -- a person's
    # 'retired' must survive the next re-scrape, which reads the brand site.
    cur = _RecordingCursor()
    service.execute_update_plan(cur, "p1", service.build_update_plan("status", "retired"))
    q, params = cur.sql[0]
    assert "status_override = %s" in q and params == ("retired", "retired", "p1")


def test_other_product_fields_are_unchanged_single_column_updates():
    cur = _RecordingCursor()
    service.execute_update_plan(cur, "p1", service.build_update_plan("color", "Teal"))
    assert cur.sql[0] == ("update products set color = %s, updated_at = now() where id = %s", ("Teal", "p1"))


def test_set_status_override_sets_and_clears():
    cur = _RecordingCursor()
    conn = _RecordingConn(cur)
    out = service.set_status_override(conn, "p1", "retired", "discontinued limited release")
    assert out == {"product_id": "p1", "status": "retired", "status_override": "retired"} and conn.committed
    assert cur.sql[0][1] == ("retired", "retired", "discontinued limited release", "p1")
    cur = _RecordingCursor(row=("retired", None))
    service.set_status_override(_RecordingConn(cur), "p1", None)
    assert "status_override = null" in cur.sql[0][0]


def test_set_status_override_rejects_bad_status_and_unknown_product():
    import pytest
    with pytest.raises(ValueError):
        service.set_status_override(_RecordingConn(_RecordingCursor()), "p1", "archived")
    with pytest.raises(LookupError):
        service.set_status_override(_RecordingConn(_RecordingCursor(row=None)), "p1", "retired")


# --- Runbook 6gq: brand-art previews ---------------------------------------

class _ArtCur:
    def __init__(self, conn): self.conn = conn
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, q, params=()): self.conn.queries.append((q, params))
    def fetchone(self): return self.conn.row


class _ArtConn:
    def __init__(self, row):
        self.row, self.queries, self.commits, self.rollbacks = row, [], 0, 0
    def cursor(self): return _ArtCur(self)
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1


class _ArtS3:
    def __init__(self, fail=False): self.fail, self.copies, self.deletes = fail, [], []
    def copy_object(self, **kw):
        if self.fail:
            raise RuntimeError("AccessDenied")
        self.copies.append((kw["CopySource"]["Key"], kw["Key"], kw["CacheControl"]))
    def delete_object(self, **kw): self.deletes.append(kw["Key"])


_PREVIEW_ROW = ("hero", "brand-art/hammer/preview/hero-1-20261115130509.webp",
                "brand-art/hammer/preview/hero-1-16x9-20261115130509.webp", {"slug": "hammer"}, "Hammer")


def test_approving_a_brand_art_preview_publishes_both_sizes_and_clears_the_cdn(monkeypatch):
    monkeypatch.setenv("IMAGE_BUCKET", "img-bucket")
    monkeypatch.setenv("IMAGE_CDN_DISTRIBUTION_ID", "E123")
    monkeypatch.setattr(service, "get_brand_store", lambda conn, tid: {"task_id": tid})
    invalidations = []

    class CF:
        def create_invalidation(self, **kw): invalidations.append(kw["InvalidationBatch"]["Paths"]["Items"])

    conn, s3 = _ArtConn(_PREVIEW_ROW), _ArtS3()
    assert service.approve_brand_art_preview(conn, "t1", "hero-1", s3=s3, cloudfront=CF()) == {"task_id": "t1"}
    assert s3.copies == [(_PREVIEW_ROW[1], "brand-art/hammer/hero-1.webp", "public, max-age=3600"),
                         (_PREVIEW_ROW[2], "brand-art/hammer/hero-1-16x9.webp", "public, max-age=3600")]
    update_sql, update_params = conn.queries[1]
    assert "input_hash = preview_input_hash" in update_sql and "preview_image_key = null" in update_sql
    assert update_params[:2] == ("brand-art/hammer/hero-1.webp", "brand-art/hammer/hero-1-16x9.webp")
    assert conn.commits == 1 and invalidations == [["/brand-art/hammer/*"]]
    assert s3.deletes == [_PREVIEW_ROW[1], _PREVIEW_ROW[2]]


def test_a_failed_copy_leaves_the_preview_waiting(monkeypatch):
    monkeypatch.setenv("IMAGE_BUCKET", "img-bucket")
    conn, s3 = _ArtConn(_PREVIEW_ROW), _ArtS3(fail=True)
    with pytest.raises(RuntimeError):
        service.approve_brand_art_preview(conn, "t1", "hero-1", s3=s3)
    assert conn.rollbacks == 1 and conn.commits == 0 and s3.deletes == []


def test_approve_or_reject_without_a_preview_is_a_conflict(monkeypatch):
    monkeypatch.setenv("IMAGE_BUCKET", "img-bucket")
    with pytest.raises(ValueError):
        service.approve_brand_art_preview(_ArtConn(("hero", None, None, {}, "Hammer")), "t1", "hero-1", s3=_ArtS3())
    with pytest.raises(LookupError):
        service.reject_brand_art_preview(_ArtConn(None), "t1", "hero-9", s3=_ArtS3())


def test_rejecting_a_preview_keeps_its_input_hash_so_it_isnt_redrawn(monkeypatch):
    monkeypatch.setenv("IMAGE_BUCKET", "img-bucket")
    monkeypatch.setattr(service, "get_brand_store", lambda conn, tid: {"task_id": tid})
    conn, s3 = _ArtConn(_PREVIEW_ROW), _ArtS3()
    service.reject_brand_art_preview(conn, "t1", "hero-1", s3=s3)
    update_sql = conn.queries[1][0]
    assert "preview_image_key = null" in update_sql and "preview_input_hash" not in update_sql
    assert "image_key = " not in update_sql.replace("preview_image_key", "")
    assert s3.copies == [] and s3.deletes == [_PREVIEW_ROW[1], _PREVIEW_ROW[2]]


# --- Runbook 6gs: live brand-art URLs carry ?v=<generated_at> ---

def test_art_url_adds_version_from_generated_at():
    """The live key is stable and served with max-age=3600, so without a
    version the browser kept the pre-Approve image for up to an hour."""
    import datetime

    when = datetime.datetime(2026, 12, 22, 21, 7, 33, tzinfo=datetime.timezone.utc)
    url = service._art_url("brand-art/storm/hero-1.webp", when)
    assert url == f"{service.ART_BASE_URL}/brand-art/storm/hero-1.webp?v={int(when.timestamp())}"


def test_art_url_version_changes_when_redrawn():
    import datetime

    a = service._art_url("brand-art/storm/hero-1.webp", datetime.datetime(2026, 11, 19, tzinfo=datetime.timezone.utc))
    b = service._art_url("brand-art/storm/hero-1.webp", datetime.datetime(2026, 12, 22, tzinfo=datetime.timezone.utc))
    assert a != b


def test_art_url_without_version_or_key():
    assert service._art_url("brand-art/hammer/preview/hero-1-20261222184741.webp") == \
        f"{service.ART_BASE_URL}/brand-art/hammer/preview/hero-1-20261222184741.webp"
    assert service._art_url(None) is None
    assert service._art_url(None, 123) is None
