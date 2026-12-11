#!/usr/bin/env python3
"""Portable public-information collector. No scheduler or external notification sender."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone, date
from email.utils import parsedate_to_datetime
import hashlib
from html import unescape
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import sqlite3
import sys
import uuid
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

BJT = timezone(timedelta(hours=8))
UNKNOWN = "未知"
TRACKING = {"gclid", "fbclid", "msclkid", "mc_cid", "mc_eid"}


class CollectionFailure(ValueError):
    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


def now():
    return datetime.now(BJT).isoformat(timespec="seconds")


def clean(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return re.sub(r"\s+", " ", unescape(str(value))).strip()


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def plain(value):
    parser = PlainText()
    parser.feed(str(value or ""))
    return clean(" ".join(parser.parts))


def canonical_url(value):
    parts = urlsplit(str(value))
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("Invalid HTTP(S) source/item URL")
    if parts.username or parts.password:
        raise ValueError("Credentials in URLs are unsupported; use an authorized adapter")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", urlencode(query), ""))


def value_at(obj, path, default=None):
    if path in ("$", "", None):
        return obj if path == "$" else default
    current = obj
    for part in path.split("."):
        try:
            current = current[int(part)] if isinstance(current, list) else current[part]
        except (KeyError, IndexError, TypeError, ValueError):
            return default
    return current


def publication(raw, source_timezone=None):
    """Never invent an instant for a date or for a timezone-less timestamp."""
    raw = clean(raw)
    result = {"published_at": UNKNOWN, "published_raw": raw or UNKNOWN,
              "published_date": UNKNOWN, "published_precision": "unknown"}
    if not raw:
        return result
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        date.fromisoformat(raw)
        result.update(published_date=raw, published_precision="date")
        return result
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (ValueError, TypeError, OverflowError):
            return result
    if dt.tzinfo is None:
        if not source_timezone:
            result["published_precision"] = "timestamp_timezone_unknown"
            return result
        if re.fullmatch(r"[+-]\d{2}:\d{2}", source_timezone):
            sign = 1 if source_timezone[0] == "+" else -1
            tz = timezone(sign * timedelta(hours=int(source_timezone[1:3]), minutes=int(source_timezone[4:6])))
        else:
            tz = ZoneInfo(source_timezone)
        dt = dt.replace(tzinfo=tz)
    converted = dt.astimezone(BJT)
    result.update(published_at=converted.isoformat(timespec="seconds"),
                  published_date=converted.date().isoformat(), published_precision="timestamp")
    return result


def validate_config(config):
    if not isinstance(config, dict) or not isinstance(config.get("sources"), list) or not config["sources"]:
        raise ValueError("config.sources must be a nonempty list")
    if "notify_initial" in config and not isinstance(config["notify_initial"], bool):
        raise ValueError("notify_initial must be a boolean")
    identifiers = set()
    for source in config["sources"]:
        for key in ("id", "category", "kind", "url"):
            if not source.get(key):
                raise ValueError(f"Source requires {key}")
        if source["id"] in identifiers:
            raise ValueError("Source IDs must be unique")
        identifiers.add(source["id"])
        canonical_url(source["url"])
        if source["kind"] not in {"rss", "json", "html", "pdf"}:
            raise ValueError(f"Unsupported kind: {source['kind']}")
        if source.get("transport", "httpx") not in {"httpx", "scrapling"}:
            raise ValueError("transport must be httpx or scrapling")
        if "notify_initial" in source and not isinstance(source["notify_initial"], bool):
            raise ValueError("Source notify_initial must be a boolean")
        if not 1 <= int(source.get("limit", 20)) <= 1000:
            raise ValueError("Source limit must be 1..1000")
        if not 1 <= float(source.get("timeout", 30)) <= 120:
            raise ValueError("Source timeout must be 1..120 seconds")
        if source["kind"] == "json" and not isinstance(source.get("fields"), dict):
            raise ValueError("JSON sources require fields mapping")
        if not isinstance(source.get("record_filter", {}), dict):
            raise ValueError("record_filter must be an exact path/value mapping")
        if source.get("content_format", "text") not in {"text", "html"}:
            raise ValueError("content_format must be text or html")
        if source.get("item_url"):
            canonical_url(source["item_url"])
        for key in ("date_from", "date_to"):
            if source.get(key):
                date.fromisoformat(source[key])
    for key in ("date_from", "date_to"):
        if config.get(key):
            date.fromisoformat(config[key])
    return config


def download(source, *, direct_http=False):
    import httpx
    max_bytes = int(source.get("max_bytes", 10_000_000))
    if direct_http:
        max_bytes = min(max_bytes, 10_000_000)
    if source.get("transport") == "scrapling" and not direct_http:
        from scrapling.fetchers import Fetcher
        response = Fetcher.get(source["url"], timeout=float(source.get("timeout", 30)))
        if int(response.status) >= 400:
            raise CollectionFailure(f"HTTP {response.status}", int(response.status))
        if len(response.body) > max_bytes:
            raise CollectionFailure(f"Response exceeds max_bytes={max_bytes}", int(response.status))
        return response.body, str(response.url), response.headers.get("content-type", ""), int(response.status)
    with httpx.Client(follow_redirects=not direct_http, trust_env=not direct_http,
                      timeout=float(source.get("timeout", 30)),
                      headers={"User-Agent": "PublicInfoMonitor/1.0 (authorized information collection)"}) as client:
        with client.stream("GET", source["url"]) as response:
            if direct_http and response.has_redirect_location:
                raise CollectionFailure("Redirect rejected; the operator must configure the final URL.", response.status_code)
            response.raise_for_status()
            chunks, count = [], 0
            for chunk in response.iter_bytes():
                count += len(chunk)
                if count > max_bytes:
                    raise ValueError(f"Response exceeds max_bytes={max_bytes}")
                chunks.append(chunk)
            return b"".join(chunks), str(response.url), response.headers.get("content-type", ""), response.status_code


def css_text(node, selector):
    if not selector:
        return ""
    values = []
    for item in node.css(selector):
        if hasattr(item, "get_all_text"):
            values.append(item.get_all_text(separator=" ", strip=True))
        else:
            values.append(str(item))
    return clean(" ".join(values))


def collection_transport(source, *, direct_http):
    if direct_http:
        return "httpx"
    return "scrapling" if source["kind"] == "html" else source.get("transport", "httpx")


def fetch_records(source, *, direct_http=False):
    kind, records = source["kind"], []
    limit = int(source.get("limit", 20))
    transport = collection_transport(source, direct_http=direct_http)
    if kind == "html":
        if direct_http:
            from scrapling import Selector
            content, final_url, content_type, status = download(source, direct_http=True)
            page = Selector(content, url=final_url)
            evidence = {"transport": transport, "http_status": status, "fetched_url": final_url, "content_type": content_type}
        else:
            from scrapling.fetchers import Fetcher
            page = Fetcher.get(source["url"], timeout=float(source.get("timeout", 30)))
            if int(page.status) >= 400:
                raise CollectionFailure(f"HTTP {page.status}", int(page.status))
            evidence = {"transport": transport, "http_status": int(page.status), "fetched_url": str(page.url)}
        nodes = page.css(source["item_selector"]) if source.get("item_selector") else [page]
        selectors = source.get("selectors", {})
        for node in list(nodes)[:limit]:
            title = css_text(node, selectors.get("title", "title"))
            body = css_text(node, selectors.get("content", "main, article"))
            url = css_text(node, selectors.get("url"))
            if not url and not source.get("item_selector"):
                url = source["url"]
            record = {"title": title, "url": urljoin(source["url"], url) if url else None,
                      "content": body, "published_at": css_text(node, selectors.get("published_at")),
                      "source_id": css_text(node, selectors.get("source_id"))}
            for key, selector in selectors.items():
                if key not in {"title", "url", "content", "published_at", "source_id"}:
                    record[key] = css_text(node, selector) or None
            records.append(record)
    else:
        content, final_url, content_type, status = download(source, direct_http=direct_http)
        evidence = {"transport": transport, "http_status": status, "fetched_url": final_url, "content_type": content_type}
        if kind == "rss":
            import feedparser
            feed = feedparser.parse(content)
            if feed.bozo and not feed.entries:
                raise CollectionFailure(f"Invalid RSS/Atom: {type(feed.bozo_exception).__name__}", status)
            for entry in feed.entries[:limit]:
                text = entry.get("content", [{}])[0].get("value") if entry.get("content") else entry.get("summary", "")
                records.append({"title": entry.get("title"), "url": entry.get("link"),
                                "content": plain(text), "source_id": entry.get("id", entry.get("guid")),
                                "published_at": entry.get("published", entry.get("updated"))})
        elif kind == "json":
            try:
                payload = json.loads(content)
            except (ValueError, UnicodeError) as exc:
                raise CollectionFailure(f"Invalid JSON: {type(exc).__name__}", status) from exc
            rows = value_at(payload, source.get("records_path", "$"))
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                raise CollectionFailure("records_path did not select an array/object", status)
            rows = [row for row in rows if all(value_at(row, key) == expected for key, expected in source.get("record_filter", {}).items())]
            if source.get("item_url") and len(rows) != 1:
                raise CollectionFailure("A fixed item_url requires exactly one matched record", status)
            for row in rows[:limit]:
                record = {key: value_at(row, path) for key, path in source["fields"].items()}
                if source.get("item_url"):
                    record["url"] = source["item_url"]
                if source.get("content_format") == "html":
                    record["content"] = plain(record.get("content"))
                records.append(record)
        elif kind == "pdf":
            from pypdf import PdfReader
            if not content.startswith(b"%PDF-"):
                raise CollectionFailure("Response is not a PDF", status)
            reader = PdfReader(io.BytesIO(content))
            max_pages = int(source.get("max_pages", 200))
            if direct_http:
                max_pages = min(max_pages, 200)
            if len(reader.pages) > max_pages:
                raise CollectionFailure("PDF page limit exceeded; specify a bounded document", status)
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
            if not text.strip():
                raise CollectionFailure("PDF contains no extractable text; OCR adapter required", status)
            records.append({"title": source.get("title") or (reader.metadata.title if reader.metadata else None),
                            "url": final_url, "content": text, "published_at": source.get("published_at")})
    if not records:
        raise CollectionFailure("No records selected; empty feed/page is unverified, not 'no new information'", evidence["http_status"])
    for record in records:
        record["_fetch_evidence"] = evidence
    return records


def normalize(record, source):
    title, content = clean(record.get("title")), clean(record.get("content"))
    if not content:
        raise ValueError("Empty extracted content; adjust selectors/fields or use a full-text source")
    if (len(content) < 2000 and re.search(r"verify you are human|checking your browser|just a moment|enable javascript and cookies|captcha", content, re.I)
            and source["kind"] == "html"):
        raise ValueError("Possible access challenge; content extraction not verified")
    url = urljoin(source["url"], clean(record.get("url"))) if record.get("url") else source["url"]
    canonical = canonical_url(url)
    fact_fields = {key: value if value is not None and not (isinstance(value, str) and not value.strip()) else UNKNOWN for key, value in record.items()
                   if key not in {"title", "url", "content", "published_at", "source_id", "_fetch_evidence"}}
    doc_hash = hashlib.sha256(json.dumps([title, content, fact_fields], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    dates = publication(record.get("published_at"), source.get("source_timezone"))
    unknown = [key for key, value in {"title": title, "published_at": dates["published_at"]}.items() if not value or value == UNKNOWN]
    if not record.get("url"):
        unknown.append("item_url")
        if not record.get("source_id"):
            unknown.append("stable_source_record_id")
    unknown.extend("fact_fields." + key for key, value in fact_fields.items() if value == UNKNOWN)
    identity = canonical if record.get("url") else "source-record:" + hashlib.sha256((source["id"] + ":" + (clean(record.get("source_id")) or doc_hash)).encode("utf-8")).hexdigest()
    return {"title": title or UNKNOWN, "url": url, "canonical_url": canonical, "identity_key": identity, "source": source["id"],
            "category": source["category"], **dates, "collected_at": now(), "fact_excerpt": content[:1600],
            "analysis": [], "content": content, "content_sha256": doc_hash, "unknown_fields": unknown,
            "fact_fields": fact_fields,
            "fact_field_times": {key: publication(fact_fields.get(key), source.get("source_timezone")) for key in source.get("datetime_fields", [])},
            "fetch_evidence": record.get("_fetch_evidence", {"transport": "unknown", "http_status": None}),
            "source_record_id": clean(record.get("source_id")) or UNKNOWN}


def filter_item(item, source, config):
    reasons = []
    keywords = source.get("keywords", config.get("keywords", []))
    if keywords and not any(str(word).casefold() in (item["title"] + " " + item["content"]).casefold() for word in keywords):
        reasons.append("keyword_mismatch")
    for key, compare in (("date_from", lambda a, b: a < b), ("date_to", lambda a, b: a > b)):
        bound = source.get(key, config.get(key))
        if bound and item["published_date"] != UNKNOWN and compare(item["published_date"], bound):
            reasons.append(key)
    item["date_filter_status"] = "unknown_date_retained" if (source.get("date_from", config.get("date_from")) or source.get("date_to", config.get("date_to"))) and item["published_date"] == UNKNOWN else "evaluated"
    return reasons


def database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, config_json TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, mode TEXT, status TEXT, result_json TEXT);
    CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, canonical_url TEXT NOT NULL, content_sha256 TEXT NOT NULL, current_json TEXT NOT NULL, first_seen TEXT, last_seen TEXT);
    CREATE INDEX IF NOT EXISTS item_hash ON items(content_sha256);
    CREATE TABLE IF NOT EXISTS aliases(canonical_url TEXT PRIMARY KEY, item_id TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS provenance(item_id TEXT, source_id TEXT, url TEXT, first_seen TEXT, last_seen TEXT, PRIMARY KEY(item_id,source_id,url));
    CREATE TABLE IF NOT EXISTS versions(item_id TEXT, version INTEGER, observed_at TEXT, content_sha256 TEXT, item_json TEXT, PRIMARY KEY(item_id,version));
    CREATE TABLE IF NOT EXISTS errors(id TEXT PRIMARY KEY, run_id TEXT, source_id TEXT, occurred_at TEXT, error_type TEXT, message TEXT);
    CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, created_at TEXT, run_id TEXT, event_type TEXT, payload_json TEXT, status TEXT DEFAULT 'pending');
    CREATE TABLE IF NOT EXISTS source_health(source_id TEXT PRIMARY KEY, fingerprint TEXT, observed_at TEXT);
    CREATE TABLE IF NOT EXISTS source_monitors(source_id TEXT PRIMARY KEY, baseline_at TEXT);
    """)
    return db


