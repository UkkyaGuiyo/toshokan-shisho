#!/usr/bin/env python3
# catalog_crawler.py ― catalog crawler （目録巡回係）
#
# Role: patrol the library store (catalog, storage layer, issuance
# journals, in-place originals) deterministically, detect differences
# and anomalies, and record them in its OWN state directory only.
# The crawler never judges: it does not classify, correct, revoke,
# or clear a STALE state (those belong to the operator / librarian).
#
# Design documents:
# - docs/specs/design_addendum_catalog_crawler.md (crawler design)
# - docs/specs/quarantine_registry_spec.md (quarantine registry)
# - docs/specs/pending_classification_queue_spec.md (pending queue
#   and exclusion register)
#
# Contract:
# - Writes go ONLY to its own state directory. The catalog, the
#   storage layer, the originals, and the issuance state are
#   read-only to the crawler.
# - Exclusion decisions are made from the locator string ALONE,
#   before any body bytes are read. An excluded target's body is
#   never opened.
# - Anomalies are never silently fixed or discarded: they are
#   recorded in the quarantine registry / pending queue / observed
#   manifest / run log.
# - Two independent state axes: the observed record state
#   (ACTIVE / STALE / MISSING) and the crawl outcome
#   (COMPLETE / PARTIAL / BLOCKED). Observations only ever
#   DOWNGRADE (ACTIVE -> STALE / MISSING); a healthy observation
#   never clears a catalog STALE.
# - Librarian connection: catalog_adapter.py reads the observed
#   manifest and the quarantine registry at projection time and
#   reflects them as exclusions and state downgrades. If those
#   files are broken, the adapter fails closed and the librarian
#   declares UNAVAILABLE.
# - Remote locations: whether a remote source system is patrolled
#   is an operator policy recorded in remote_policy.json (the
#   canon). Source systems whose content lives on external
#   services are not read directly; a "hosted_workspace" record is
#   checked against an agent-supplied content fingerprint
#   (external_fingerprints.json) instead -- see the fingerprint
#   procedure in docs/GUIDE.
# - Budget (defaults): 120 seconds per run / 500 catalog updates /
#   concurrency 1. Overruns are recorded as unchecked and the run
#   ends PARTIAL.
#
# Configuration (environment variables):
#   TOSHOKAN_STORE_DIR         the library store directory
#                              (default: <package>/var/store)
#   TOSHOKAN_CRAWLER_STATE_DIR the crawler's own state directory
#                              (default: <package>/var/crawler_state)
#   TOSHOKAN_LIBRARY_CODE_DIR  the library code directory holding
#                              phase1/ and phase2/
#                              (default: <package>/src/library)
#
# Output: the last line is JSON {"outcome": "findings"|"none"|
# "blocked", "findings": [...]} for watcher tooling. Findings are
# deduplicated by fingerprint; only new findings are emitted (a
# clean patrol reports outcome "none").
import fcntl
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def _env_path(name, default):
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


STORE = _env_path("TOSHOKAN_STORE_DIR", PACKAGE_ROOT / "var" / "store")
CATALOG_PATH = STORE / "catalog_v2.json"
STORE_MANIFEST_PATH = STORE / "store" / "manifest.json"
STORAGE_DIR = STORE / "store" / "storage"
ULID_DIR = STORE / "ulid_state"
REVISION_DIR = STORE / "revision_state"
ULID_ANCHOR = STORE / "ulid_anchor.json"
REVISION_ANCHOR = STORE / "revision_anchor.json"

STATE_DIR = _env_path("TOSHOKAN_CRAWLER_STATE_DIR",
                      PACKAGE_ROOT / "var" / "crawler_state")
EXCLUSIONS_PATH = STATE_DIR / "exclusions.json"
REMOTE_POLICY_PATH = STATE_DIR / "remote_policy.json"
EXTERNAL_FPS_PATH = STATE_DIR / "external_fingerprints.json"
# Freshness window for agent-supplied fingerprints: twice the
# typical watcher interval plus slack. Older input still gets
# compared, but a refresh-request finding is emitted.
EXTERNAL_FRESHNESS_SECONDS = 2 * 3600 + 600
OBSERVED_PATH = STATE_DIR / "observed_manifest.json"
QUARANTINE_PATH = STATE_DIR / "quarantine_registry.json"
QUEUE_PATH = STATE_DIR / "pending_queue.json"
EXCLUSION_LOG_PATH = STATE_DIR / "exclusion_log.jsonl"
RUNS_LOG_PATH = STATE_DIR / "crawler_runs.jsonl"
SEEN_PATH = STATE_DIR / "crawler_seen.json"
LOCK_PATH = STATE_DIR / "crawler.lock"

