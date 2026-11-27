import argparse
import hashlib
import http.client
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

DEFAULT_HOST = "124.160.107.92"
DEFAULT_PORT = 1004
REDIS_PATH = "/sss/api/lcplogics/redisGetValue"
REDIS_HEADERS = {
    "Content-Type": "application/json",
    "DomainName": "sss",
    "lcap-calllogic-uuid": "/runTouch/0",
}

_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()


class Client:
    def __init__(self, host, port, timeout, source_address=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.source_address = source_address

    def _conn(self):
        src = (self.source_address, 0) if self.source_address else None
        return http.client.HTTPConnection(
            self.host, self.port, timeout=self.timeout, source_address=src
        )

    def read_session(self, sid, retries=3):
        body = json.dumps({"query": "runTouch:%s" % sid})
        last = None
        for attempt in range(retries):
            conn = None
            try:
                conn = self._conn()
                conn.request("POST", REDIS_PATH, body=body, headers=REDIS_HEADERS)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                conn.close()
                conn = None
            except Exception as exc:
                last = "%s: %s" % (type(exc).__name__, exc)
                if conn is not None:
                    conn.close()
                time.sleep(0.2 * (attempt + 1))
                continue

            if status != 200:
                return {"sid": sid, "status": status, "records": [], "raw_len": len(raw)}
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                return {"sid": sid, "status": status, "records": [],
                        "error": "outer_json: %s" % exc, "raw_len": len(raw)}

            data = payload.get("Data")
            if not data:
                return {"sid": sid, "status": status, "records": [], "raw_len": len(raw)}
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except Exception as exc:
                    return {"sid": sid, "status": status, "records": [],
                            "error": "inner_json: %s" % exc, "raw_len": len(raw)}
            recs = data.get("punchRecords") or []
            return {"sid": sid, "status": status, "records": recs, "raw_len": len(raw)}
        return {"sid": sid, "status": 0, "records": [], "error": last or "retry exhausted"}

    def head(self, path, retries=3):
        last = None
        for attempt in range(retries):
            conn = None
            try:
                conn = self._conn()
                conn.request("HEAD", path)
                resp = conn.getresponse()
                info = {
                    "status": resp.status,
                    "ctype": resp.getheader("Content-Type") or "",
                    "length": resp.getheader("Content-Length") or "",
                    "last_modified": resp.getheader("Last-Modified") or "",
                    "etag": resp.getheader("ETag") or "",
                    "error": None if resp.status == 200 else "http_%d" % resp.status,
                }
                resp.read()
                conn.close()
                return info
            except Exception as exc:
                last = "%s: %s" % (type(exc).__name__, exc)
                if conn is not None:
                    conn.close()
                time.sleep(0.2 * (attempt + 1))
        return {"status": 0, "ctype": "", "length": "", "last_modified": "",
                "etag": "", "error": last or "retry exhausted"}

    def download(self, path, dest, retries=3):
        last = None
        for attempt in range(retries):
            conn = None
            try:
                conn = self._conn()
                conn.request("GET", path)
                resp = conn.getresponse()
                status = resp.status
                ctype = resp.getheader("Content-Type") or ""
                blob = resp.read()
                conn.close()
                conn = None
            except Exception as exc:
                last = "%s: %s" % (type(exc).__name__, exc)
                if conn is not None:
                    conn.close()
                time.sleep(0.2 * (attempt + 1))
                continue

            if status != 200:
                return {"status": status, "ctype": ctype, "size": len(blob),
                        "error": "http_%d" % status}
            if len(blob) < 4 or blob[0:2] != b"\xff\xd8":
                return {"status": status, "ctype": ctype, "size": len(blob),
                        "error": "not_jpeg"}
            tmp = dest + ".part"
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, dest)
            return {"status": status, "ctype": ctype, "size": len(blob),
                    "sha256": hashlib.sha256(blob).hexdigest(), "error": None}
        return {"status": 0, "ctype": "", "size": 0, "error": last or "retry exhausted"}


def parse_ranges(spec):
    out = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            lo, hi = chunk.split("-", 1)
            lo, hi = int(lo), int(hi)
            if hi < lo:
                lo, hi = hi, lo
            out.extend(range(lo, hi + 1))
        else:
            out.append(int(chunk))
    return out