def remember(db, item):
    original = db.execute("SELECT i.* FROM aliases a JOIN items i ON i.id=a.item_id WHERE a.canonical_url=?", (item["identity_key"],)).fetchone()
    if original and json.loads(original["current_json"]).get("identity_key", original["canonical_url"]) != item["identity_key"] and original["content_sha256"] != item["content_sha256"]:
        original = None  # A previously identical syndication has diverged; retain both histories.
    state = "unchanged"
    if not original:
        original = db.execute("SELECT * FROM items WHERE content_sha256=? LIMIT 1", (item["content_sha256"],)).fetchone()
        if original:
            state = "duplicate"
    item_id = original["id"] if original else str(uuid.uuid4())
    stored = dict(item, item_id=item_id)
    serialized = json.dumps(stored, ensure_ascii=False)
    if not original:
        state = "new"
        db.execute("INSERT INTO items VALUES(?,?,?,?,?,?)", (item_id, item["canonical_url"], item["content_sha256"], serialized, item["collected_at"], item["collected_at"]))
    elif original["content_sha256"] != item["content_sha256"] or (state != "duplicate" and json.loads(original["current_json"])["published_raw"] != item["published_raw"]):
        state = "changed"
        db.execute("UPDATE items SET content_sha256=?,current_json=?,last_seen=? WHERE id=?", (item["content_sha256"], serialized, item["collected_at"], item_id))
    else:
        db.execute("UPDATE items SET last_seen=? WHERE id=?", (item["collected_at"], item_id))
    db.execute("INSERT INTO aliases VALUES(?,?) ON CONFLICT(canonical_url) DO UPDATE SET item_id=excluded.item_id", (item["identity_key"], item_id))
    db.execute("INSERT INTO provenance VALUES(?,?,?,?,?) ON CONFLICT(item_id,source_id,url) DO UPDATE SET last_seen=excluded.last_seen", (item_id, item["source"], item["url"], item["collected_at"], item["collected_at"]))
    if state in {"new", "changed"}:
        version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM versions WHERE item_id=?", (item_id,)).fetchone()[0]
        db.execute("INSERT INTO versions VALUES(?,?,?,?,?)", (item_id, version, item["collected_at"], item["content_sha256"], serialized))
    stored.pop("content")
    stored["change_status"] = state
    stored["provenance"] = [dict(row) for row in db.execute("SELECT source_id,url FROM provenance WHERE item_id=? ORDER BY source_id,url", (item_id,))]
    return stored