LIB_DIR = _env_path("TOSHOKAN_LIBRARY_CODE_DIR",
                    PACKAGE_ROOT / "src" / "library")
sys.path.insert(0, str(LIB_DIR / "phase1"))
sys.path.insert(0, str(LIB_DIR / "phase2"))

BUDGET_SECONDS = 120
BUDGET_UPDATES = 500
SOURCE_ID = "main-store"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _fsync_dir(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_json(path, data):
    """一時ファイル→fsync→原子的 rename→ディレクトリ fsync→
    再読み取り検証（隔離レジストリ／保留キューの永続化契約）。"""
    tmp = path.with_name(path.name + ".tmp-crawler")
    payload = json.dumps(data, ensure_ascii=False, indent=1,
                         sort_keys=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)
    _fsync_dir(path.parent)
    with open(path, encoding="utf-8") as f:
        back = json.load(f)
    if back != data:
        raise RuntimeError("persistence verification failed: %s" % path)


def append_jsonl(path, entry):
    line = json.dumps(entry, ensure_ascii=False)
    existed = path.exists()
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())
    if not existed:
        _fsync_dir(path.parent)


def load_json_strict(path, default):
    """管理ファイルの厳格読み取り。壊れていれば例外（Fail Closed）。"""
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate_quarantine(data):
    if not isinstance(data, dict) or not isinstance(
            data.get("entries"), list):
        raise ValueError("quarantine registry: bad shape")
    seen = set()
    for e in data["entries"]:
        if not isinstance(e, dict) or not e.get("record_id"):
            raise ValueError("quarantine registry: entry missing record_id")
        if e["record_id"] in seen:
            raise ValueError("quarantine registry: duplicate record_id")
        seen.add(e["record_id"])
        if e.get("status") not in ("QUARANTINED", "PROCESSING",
                                   "RELEASED"):
            raise ValueError("quarantine registry: bad status")
    return data


def validate_queue(data):
    if not isinstance(data, dict) or not isinstance(
            data.get("entries"), list):
        raise ValueError("pending queue: bad shape")
    seen_ids, seen_pending_locators = set(), set()
    for e in data["entries"]:
        if not isinstance(e, dict) or not e.get("queue_id"):
            raise ValueError("pending queue: entry missing queue_id")
        if e["queue_id"] in seen_ids:
            raise ValueError("pending queue: duplicate queue_id")
        seen_ids.add(e["queue_id"])
        if e.get("holding_state") == "PENDING":
            loc = e.get("locator")
            if loc in seen_pending_locators:
                raise ValueError(
                    "pending queue: duplicate PENDING locator")
            seen_pending_locators.add(loc)
    return data


def validate_observed(data):
    if not isinstance(data, dict) or not isinstance(
            data.get("records"), dict):
        raise ValueError("observed manifest: bad shape")
    return data


# ------------------------------------------------------------------
# 除外判定（本文を読む前・所在文字列のみ）
# ------------------------------------------------------------------

def match_exclusion(record, declarations):
    """レコードの所在文字列が除外宣言に当たるかを返す。
    当たれば宣言オブジェクト、なければ None。本文は開かない。"""
    body = record.get("body") or {}
    source = record.get("source") or {}
    targets = [source.get("locator") or "",
               source.get("resource_id") or "",
               body.get("locator") or "",
               body.get("store_locator") or "",
               body.get("source_locator") or ""]
    for decl in declarations:
        pat = decl["pattern"]
        for t in targets:
            if not t:
                continue
            if decl["pattern_type"] == "substring" and pat in t:
                return decl
            if decl["pattern_type"] == "path_prefix" and (
                    t.startswith(pat)
                    or t.startswith("file://" + pat)):
                return decl
    return None


def locator_matches_exclusion(locator, declarations):
    for decl in declarations:
        pat = decl["pattern"]
        if decl["pattern_type"] == "substring" and pat in locator:
            return decl
        if decl["pattern_type"] == "path_prefix" and (
                locator.startswith(pat)
                or locator.startswith("file://" + pat)):
            return decl
    return None


# ------------------------------------------------------------------
# 採番ジャーナルの検証（読み取り専用・モジュールの _event_hash を使用）
# ------------------------------------------------------------------

