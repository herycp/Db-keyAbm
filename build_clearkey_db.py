#!/usr/bin/env python3
"""
build_clearkey_db.py
Menggabungkan:
- replay-abema/bundles/<channel_id>.json (slot lampau per channel)
- Playlist-abema/vod_kid_key.json (key aktif lintas channel -> dikelompokkan per channel)
- Playlist-abema/archive/YYYYMMDD.json (arsip program lintas channel -> dikelompokkan per channel)
Menjadi:
- <out-dir>/channels/<channel_id>.json  (DB per channel)
- <out-dir>/index.json                  (lookup slot/program -> channel)
- <out-dir>/super_db.json               (MASTER KEY: kid_index flat {kid: k} gabungan semua channel)
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

DEFAULT_BUNDLES_INDEX_URL = (
    "https://raw.githubusercontent.com/herycp/replay-abema/refs/heads/main/bundles/_index.json"
)
DEFAULT_BUNDLES_BASE_URL = (
    "https://raw.githubusercontent.com/herycp/replay-abema/refs/heads/main/bundles/"
)
DEFAULT_VOD_KEYS_URL = (
    "https://raw.githubusercontent.com/herycp/Playlist-abema/refs/heads/main/vod_kid_key.json"
)
DEFAULT_ARCHIVE_API_URL = (
    "https://api.github.com/repos/herycp/Playlist-abema/contents/archive"
)
DEFAULT_ARCHIVE_RAW_BASE = (
    "https://raw.githubusercontent.com/herycp/Playlist-abema/refs/heads/main/archive/"
)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def safe_channel_filename(channel_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", str(channel_id or "unknown").strip())
    return f"{cleaned or 'unknown'}.json"


def norm_b64url(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    hx = s.replace("-", "")
    if len(hx) == 32 and all(c in "0123456789abcdefABCDEF" for c in hx):
        return base64.urlsafe_b64encode(bytes.fromhex(hx)).decode("ascii").rstrip("=")
    padded = s.replace("-", "+").replace("_", "/")
    padded += "=" * ((4 - len(padded) % 4) % 4)
    try:
        raw = base64.b64decode(padded, validate=False)
        if len(raw) == 16:
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    except Exception:
        pass
    return s.rstrip("=")


def norm_key_items(items: list[Any]) -> list[dict[str, str]]:
    dedup: dict[str, dict[str, str]] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        kid = norm_b64url(str(it.get("kid") or ""))
        k = norm_b64url(str(it.get("k") or ""))
        if not kid or not k:
            continue
        dedup[kid] = {"kid": kid, "k": k, "kty": str(it.get("kty") or "oct")}
    return [dedup[k] for k in sorted(dedup.keys())]


def http_get_json(session: requests.Session, url: str, timeout: int = 30) -> Any:
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def load_existing_channel_db(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out-dir", default="dist/clearkey")
    p.add_argument("--bundles-index-url", default=os.getenv("BUNDLES_INDEX_URL", DEFAULT_BUNDLES_INDEX_URL))
    p.add_argument("--bundles-base-url", default=os.getenv("BUNDLES_BASE_URL", DEFAULT_BUNDLES_BASE_URL))
    p.add_argument("--vod-keys-url", default=os.getenv("VOD_KEYS_URL", DEFAULT_VOD_KEYS_URL))
    p.add_argument("--archive-api-url", default=os.getenv("ARCHIVE_API_URL", DEFAULT_ARCHIVE_API_URL))
    p.add_argument("--archive-raw-base", default=os.getenv("ARCHIVE_RAW_BASE", DEFAULT_ARCHIVE_RAW_BASE))
    p.add_argument("--archive-days-limit", type=int, default=int(os.getenv("ARCHIVE_DAYS_LIMIT", "14")))
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    channels_dir = out_dir / "channels"
    state_path = out_dir / "_meta_state.json"

    session = requests.Session()
    session.headers.update({"User-Agent": "herycp-clearkey-builder/1.0"})
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_token:
        session.headers["Authorization"] = f"Bearer {gh_token}"

    prev_state: dict[str, Any] = {}
    if state_path.exists():
        try:
            prev_state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            prev_state = {}

    # Struktur per channel: cid -> {"slots": {}, "programs": {}, "live_vod_keys": []}
    db_by_ch: dict[str, dict[str, Any]] = {}
    for fp in channels_dir.glob("*.json") if channels_dir.exists() else []:
        old = load_existing_channel_db(fp)
        cid = str(old.get("channel_id") or fp.stem)
        db_by_ch[cid] = {
            "channel_id": cid,
            "slots": dict(old.get("slots") or {}),
            "programs": dict(old.get("programs") or {}),
            "live_vod_keys": list(old.get("live_vod_keys") or []),
        }

    def ensure_ch(cid: str) -> dict[str, Any]:
        cid = str(cid or "unknown").strip()
        if cid not in db_by_ch:
            db_by_ch[cid] = {"channel_id": cid, "slots": {}, "programs": {}, "live_vod_keys": []}
        return db_by_ch[cid]

    # 1. Bundles (slot lampau per channel)
    bundles_updated: dict[str, str] = dict(prev_state.get("bundles_updated") or {})
    try:
        idx_doc = http_get_json(session, args.bundles_index_url)
        ch_map = (idx_doc or {}).get("channels") or {}
        for cid, meta in ch_map.items():
            fname = str((meta or {}).get("file") or safe_channel_filename(cid))
            url = urljoin(args.bundles_base_url, fname)
            ch_doc = http_get_json(session, url)
            upd = str((ch_doc or {}).get("updated_at_utc") or "")
            if bundles_updated.get(cid) == upd and cid in db_by_ch and db_by_ch[cid]["slots"]:
                continue
            target = ensure_ch(cid)
            slots_out: dict[str, Any] = {}
            for sid, srec in ((ch_doc or {}).get("slots") or {}).items():
                keys_norm = norm_key_items((srec or {}).get("keys") or [])
                if keys_norm:
                    slots_out[str(sid)] = {"slot_id": str(sid), "keys": keys_norm}
            target["slots"] = slots_out
            if upd:
                bundles_updated[cid] = upd
    except Exception as e:
        print(f"[warn] bundles sync failed: {e}", file=sys.stderr)

    # 2. vod_kid_key.json (lintas channel -> kelompokkan per channel)
    try:
        vod_doc = http_get_json(session, args.vod_keys_url)
        vod_channels = (vod_doc or {}).get("channels") or {}
        for cid, items in vod_channels.items():
            target = ensure_ch(cid)
            target["live_vod_keys"] = norm_key_items(items if isinstance(items, list) else [])
    except Exception as e:
        print(f"[warn] vod_kid_key sync failed: {e}", file=sys.stderr)

    # 3. archive/YYYYMMDD.json (lintas channel -> kelompokkan per channel & program_id)
    processed_archives: dict[str, str] = dict(prev_state.get("archive_sha") or {})
    try:
        listing = http_get_json(session, args.archive_api_url)
        files = [
            f for f in (listing if isinstance(listing, list) else [])
            if isinstance(f, dict) and str(f.get("name", "")).endswith(".json")
        ]
        files.sort(key=lambda x: str(x.get("name", "")), reverse=True)
        if args.archive_days_limit > 0:
            files = files[: args.archive_days_limit]

        for f in files:
            name = str(f["name"])
            sha = str(f.get("sha") or "")
            if sha and processed_archives.get(name) == sha:
                continue
            raw_url = str(f.get("download_url") or urljoin(args.archive_raw_base, name))
            arc_doc = http_get_json(session, raw_url)
            programs = (arc_doc or {}).get("programs") or {}
            for key, prec in programs.items():
                if not isinstance(prec, dict):
                    continue
                cid = str(prec.get("channel_id") or (key.split(":", 1)[0] if ":" in key else "unknown"))
                pid = str(prec.get("program_id") or (key.split(":", 1)[1] if ":" in key else key))
                keys_norm = norm_key_items(prec.get("kids") or prec.get("keys") or [])
                if not keys_norm:
                    continue
                target = ensure_ch(cid)
                target["programs"][pid] = {
                    "program_id": pid,
                    "keys": keys_norm,
                    "last_slot_end": int(prec.get("last_slot_end") or 0),
                }
            if sha:
                processed_archives[name] = sha
    except Exception as e:
        print(f"[warn] archive sync failed: {e}", file=sys.stderr)

    # 4. Tulis DB per channel + index lookup
    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    slot_to_channel: dict[str, str] = {}
    program_to_channel: dict[str, str] = {}
    index_channels: dict[str, Any] = {}
    expected_files: set[str] = set()
    channel_kid_maps: dict[str, dict[str, str]] = {}

    for cid in sorted(db_by_ch.keys()):
        ch = db_by_ch[cid]
        slots = ch["slots"]
        programs = ch["programs"]
        live_vod = ch["live_vod_keys"]

        # kid_index per channel. Prioritas: live_vod < programs < slots (slots menang)
        kid_map: dict[str, str] = {}
        for item in live_vod:
            kid_map[item["kid"]] = item["k"]
        for pid, prec in programs.items():
            program_to_channel[pid] = cid
            for item in prec.get("keys") or []:
                kid_map[item["kid"]] = item["k"]
        for sid, srec in slots.items():
            slot_to_channel[sid] = cid
            for item in srec.get("keys") or []:
                kid_map[item["kid"]] = item["k"]

        channel_kid_maps[cid] = kid_map

        fname = safe_channel_filename(cid)
        expected_files.add(fname)
        ch_out = {
            "channel_id": cid,
            "updated_at_utc": now_utc,
            "total_slots": len(slots),
            "total_programs": len(programs),
            "total_live_vod_keys": len(live_vod),
            "total_unique_kids": len(kid_map),
            "slots": slots,
            "programs": programs,
            "live_vod_keys": live_vod,
            "kid_index": kid_map,
        }
        atomic_write_json(channels_dir / fname, ch_out)
        index_channels[cid] = {
            "file": f"channels/{fname}",
            "slots": len(slots),
            "programs": len(programs),
            "live_vod_keys": len(live_vod),
            "unique_kids": len(kid_map),
        }

    # 5. SUPER DB — MASTER KEY (flat map kid -> k, gabungan semua channel)
    master_kid_index: dict[str, str] = {}
    master_kid_channels: dict[str, list[str]] = {}
    master_conflicts: dict[str, dict[str, list[str]]] = {}

    for cid in sorted(channel_kid_maps.keys()):
        kid_map = channel_kid_maps[cid]
        for kid, k in kid_map.items():
            prev_k = master_kid_index.get(kid)
            if prev_k is not None and prev_k != k:
                # Konflik: kid sama, k beda antar channel
                master_conflicts.setdefault(kid, {})
                master_conflicts[kid].setdefault(prev_k, [])
                for prev_cid in master_kid_channels.get(kid, []):
                    if prev_cid not in master_conflicts[kid][prev_k]:
                        master_conflicts[kid][prev_k].append(prev_cid)
                master_conflicts[kid].setdefault(k, [])
                if cid not in master_conflicts[kid][k]:
                    master_conflicts[kid][k].append(cid)
            # Nilai terakhir (cid terbesar menurut sorted) menang
            master_kid_index[kid] = k
            master_kid_channels.setdefault(kid, [])
            if cid not in master_kid_channels[kid]:
                master_kid_channels[kid].append(cid)

    # Sort by kid -> urutan deterministik (ASCII: '-' < '0-9' < 'A-Z' < '_' < 'a-z')
    sorted_kid_index = {kid: master_kid_index[kid] for kid in sorted(master_kid_index.keys())}
    sorted_kid_channels = {kid: sorted(set(chs)) for kid, chs in sorted(master_kid_channels.items())}

    super_db = {
        "updated_at_utc": now_utc,
        "total_unique_kids": len(sorted_kid_index),
        "total_channels": len(index_channels),
        # >>> FORMAT UTAMA: flat map kid -> k (sama seperti kid_index per-channel) <<<
        "kid_index": sorted_kid_index,
        # Metadata tambahan (boleh dihapus kalau mau file minimal)
        "kid_channels": sorted_kid_channels,
    }
    if master_conflicts:
        super_db["conflicts"] = {
            kid: {k: sorted(set(chs)) for k, chs in kmap.items()}
            for kid, kmap in master_conflicts.items()
        }
    atomic_write_json(out_dir / "super_db.json", super_db)

    # 6. Tulis index utama (lookup + referensi super DB)
    index_doc = {
        "updated_at_utc": now_utc,
        "total_channels": len(index_channels),
        "total_slots_indexed": len(slot_to_channel),
        "total_programs_indexed": len(program_to_channel),
        "super_db": {
            "file": "super_db.json",
            "unique_kids": len(sorted_kid_index),
            "conflicts": len(master_conflicts),
        },
        "channels": index_channels,
        "slot_to_channel": slot_to_channel,
        "program_to_channel": program_to_channel,
    }
    atomic_write_json(out_dir / "index.json", index_doc)
    atomic_write_json(
        state_path,
        {
            "updated_at_utc": now_utc,
            "bundles_updated": bundles_updated,
            "archive_sha": processed_archives,
            "super_db_unique_kids": len(sorted_kid_index),
        },
    )
    print(
        f"DONE channels={len(index_channels)} slots={len(slot_to_channel)} "
        f"programs={len(program_to_channel)} super_kids={len(sorted_kid_index)} "
        f"conflicts={len(master_conflicts)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