def build_sids(args):
    sids = []
    if args.file:
        with open(args.file, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    sids.append(line)
    if args.range:
        sids.extend(str(n) for n in parse_ranges(args.range))
    if args.sids:
        sids.extend(s.strip() for s in args.sids.split(",") if s.strip())
    seen = set()
    uniq = []
    for sid in sids:
        if sid not in seen:
            seen.add(sid)
            uniq.append(sid)
    return uniq


def safe_name(sid):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in sid)


def run_verify(client, args, hits_path):
    verify_path = os.path.join(args.out, "verify.jsonl")
    rows = []
    if not os.path.exists(hits_path):
        log("缺少 %s" % hits_path)
        return 2
    with open(hits_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    paths = []
    seen = set()
    for row in rows:
        p = row.get("path")
        if p and p not in seen:
            seen.add(p)
            paths.append((p, row))
    log("[verify] %d 张去重路径，开始 HEAD 验证" % len(paths))
    ok = 0
    bad = 0
    total = 0
    with open(verify_path, "w", encoding="utf-8") as vfh, \
            ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(client.head, p): (p, row) for p, row in paths}
        for fut in as_completed(futures):
            p, row = futures[fut]
            try:
                info = fut.result()
            except Exception as exc:
                info = {"status": 0, "error": str(exc)}
            rec = {
                "sid": row.get("sid"),
                "createdBy": row.get("createdBy"),
                "clockingTime": row.get("clockingTime"),
                "path": p,
                "status": info.get("status"),
                "ctype": info.get("ctype"),
                "length": info.get("length"),
                "last_modified": info.get("last_modified"),
                "etag": info.get("etag"),
                "error": info.get("error"),
            }
            vfh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            vfh.flush()
            if info.get("error") is None:
                ok += 1
                try:
                    total += int(info.get("length") or 0)
                except ValueError:
                    pass
            else:
                bad += 1
                log("[bad  ] %s  %s  %s" % (rec["sid"], p, info.get("error")))
            if (ok + bad) % 50 == 0:
                log("[verify] %d/%d 可匿名读取 %d 失败 %d" % (ok + bad, len(paths), ok, bad))
    log("[verify] 完成：%d 张可匿名读取，%d 张失败，合计 %d 字节" % (ok, bad, total))
    log("[verify] -> %s" % verify_path)
    return 0