def verify_journal(journal_path, anchor_path):
    """Returns (ok, detail). Chain: seq contiguous from 0, prev
    linkage, every event hash recomputed with the issuance module's
    own _event_hash, final (seq, tip) equals the external anchor."""
    if not anchor_path.exists():
        return False, "anchor file missing: %s" % anchor_path
    anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
    lines = journal_path.read_text(encoding="utf-8").splitlines()
    prev = None
    last_seq, last_hash = None, None
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("seq") != i:
            return False, "seq discontinuity at line %d" % i
        if ev.get("prev") != prev:
            return False, "prev linkage broken at seq %d" % i
        body = {k: v for k, v in ev.items() if k != "hash"}
        if _event_hash(body) != ev.get("hash"):
            return False, "event hash mismatch at seq %d" % i
        prev = ev["hash"]
        last_seq, last_hash = ev["seq"], ev["hash"]
    if anchor.get("seq") != last_seq or anchor.get("tip") != last_hash:
        return False, ("anchor mismatch: anchor seq=%s tip=%s, "
                       "journal seq=%s tip=%s"
                       % (anchor.get("seq"), anchor.get("tip"),
                          last_seq, last_hash))
    return True, "seq=%d tip verified" % last_seq


# ------------------------------------------------------------------
# 巡回本体
# ------------------------------------------------------------------

class Crawl:
    def __init__(self, scan_id):
        self.scan_id = scan_id
        self.started = time.time()
        self.findings = []       # state changes + anomalies (this run)
        self.anomalies = []      # subset: anomaly records for the log
        self.counts = {"total": 0, "checked": 0, "unchanged": 0,
                       "stale": 0, "missing": 0, "unchecked": 0,
                       "not_local": 0, "quarantined_skip": 0}
        self.result = "COMPLETE"
        self.budget_exceeded = False
        self.remote_policy_summary = {}

    def note(self, kind, record_id, detail, anomaly=True):
        self.findings.append({"kind": kind, "record_id": record_id,
                              "detail": detail, "scan_id": self.scan_id})
        if anomaly:
            self.anomalies.append({"kind": kind,
                                   "record_id": record_id,
                                   "detail": detail})

    def budget_left(self):
        if time.time() - self.started > BUDGET_SECONDS:
            self.budget_exceeded = True
            return False
        return True


def hash_of(path):
    """read_consistency の capped 読み取り。Returns (status, sha256).
    status: OK / STALE(changed during read) / UNAVAILABLE / MISSING."""
    if not os.path.exists(path):
        return "MISSING", None
    try:
        r = read_hash(path)
    except Exception as ex:  # noqa: BLE001 - record, never crash the run
        return "UNAVAILABLE", str(ex)
    if r.status == "OK":
        return "OK", r.sha256
    return r.status, r.detail


def crawl_external_record(rec, prev_obs, crawl, ext_fps,
                       ext_fp_corrupt):
    """Space 所在レコードの鮮度照合。所在は Space スラグであり、
    本文バイト列はローカルに無い。エージェント側で計算された内容
    フィンガープリント（external_fingerprints.json）を前回観測値と
    照合する。初回はベースライン確立（所見なし）。入力が無い／
    壊れている場合は UNCHECKED（健全とは申告しない）。"""
    rid = rec["record_id"]
    body = rec["body"]
    source = rec["source"]
    entry = {"record_id": rid, "source_id": SOURCE_ID,
             "native_id": source.get("resource_id"),
             "locator": source.get("locator"),
             "observed_revision": None,
             "indexed_revision": None,
             "observed_at": now_iso(), "scan_id": crawl.scan_id,
             "enumeration_complete": True,
             "observed_state": "OK", "anomalies": []}
    slug = body.get("locator") or ""
    entry["external_slug"] = slug
    if ext_fp_corrupt:
        entry["observed_state"] = "UNCHECKED"
        entry["anomalies"].append("EXTERNAL_FINGERPRINT_INPUT_CORRUPT")
        crawl.note("EXTERNAL_FINGERPRINT_INPUT_CORRUPT", rid,
                   "external_fingerprints.json is unreadable/invalid; "
                   "Space freshness left unchecked")
        crawl.counts["unchecked"] += 1
        crawl.result = "PARTIAL"
        return entry
    fp = (ext_fps or {}).get(rid)
    if not fp or fp.get("slug") != slug or not fp.get("fingerprint"):
        entry["observed_state"] = "UNCHECKED"
        entry["anomalies"].append("EXTERNAL_FINGERPRINT_UNAVAILABLE")
        crawl.note("EXTERNAL_FINGERPRINT_UNAVAILABLE", rid,
                   "no agent-supplied fingerprint for this Space; "
                   "freshness left unchecked (see "
                   "docs/GUIDE (fingerprint procedure))")
        crawl.counts["unchecked"] += 1
        crawl.result = "PARTIAL"
        return entry
    entry["observed_revision"] = fp["fingerprint"]
    entry["fingerprint_computed_at"] = fp.get("computed_at")
    entry["fingerprint_item_count"] = fp.get("item_count")
    # 入力の鮮度：古い入力でも照合は行うが、更新依頼を所見として
    # 出す（詳細文字列は固定 ― 重複排除が効く形にする）。
    age = None
    try:
        age = time.time() - datetime.fromisoformat(
            fp["computed_at"]).timestamp()
    except Exception:  # noqa: BLE001 - unparseable timestamp = stale
        age = None
    if age is None or age > EXTERNAL_FRESHNESS_SECONDS:
        crawl.note("EXTERNAL_FINGERPRINT_STALE_INPUT", rid,
                   "agent-supplied Space fingerprint is older than "
                   "the freshness window; refresh requested (see "
                   "docs/GUIDE (fingerprint procedure))", anomaly=False)
    prev_rev = (prev_obs or {}).get("observed_revision")
    prev_state = (prev_obs or {}).get("observed_state")
    if prev_rev is None or prev_state == "NOT_LOCAL":
        # 初回観測：ベースライン確立。変化ではないので所見は出さない。
        entry["baseline_established"] = True
        crawl.counts["checked"] += 1
        crawl.counts["unchanged"] += 1
        return entry
    if fp["fingerprint"] != prev_rev:
        entry["observed_state"] = "STALE"
        entry["anomalies"].append("ORIGINAL_CHANGED")
        crawl.note("ORIGINAL_CHANGED", rid,
                   "Space content fingerprint differs from last "
                   "observation (workspace://%s)" % slug, anomaly=False)
        crawl.counts["stale"] += 1
        return entry
    crawl.counts["checked"] += 1
    crawl.counts["unchanged"] += 1
    return entry


