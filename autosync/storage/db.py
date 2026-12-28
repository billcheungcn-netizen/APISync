import sqlite3
from contextlib import contextmanager

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS secrets_vault(secret_key TEXT PRIMARY KEY,nonce_b64 TEXT NOT NULL,ciphertext_b64 TEXT NOT NULL,aad_json TEXT NOT NULL,fingerprint TEXT,updated_at INTEGER);
CREATE TABLE IF NOT EXISTS upstream_tokens(upstream_code TEXT,upstream_group TEXT,source TEXT,upstream_token_id INTEGER,token_name TEXT,secret_ref TEXT,status TEXT,last_verified_at INTEGER,created_at INTEGER DEFAULT(unixepoch()),PRIMARY KEY(upstream_code,upstream_group),UNIQUE(upstream_code,upstream_token_id));
CREATE TABLE IF NOT EXISTS managed_channels(upstream_code TEXT,upstream_group TEXT,local_group TEXT UNIQUE,local_channel_id INTEGER UNIQUE,local_channel_name TEXT,local_channel_tag TEXT,key_revision TEXT,status TEXT,missing_group_streak INTEGER DEFAULT 0,last_models_json TEXT DEFAULT '{}',model_miss_counts_json TEXT DEFAULT '{}',remove_events_24h_json TEXT DEFAULT '[]',updated_at INTEGER DEFAULT(unixepoch()),PRIMARY KEY(upstream_code,upstream_group));
CREATE TABLE IF NOT EXISTS managed_option_keys(option_name TEXT,option_key TEXT,upstream_code TEXT,origin TEXT,expected TEXT,updated_at INTEGER,PRIMARY KEY(option_name,option_key));
CREATE TABLE IF NOT EXISTS price_baselines(upstream_code TEXT,entity_type TEXT,upstream_origin_key TEXT,current_local_key TEXT,payload_json TEXT,updated_at INTEGER,PRIMARY KEY(upstream_code,entity_type,upstream_origin_key));
CREATE TABLE IF NOT EXISTS alias_history(id INTEGER PRIMARY KEY,upstream_code TEXT,entity_type TEXT,upstream_origin_key TEXT,old_local_key TEXT,new_local_key TEXT,effective_at INTEGER,completed_at INTEGER);
CREATE TABLE IF NOT EXISTS sync_runs(run_id INTEGER PRIMARY KEY,trigger TEXT,started_at INTEGER DEFAULT(unixepoch()),finished_at INTEGER,overall_status TEXT,summary_json TEXT);
CREATE TABLE IF NOT EXISTS sync_upstream_runs(run_id INTEGER,upstream_code TEXT,status TEXT,summary_json TEXT,PRIMARY KEY(run_id,upstream_code));
CREATE TABLE IF NOT EXISTS option_snapshots(snapshot_id INTEGER PRIMARY KEY,run_id INTEGER,upstream_code TEXT,created_at INTEGER DEFAULT(unixepoch()),managed_keys_snapshot_json TEXT,sha256 TEXT,write_state TEXT);
CREATE TABLE IF NOT EXISTS reconcile_runs(reconcile_id INTEGER PRIMARY KEY,upstream_code TEXT,window_start INTEGER,window_end INTEGER,status TEXT,total_upstream_usd TEXT,total_local_usd TEXT,total_profit_usd TEXT,anomaly_count INTEGER,created_at INTEGER DEFAULT(unixepoch()));
CREATE TABLE IF NOT EXISTS reconcile_items(reconcile_id INTEGER,upstream_group TEXT,local_model TEXT,upstream_req_count INTEGER,local_req_count INTEGER,upstream_cost_usd TEXT,local_revenue_usd TEXT,profit_usd TEXT,expected_markup TEXT,actual_markup TEXT,anomaly_type TEXT);
CREATE TABLE IF NOT EXISTS loss_quarantine(id INTEGER PRIMARY KEY,upstream_code TEXT,upstream_group TEXT,upstream_model TEXT,local_model TEXT,reconcile_id INTEGER,reason TEXT,quarantined_at INTEGER DEFAULT(unixepoch()),applied_to_remote INTEGER DEFAULT 0,released_at INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS active_loss ON loss_quarantine(upstream_code,upstream_group,upstream_model) WHERE released_at IS NULL;
CREATE TABLE IF NOT EXISTS kv_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at INTEGER DEFAULT(unixepoch()));
"""


def connect(folder):
    db = sqlite3.connect(folder / "autosync.db", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