def main():
    ap = argparse.ArgumentParser(description="Collect SSS punch-record face photos by student id.")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--sids", help="逗号分隔的学号")
    ap.add_argument("--range", help="学号区间，例如 259050000-259059999，可逗号分隔多段")
    ap.add_argument("--file", help="学号列表文件，每行一个")
    ap.add_argument("--out", default="out", help="输出目录")
    ap.add_argument("--workers", type=int, default=24, help="并发线程数")
    ap.add_argument("--timeout", type=float, default=8.0, help="单请求超时秒数")
    ap.add_argument("--scan-only", action="store_true", help="只读会话，不下载照片")
    ap.add_argument("--fetch-only", action="store_true", help="跳过扫描，直接用已有 sessions.jsonl 下载")
    ap.add_argument("--verify", action="store_true", help="对 hits.jsonl 全部路径做 HEAD 验证，不取图片字节")
    ap.add_argument("--source-address", help="绑定本地源 IP（可选）")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    photos_dir = os.path.join(args.out, "photos")
    os.makedirs(photos_dir, exist_ok=True)
    sessions_path = os.path.join(args.out, "sessions.jsonl")
    hits_path = os.path.join(args.out, "hits.jsonl")
    client = Client(args.host, args.port, args.timeout, args.source_address)

    if args.verify:
        return run_verify(client, args, hits_path=os.path.join(args.out, "hits.jsonl"))

    hits = []
    targets = []

    if not args.fetch_only:
        sids = build_sids(args)
        if not sids:
            log("没有学号：用 --sids / --range / --file 指定")
            return 2
        log("[scan] %d 个学号，%d 线程 -> %s:%d" % (len(sids), args.workers, args.host, args.port))
        started = time.time()
        done = 0
        with open(sessions_path, "a", encoding="utf-8") as sfh:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(client.read_session, sid): sid for sid in sids}
                for fut in as_completed(futures):
                    sid = futures[fut]
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = {"sid": sid, "status": 0, "records": [], "error": str(exc)}
                    done += 1
                    recs = res.get("records") or []
                    if recs:
                        sfh.write(json.dumps(res, ensure_ascii=False) + "\n")
                        sfh.flush()
                        imgs = [r for r in recs if r.get("punchRecordImg")]
                        log("[hit ] %s  %d 条打卡  %d 张照片  %s" % (
                            sid, len(recs), len(imgs),
                            recs[0].get("createdBy", "")))
                        for rec in recs:
                            p = rec.get("punchRecordImg")
                            if p:
                                hits.append({
                                    "sid": sid,
                                    "path": p,
                                    "createdBy": rec.get("createdBy"),
                                    "jobNumber": rec.get("jobNumber"),
                                    "clockingTime": rec.get("clockingTime"),
                                    "deviceId": rec.get("deviceId"),
                                    "sportRecordId": rec.get("sportRecordId"),
                                })
                    if done % 200 == 0 or done == len(sids):
                        elapsed = max(time.time() - started, 1e-6)
                        log("[scan] %d/%d  命中 %d 学号 / %d 张   %.0f 请求/秒" % (
                            done, len(sids), len({h["sid"] for h in hits}), len(hits),
                            done / elapsed))
    else:
        if not os.path.exists(sessions_path):
            log("缺少 %s，先跑一次扫描" % sessions_path)
            return 2
        seen_sids = set()
        pooled = []
        with open(sessions_path, "r", encoding="utf-8") as sfh:
            for line in sfh:
                line = line.strip()
                if not line:
                    continue
                res = json.loads(line)
                if res.get("sid") in seen_sids:
                    continue
                seen_sids.add(res.get("sid"))
                pooled.append(res)
        for res in pooled:
            for rec in res.get("records") or []:
                p = rec.get("punchRecordImg")
                if p:
                    hits.append({
                        "sid": res.get("sid"),
                        "path": p,
                        "createdBy": rec.get("createdBy"),
                        "jobNumber": rec.get("jobNumber"),
                        "clockingTime": rec.get("clockingTime"),
                        "deviceId": rec.get("deviceId"),
                        "sportRecordId": rec.get("sportRecordId"),
                    })
        log("[fetch] 从 %s 载入 %d 张照片记录" % (sessions_path, len(hits)))

    with open(hits_path, "w", encoding="utf-8") as hfh:
        for h in hits:
            hfh.write(json.dumps(h, ensure_ascii=False) + "\n")
    log("[hits ] %d 条照片路径 -> %s" % (len(hits), hits_path))

    if args.scan_only or not hits:
        return 0

    jobs = []
    seen = set()
    for h in hits:
        if h["path"] in seen:
            continue
        seen.add(h["path"])
        sid_dir = os.path.join(photos_dir, safe_name(h["sid"]))
        dest = os.path.join(sid_dir, os.path.basename(h["path"]))
        if os.path.exists(dest) and os.path.getsize(dest) > 1024:
            h["status"] = "exists"
            h["size"] = os.path.getsize(dest)
            continue
        jobs.append((h, sid_dir, dest))

    log("[fetch] 待下载 %d 张，已存在 %d 张" % (len(jobs), len(hits) - len(jobs)))
    ok = 0
    fail = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {}
        for h, sid_dir, dest in jobs:
            os.makedirs(sid_dir, exist_ok=True)
            futures[pool.submit(client.download, h["path"], dest)] = h
        for fut in as_completed(futures):
            h = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"status": 0, "error": str(exc), "size": 0, "ctype": ""}
            h.update(res)
            if res.get("error") is None:
                ok += 1
            else:
                fail += 1
                log("[fail] %s  %s  %s" % (h["sid"], h["path"], res.get("error")))
            if (ok + fail) % 25 == 0 or (ok + fail) == len(jobs):
                log("[fetch] %d/%d 成功 %d 失败 %d" % (ok + fail, len(jobs), ok, fail))

    with open(hits_path, "w", encoding="utf-8") as hfh:
        for h in hits:
            hfh.write(json.dumps(h, ensure_ascii=False) + "\n")

    students = len({h["sid"] for h in hits})
    total_bytes = sum(h.get("size") or 0 for h in hits)
    log("[done ] 学号 %d  照片 %d  字节 %d  失败 %d" % (students, len(hits), total_bytes, fail))
    log("[done ] 照片目录 %s" % photos_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