def crawl_record(rec, prev_obs, crawl, declarations, store_manifest,
                 remote_policy=None, ext_fps=None,
                 ext_fp_corrupt=False):
    """1レコードの観測。Returns the observed-manifest entry.
    除外判定は呼び出し側で済んでいる前提（本文を開く前）。"""
    rid = rec["record_id"]
    body = rec["body"]
    mode = body["mode"]
    source = rec["source"]
    entry = {"record_id": rid, "source_id": SOURCE_ID,
             "native_id": source.get("resource_id"),
             "locator": source.get("locator"),
             "observed_revision": None,
             "indexed_revision": None,
             "observed_at": now_iso(), "scan_id": crawl.scan_id,
             "enumeration_complete": True,
             "observed_state": "OK", "anomalies": []}
    local = source.get("system") == "local_filesystem"

    if source.get("system") == "hosted_workspace":
        # Space は巡回対象（所有者決定 2030-01-05）。フィンガー
        # プリント照合へ委ねる。
        return crawl_external_record(rec, prev_obs, crawl, ext_fps,
                                  ext_fp_corrupt)

    if mode == "none" or not local:
        # 遠隔所在（GitHub／Notion）は本文照合の対象外。これは
        # 未実装ではなく、別サイトのため巡回しないという所有者
        # 決定（2030-01-05、remote_policy.json が正本）。
        entry["observed_state"] = "NOT_LOCAL"
        entry["patrol"] = (remote_policy or {}).get(
            source.get("system"), "not_required")
        crawl.counts["not_local"] += 1
        return entry

    if mode == "stored":
        entry["indexed_revision"] = body.get("sha256_at_storage")
        store_loc = body.get("store_locator")
        # 保管層の確定版が正本。まず保管層の完全性を見る。
        st, sha = hash_of(store_loc)
        if st == "MISSING":
            entry["observed_state"] = "MISSING"
            entry["anomalies"].append("STORED_BODY_MISSING")
            crawl.note("STORED_BODY_MISSING", rid,
                       "stored body not found: %s" % store_loc)
            crawl.counts["missing"] += 1
            return entry
        if st != "OK":
            entry["observed_state"] = "UNCHECKED"
            entry["anomalies"].append("STORED_READ_" + st)
            crawl.note("STORED_READ_" + st, rid,
                       "stored body read %s: %s" % (st, sha))
            crawl.counts["unchecked"] += 1
            crawl.result = "PARTIAL"
            return entry
        entry["observed_revision"] = sha
        if sha != body.get("sha256_at_storage"):
            entry["observed_state"] = "STALE"
            entry["anomalies"].append("STORED_HASH_MISMATCH")
            crawl.note("STORED_HASH_MISMATCH", rid,
                       "stored body hash differs from catalog "
                       "sha256_at_storage")
            crawl.counts["stale"] += 1
            return entry
        # マニフェストとの一致（版・ハッシュ）
        entries = (store_manifest or {}).get(rid, [])
        match = [e for e in entries
                 if e.get("revision") == body.get("revision")]
        if len(match) != 1 or match[0].get(
                "sha256_at_storage") != body.get("sha256_at_storage"):
            entry["observed_state"] = "STALE"
            entry["anomalies"].append("MANIFEST_MISMATCH")
            crawl.note("MANIFEST_MISMATCH", rid,
                       "store manifest disagrees with catalog "
                       "(revision/hash)")
            crawl.counts["stale"] += 1
            return entry
        # 原典側の版変更（凍結収蔵は不変。原典が変われば STALE 反映）
        src_path = (source.get("locator") or "")[len("file://"):]
        if src_path and os.path.isfile(src_path):
            ost, osha = hash_of(src_path)
            if ost == "OK" and osha != body.get("sha256_at_storage"):
                entry["observed_state"] = "STALE"
                entry["anomalies"].append("ORIGINAL_CHANGED")
                crawl.note("ORIGINAL_CHANGED", rid,
                           "original changed since storage "
                           "(frozen copy intact)", anomaly=False)
                crawl.counts["stale"] += 1
                return entry
            if ost == "STALE":
                entry["anomalies"].append("ORIGINAL_READ_STALE")
                crawl.note("ORIGINAL_READ_STALE", rid,
                           "original changed during read; "
                           "left unchecked", anomaly=False)
                crawl.counts["unchecked"] += 1
                crawl.result = "PARTIAL"
                return entry
        crawl.counts["checked"] += 1
        crawl.counts["unchanged"] += 1
        return entry

    # mode == "in_place"
    loc = body.get("locator")
    entry["indexed_revision"] = body.get("sha256_last_checked")
    if not loc:
        entry["observed_state"] = "UNCHECKED"
        entry["anomalies"].append("NO_LOCATOR")
        crawl.note("NO_LOCATOR", rid, "in_place record without locator")
        crawl.counts["unchecked"] += 1
        return entry
    if os.path.isdir(loc):
        # 所在がディレクトリ（生きた仕組みの作業場所等）：存在確認のみ。
        entry["observed_state"] = "OK"
        entry["observed_revision"] = "directory"
        crawl.counts["checked"] += 1
        crawl.counts["unchanged"] += 1
        return entry
    if not os.path.exists(loc):
        entry["observed_state"] = "MISSING"
        entry["anomalies"].append("ORIGINAL_MISSING")
        crawl.note("ORIGINAL_MISSING", rid,
                   "in_place original not found: %s" % loc)
        crawl.counts["missing"] += 1
        return entry
    if rec.get("canonicality") == "B" and body.get(
            "sha256_last_checked"):
        # B型現地確認：ハッシュ再計算は B 処理部の権限（追補 §5.3）。
        st, sha = hash_of(loc)
        if st == "OK":
            entry["observed_revision"] = sha
            if sha != body["sha256_last_checked"]:
                entry["observed_state"] = "STALE"
                entry["anomalies"].append("ORIGINAL_CHANGED")
                crawl.note("ORIGINAL_CHANGED", rid,
                           "original hash differs from "
                           "sha256_last_checked", anomaly=False)
                crawl.counts["stale"] += 1
                return entry
            crawl.counts["checked"] += 1
            crawl.counts["unchanged"] += 1
            return entry
        entry["observed_state"] = "UNCHECKED"
        entry["anomalies"].append("ORIGINAL_READ_" + st)
        crawl.note("ORIGINAL_READ_" + st, rid,
                   "original read %s: %s" % (st, sha))
        crawl.counts["unchecked"] += 1
        crawl.result = "PARTIAL"
        return entry
    # A型 in_place：本文バイト列は読まない（A型巡回契約）。
    # パス＋サイズ＋mtime_ns のメタデータ照合のみ。
    try:
        fst = os.stat(loc)
        token = "%d:%d" % (fst.st_size, fst.st_mtime_ns)
    except OSError as ex:
        entry["observed_state"] = "UNCHECKED"
        entry["anomalies"].append("STAT_FAILED")
        crawl.note("STAT_FAILED", rid, "stat failed: %s" % ex)
        crawl.counts["unchecked"] += 1
        crawl.result = "PARTIAL"
        return entry
    entry["observed_revision"] = token
    prev_token = (prev_obs or {}).get("observed_revision")
    if prev_token is not None and prev_token != token:
        entry["observed_state"] = "STALE"
        entry["anomalies"].append("ORIGINAL_CHANGED_META")
        crawl.note("ORIGINAL_CHANGED_META", rid,
                   "original metadata changed (size/mtime_ns) "
                   "since last observation", anomaly=False)
        crawl.counts["stale"] += 1
        return entry
    crawl.counts["checked"] += 1
    crawl.counts["unchanged"] += 1
    return entry