def error_record(db, run_id, source_id, exc):
    error = {"source": source_id, "occurred_at": now(), "error_type": type(exc).__name__, "message": str(exc)[:1000]}
    error["http_status"] = getattr(exc, "http_status", None) or getattr(getattr(exc, "response", None), "status_code", None)
    db.execute("INSERT INTO errors VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), run_id, source_id, error["occurred_at"], error["error_type"], error["message"]))
    return error


def enqueue(db, run_id, event_type, payload, status="pending"):
    db.execute("INSERT INTO outbox(id,created_at,run_id,event_type,payload_json,status) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), now(), run_id, event_type, json.dumps(payload, ensure_ascii=False), status))


def report(result):
    lines = [f"# 信息采集结果（{result['finished_at']}）", "", f"状态：{result['status']}；模式：{result['mode']}。所有时间为北京时间，未知发布时间保持未知。", "", "## 来源检查"]
    for source in result["sources"]:
        lines.append(f"- {source['source']}：{source['status']}；采集 {source['fetched']}，保留 {source['retained']}，过滤 {source['filtered']}，失败 {source['failed_records']}。")
    lines += ["", "## 原文事实摘录"]
    for item in result["items"]:
        title = item["title"].replace("[", "（").replace("]", "）")
        lines += [f"- [{title}]({item['url']}) — {item['change_status']}；来源：{item['source']}；发布时间：{item['published_at']}；采集：{item['collected_at']}", f"  {item['fact_excerpt']}"]
        if item.get("fact_fields"):
            lines.append("  原文字段：" + json.dumps(item["fact_fields"], ensure_ascii=False, sort_keys=True))
        if item["change_status"] == "changed":
            lines.append("  内容变化候选，尚未判断是否构成实质变化。")
        if item["published_precision"] == "date":
            lines.append(f"  原文仅有日期：{item['published_date']}；未补造时刻。")
    lines += ["", "## 分析判断", "未自动生成分析；由 agent 围绕用户问题，对原文事实另行判断并附依据。", "", "## 失败项"]
    lines.extend(f"- {error['source']}：{error['error_type']} — {error['message']}" for error in result["errors"])
    if not result["errors"]:
        lines.append("本次无采集失败。")
    lines += ["", "## 通知", f"本地待发送事件：{result['outbox_created']}。未调用任何通讯工具。"]
    return "\n".join(lines) + "\n"


def run(config, data_dir, mode="once", *, direct_http=False):
    validate_config(config)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    db = database(data_dir / "history.sqlite3")
    run_id, started = str(uuid.uuid4()), now()
    result = {"run_id": run_id, "started_at": started, "mode": mode, "timezone": "Asia/Shanghai", "sources": [], "items": [], "errors": [], "outbox_created": 0}
    db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", (run_id, started, None, mode, "running", None))
    db.commit()
    for source in config["sources"]:
        db.execute("INSERT INTO sources VALUES(?,?) ON CONFLICT(id) DO UPDATE SET config_json=excluded.config_json", (source["id"], json.dumps(source, ensure_ascii=False)))
        baseline = mode == "monitor" and not db.execute("SELECT 1 FROM source_monitors WHERE source_id=?", (source["id"],)).fetchone()
        notify_initial = source.get("notify_initial", config.get("notify_initial", False))
        summary = {"source": source["id"], "url": source["url"], "kind": source["kind"], "transport": collection_transport(source, direct_http=direct_http), "http_status": None, "baseline_run": bool(baseline), "status": "success", "fetched": 0, "retained": 0, "filtered": 0, "failed_records": 0, "filter_reasons": {}}
        try:
            records = fetch_records(source, direct_http=direct_http)
            summary["http_status"] = records[0].get("_fetch_evidence", {}).get("http_status") if records else None
            summary["fetched"] = len(records)
            for record in records:
                try:
                    normalized = normalize(record, source)
                    reasons = filter_item(normalized, source, config)
                    if reasons:
                        summary["filtered"] += 1
                        for reason in reasons:
                            summary["filter_reasons"][reason] = summary["filter_reasons"].get(reason, 0) + 1
                        continue
                    item = remember(db, normalized)
                    result["items"].append(item)
                    summary["retained"] += 1
                    if mode == "monitor" and item["change_status"] in {"new", "changed"} and (not baseline or notify_initial):
                        if item["change_status"] == "changed":
                            enqueue(db, run_id, "change_candidate", item, "needs_review")
                        else:
                            enqueue(db, run_id, "new", item)
                        result["outbox_created"] += 1
                except Exception as exc:
                    summary["failed_records"] += 1
                    result["errors"].append(error_record(db, run_id, source["id"], exc))
            if summary["failed_records"]:
                summary["status"] = "partial_failure" if summary["retained"] or summary["filtered"] else "failed"
            elif summary["filtered"] and not summary["retained"]:
                summary["status"] = "success_no_matching_items"
        except Exception as exc:
            summary["status"] = "failed"
            summary["failed_records"] += 1
            result["errors"].append(error_record(db, run_id, source["id"], exc))
            summary["http_status"] = result["errors"][-1]["http_status"]
        if mode == "monitor":
            if baseline and (summary["retained"] or summary["filtered"]):
                db.execute("INSERT OR IGNORE INTO source_monitors VALUES(?,?)", (source["id"], now()))
            source_errors = [e for e in result["errors"] if e["source"] == source["id"]]
            fingerprint = hashlib.sha256(json.dumps([summary["status"], [(e["error_type"], e["message"]) for e in source_errors]], ensure_ascii=False).encode("utf-8")).hexdigest()
            prior = db.execute("SELECT fingerprint FROM source_health WHERE source_id=?", (source["id"],)).fetchone()
            if summary["status"] in {"failed", "partial_failure"} and (not prior or prior[0] != fingerprint):
                enqueue(db, run_id, "collection_failure", {"source": summary, "errors": source_errors})
                result["outbox_created"] += 1
            db.execute("INSERT INTO source_health VALUES(?,?,?) ON CONFLICT(source_id) DO UPDATE SET fingerprint=excluded.fingerprint,observed_at=excluded.observed_at", (source["id"], fingerprint, now()))
        result["sources"].append(summary)
        db.commit()
    result["finished_at"] = now()
    result["status"] = "failed" if all(s["status"] == "failed" for s in result["sources"]) else "partial_failure" if result["errors"] else "success"
    result["counts"] = {state: sum(item["change_status"] == state for item in result["items"]) for state in ("new", "changed", "unchanged", "duplicate")}
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    db.execute("UPDATE runs SET finished_at=?,status=?,result_json=? WHERE id=?", (result["finished_at"], result["status"], serialized, run_id))
    db.commit()
    db.close()
    (data_dir / "result.json").write_text(serialized + "\n", encoding="utf-8")
    (data_dir / "latest-report.md").write_text(report(result), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--config", required=True)
    run_parser.add_argument("--data-dir", required=True)
    run_parser.add_argument("--mode", choices=("once", "monitor"), default="once")
    validate_parser = sub.add_parser("validate-config")
    validate_parser.add_argument("--config", required=True)
    args = parser.parse_args()
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
        validate_config(config)
        result = run(config, args.data_dir, args.mode) if args.command == "run" else {"status": "valid", "source_count": len(config["sources"])}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result["status"] in {"failed", "partial_failure"} else 0
    except Exception as exc:
        print(json.dumps({"status": "configuration_or_runtime_failure", "error_type": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
