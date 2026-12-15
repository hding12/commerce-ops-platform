"""主图使用记录的轻量投影。只在升级时解析历史计划，不修改原始证据。"""

HERO_USAGE_MIGRATION = (
    """CREATE TABLE hero_usage_plans (
        plan_id TEXT PRIMARY KEY REFERENCES published_content_plans(plan_id),
        product_key TEXT NOT NULL,
        source_order INTEGER NOT NULL,
        account_key TEXT NOT NULL,
        hero_version_id TEXT NOT NULL,
        status TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        rows_json TEXT NOT NULL CHECK(json_valid(rows_json) AND json_type(rows_json)='array')
    ) STRICT""",
    # Keep the old plan and row ordering, including ties in verified_at. The correlated
    # aggregate builds one compact array at a time, never a Python list of snapshots.
    """INSERT INTO hero_usage_plans
       SELECT p.plan_id, json_extract(p.plan_json,'$.product_key'), p.rowid, p.account_key,
              json_extract(p.plan_json,'$.hero_version_id'), p.state,
              json_extract(p.plan_json,'$.confirmed_at'),
              (SELECT json_group_array(json_object(
                  'external_ids',json_extract(r.value,'$.external_ids'),
                  'listing_keys',json_extract(r.value,'$.listing_keys'),
                  'status',json_extract(r.value,'$.status'),
                  'updated_at',json_extract(r.value,'$.updated_at')))
               FROM json_each(p.plan_json,'$.rows') AS r)
       FROM published_content_plans AS p
       WHERE p.state <> 'PREVIEW' AND json_extract(p.plan_json,'$.schema')='channel.hero_update.v1'""",
    "CREATE INDEX hero_usage_by_product ON hero_usage_plans(product_key, source_order)",
)