def referenced_stored_names(records, store_manifest):
    """保管層で「参照あり」とみなすファイル名の集合を返す。

    現行リビジョンの所在（目録 body.store_locator）に加えて、保管層
    マニフェストの改訂連鎖に残る過去リビジョンの凍結複製
    （stored_name）も参照ありとする。改訂で置き換えられた旧版は
    発行者の改訂連鎖が保持する正当な履歴であり、孤児ではない
    （2030-01-06：改訂2へ進んだ要約記録の改訂1凍結複製を孤児と
    誤検出した件の修正）。マニフェストが読めない場合は目録の所在
    のみで判定する（その場合の実行は別途 PARTIAL として記録される）。"""
    names = set()
    for rec in records:
        if rec["body"].get("mode") == "stored":
            loc = rec["body"].get("store_locator")
            if loc:
                names.add(os.path.basename(loc))
    if store_manifest:
        for chain in store_manifest.values():
            if not isinstance(chain, list):
                continue
            for rev in chain:
                if isinstance(rev, dict):
                    name = rev.get("stored_name")
                    if name:
                        names.add(name)
    return names


def run():
    scan_id = "crawl-" + datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ")
    crawl = Crawl(scan_id)
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    # 同時実行 1（C086-05）。ロックが取れなければ BLOCKED。
    lock_fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"outcome": "blocked", "findings": [{
            "kind": "ALREADY_RUNNING", "record_id": None,
            "detail": "another crawl holds the lock"}]},
            ensure_ascii=False))
        return 0

    # 自分の管理ファイルの残骸（一時ファイル）は正として扱わない。
    for p in STATE_DIR.iterdir():
        if ".tmp-" in p.name:
            crawl.note("TEMP_RESIDUE", None,
                       "leftover temp file in crawler state dir: %s"
                       % p.name)

    # 許可・除外の現行状態が確認できなければ巡回を続けない
    # （C086-05：古い許可のキャッシュで続行しない）。
    try:
        exclusions = load_json_strict(EXCLUSIONS_PATH, None)
        if not exclusions or not isinstance(
                exclusions.get("declarations"), list):
            raise ValueError("exclusions.json missing/invalid")
        declarations = exclusions["declarations"]
    except Exception as ex:  # noqa: BLE001
        crawl.note("EXCLUSIONS_UNAVAILABLE", None,
                   "exclusion declarations unreadable: %s" % ex)
        crawl.result = "BLOCKED"
        return finish(crawl, None, None, None, None)

    # 遠隔所在の巡回方針（所有者決定の記録）も現行状態が確認でき
    # なければ続行しない（除外宣言と同じ規律）。
    try:
        policy_doc = load_json_strict(REMOTE_POLICY_PATH, None)
        if not policy_doc or not isinstance(
                policy_doc.get("decisions"), list):
            raise ValueError("remote_policy.json missing/invalid")
        remote_policy = {}
        for d in policy_doc["decisions"]:
            if not d.get("system") or not d.get("patrol"):
                raise ValueError("remote_policy.json: bad decision "
                                 "entry")
            remote_policy[d["system"]] = d["patrol"]
        crawl.remote_policy_summary = dict(remote_policy)
    except Exception as ex:  # noqa: BLE001
        crawl.note("REMOTE_POLICY_UNAVAILABLE", None,
                   "remote patrol policy unreadable: %s" % ex)
        crawl.result = "BLOCKED"
        return finish(crawl, None, None, None, None)

    # Space フィンガープリント入力（エージェント側ステップの成果物）。
    # 欠落は「入力なし」として Space 記録だけ UNCHECKED になる。
    # 壊れている場合はその旨を記録して同じ扱いにする。
    ext_fps = {}
    ext_fp_corrupt = False
    if SPACE_FPS_PATH.exists():
        try:
            fp_doc = load_json_strict(SPACE_FPS_PATH, None)
            if not fp_doc or fp_doc.get(
                    "schema") != "crawler-space-fingerprints/1" \
                    or not isinstance(fp_doc.get("entries"), dict):
                raise ValueError("bad shape")
            ext_fps = fp_doc["entries"]
        except Exception:  # noqa: BLE001
            ext_fp_corrupt = True

    # 自分の管理ファイル（隔離・保留・観測）の厳格読み取り。
    try:
        quarantine = validate_quarantine(load_json_strict(
            QUARANTINE_PATH, {"entries": []}))
        queue = validate_queue(load_json_strict(
            QUEUE_PATH, {"entries": []}))
        observed_prev = validate_observed(load_json_strict(
            OBSERVED_PATH, {"records": {}}))
    except Exception as ex:  # noqa: BLE001
        crawl.note("CRAWLER_STATE_CORRUPT", None,
                   "crawler state unreadable/invalid: %s" % ex)
        crawl.result = "BLOCKED"
        return finish(crawl, None, None, None, None)

    # レジストリ／キューの初回作成（存在自体が「確認済み・空」の意味を
    # 持つ。欠落を「空」と誤読しないため、初回に必ず実体化する）。
    if not QUARANTINE_PATH.exists():
        atomic_write_json(QUARANTINE_PATH, quarantine)
    if not QUEUE_PATH.exists():
        atomic_write_json(QUEUE_PATH, queue)

    quarantined_ids = {e["record_id"] for e in quarantine["entries"]
                       if e["status"] in ("QUARANTINED", "PROCESSING")}

    # 目録の読み取りと検証（実装自身の検証器を再利用）。
    try:
        catalog = json.loads(
            CATALOG_PATH.read_text(encoding="utf-8"))
    except Exception as ex:  # noqa: BLE001
        crawl.note("CATALOG_UNREADABLE", None,
                   "catalog_v2.json unreadable: %s" % ex)
        crawl.result = "BLOCKED"
        return finish(crawl, quarantine, queue, observed_prev, None)
    kind, problems = validate_index(catalog)
    if problems:
        crawl.result = "PARTIAL"
        for prob in problems[:20]:
            crawl.note("CATALOG_INVALID", None,
                       "validate_index: %s" % prob)
    records = catalog.get("records", [])
    crawl.counts["total"] = len(records)

    try:
        store_manifest = json.loads(STORE_MANIFEST_PATH.read_text(
            encoding="utf-8"))["records"]
    except Exception as ex:  # noqa: BLE001
        store_manifest = None
        crawl.result = "PARTIAL"
        crawl.note("STORE_MANIFEST_UNREADABLE", None,
                   "store manifest unreadable: %s" % ex)

    # 採番ジャーナル2本の連鎖検証（外部アンカー照合まで）。
    for label, jpath, apath in (
            ("ulid", ULID_DIR / "ulid_registry.journal.jsonl",
             ULID_ANCHOR),
            ("revision", REVISION_DIR / "revision_state.journal.jsonl",
             REVISION_ANCHOR)):
        try:
            ok, detail = verify_journal(jpath, apath)
        except Exception as ex:  # noqa: BLE001
            ok, detail = False, "verification error: %s" % ex
        if not ok:
            crawl.result = "PARTIAL"
            crawl.note("JOURNAL_INCONSISTENT", None,
                       "%s journal: %s" % (label, detail))

    # 保管層の列挙（完全列挙）と孤児ファイルの検出。
    # 参照集合には改訂連鎖の旧版凍結複製も含める
    # （referenced_stored_names の docstring 参照）。
    referenced = referenced_stored_names(records, store_manifest)
    try:
        on_disk = {p.name for p in STORAGE_DIR.iterdir() if p.is_file()}
        enumeration_complete = True
    except OSError as ex:
        on_disk, enumeration_complete = set(), False
        crawl.result = "PARTIAL"
        crawl.note("STORAGE_ENUMERATION_FAILED", None, str(ex))
    orphans = sorted(on_disk - referenced) if enumeration_complete \
        else []

    # レコード巡回。
    observed_records = {}
    new_quarantine = []
    for rec in records:
        rid = rec["record_id"]
        if rid in quarantined_ids:
            crawl.counts["quarantined_skip"] += 1
            prev = observed_prev["records"].get(rid)
            if prev:
                observed_records[rid] = prev
            continue
        # 除外判定（本文を読む前・所在文字列のみ）。
        decl = match_exclusion(rec, declarations)
        if decl is not None:
            new_quarantine.append({
                "record_id": rid,
                "quarantined_at": now_iso(),
                "declaration_locator": decl["declaration_locator"],
                "declaration_summary": decl["summary"],
                "discovered_by": scan_id,
                "status": "QUARANTINED", "release": None})
            crawl.note("EXCLUSION_DISCOVERED", rid,
                       "record matches an exclusion declaration; "
                       "quarantined without opening the body")
            observed_records[rid] = {
                "record_id": rid, "source_id": SOURCE_ID,
                "native_id": rec["source"].get("resource_id"),
                "locator": rec["source"].get("locator"),
                "observed_revision": None, "indexed_revision": None,
                "observed_at": now_iso(), "scan_id": scan_id,
                "enumeration_complete": True,
                "observed_state": "QUARANTINED",
                "anomalies": ["EXCLUSION_DISCOVERED"]}
            continue
        if not crawl.budget_left():
            crawl.result = "PARTIAL"
            crawl.note("BUDGET_EXCEEDED", None,
                       "120s budget exceeded; remaining records "
                       "left unchecked")
            prev = observed_prev["records"].get(rid)
            if prev:
                observed_records[rid] = prev
            crawl.counts["unchecked"] += 1
            continue
        prev = observed_prev["records"].get(rid)
        observed_records[rid] = crawl_record(
            rec, prev, crawl, declarations, store_manifest,
            remote_policy=remote_policy, ext_fps=ext_fps,
            ext_fp_corrupt=ext_fp_corrupt)

    # 孤児ファイル → 分類保留キュー（本文は読まない）。
    pending_locators = {e["locator"] for e in queue["entries"]
                        if e["holding_state"] == "PENDING"}
    new_queue = []
    for name in orphans:
        loc = str(STORAGE_DIR / name)
        if loc in pending_locators:
            continue
        decl = locator_matches_exclusion(loc, declarations)
        if decl is not None:
            append_jsonl(EXCLUSION_LOG_PATH, {
                "locator": loc, "excluded_at": now_iso(),
                "declaration_locator": decl["declaration_locator"],
                "discovery_context": scan_id,
                "recorded_by": "catalog_crawler"})
            crawl.note("ORPHAN_EXCLUDED", None,
                       "orphan stored file matches an exclusion "
                       "declaration: %s" % name)
            continue
        qid = encode_ulid(int(time.time() * 1000),
                          int.from_bytes(os.urandom(10), "big"))
        new_queue.append({
            "queue_id": qid, "locator": loc,
            "discovered_at": now_iso(),
            "discovery_context": scan_id,
            "reason": "CANONICALITY_UNVERIFIABLE",
            "exclusion_check": {"result": "CLEAR",
                                "checked_at": now_iso(),
                                "basis": "locator-string match against "
                                         "exclusions.json only; body "
                                         "not opened"},
            "holding_state": "PENDING",
            "pending_decision_target": "librarian-chat",
            "release": None, "drop": None})
        crawl.note("ORPHAN_STORED_FILE", None,
                   "stored file not referenced by any catalog "
                   "record; queued as PENDING_CLASSIFICATION: %s"
                   % name)

    # 自分の管理ファイルへの反映（原子的に・永続化確認つき）。
    if new_quarantine:
        quarantine["entries"].extend(new_quarantine)
        atomic_write_json(QUARANTINE_PATH, quarantine)
    if new_queue:
        queue["entries"].extend(new_queue)
        atomic_write_json(QUEUE_PATH, queue)
    observed = {"schema": "crawler-observed/1",
                "updated_at": now_iso(), "scan_id": scan_id,
                "records": observed_records}
    atomic_write_json(OBSERVED_PATH, observed)
    return finish(crawl, quarantine, queue, observed_prev, observed)


def finish(crawl, quarantine, queue, observed_prev, observed):
    """実行ログ（A03 簡易診断）の追記と、見張り向け所見の重複排除。"""
    duration = time.time() - crawl.started
    diag = {"scan_id": crawl.scan_id, "finished_at": now_iso(),
            "result": crawl.result, "counts": crawl.counts,
            "remote_policy": crawl.remote_policy_summary,
            "anomalies": crawl.anomalies,
            "api_requests": 0, "duration_s": round(duration, 2),
            "budget": {"seconds": BUDGET_SECONDS,
                       "updates": BUDGET_UPDATES,
                       "exceeded": crawl.budget_exceeded}}
    try:
        append_jsonl(RUNS_LOG_PATH, diag)
    except Exception:  # noqa: BLE001 - log failure must not crash
        pass

    seen = set()
    if SEEN_PATH.exists():
        try:
            seen = set(json.loads(
                SEEN_PATH.read_text(encoding="utf-8")).get(
                    "fingerprints", []))
        except Exception:  # noqa: BLE001
            seen = set()
    fresh = []
    for f in crawl.findings:
        fp = "crawler|%s|%s|%s" % (
            f["record_id"], f["kind"],
            json.dumps(f["detail"], ensure_ascii=False,
                       sort_keys=True)[:200])
        if fp not in seen:
            seen.add(fp)
            fresh.append({**f, "fingerprint": fp,
                          "detected_at": now_iso()})
    try:
        atomic_write_json(SEEN_PATH,
                          {"fingerprints": sorted(seen)})
    except Exception:  # noqa: BLE001
        pass
    outcome = "findings" if fresh else "none"
    if crawl.result == "BLOCKED" and not fresh:
        outcome = "blocked"
    print(json.dumps({"outcome": outcome, "result": crawl.result,
                      "scan_id": crawl.scan_id,
                      "counts": crawl.counts, "findings": fresh},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run())
