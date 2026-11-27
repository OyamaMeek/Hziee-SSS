import argparse
import hashlib
import http.client
import json
import os
import queue
import socket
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
GRADE_PREFIXES = ("209", "219", "229", "239", "249", "259", "269", "279")
SUFFIX_SPAN = (50000, 59999)
FULL_SPAN = (0, 999999)

_print_lock = threading.Lock()


def log(msg):
    with _print_lock:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()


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


def expand_all(full=False):
    lo, hi = FULL_SPAN if full else SUFFIX_SPAN
    sids = []
    for prefix in GRADE_PREFIXES:
        sids.extend("%s%05d" % (prefix, n) for n in range(lo, hi + 1))
    return sids


def safe_name(sid):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(sid))


def jpeg_info(blob):
    if len(blob) < 4 or blob[0:2] != b"\xff\xd8" or blob[-2:] != b"\xff\xd9":
        return None
    i = 2
    n = len(blob)
    while i + 9 < n:
        if blob[i] != 0xFF:
            i += 1
            continue
        marker = blob[i + 1]
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = (blob[i + 2] << 8) | blob[i + 3]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = (blob[i + 5] << 8) | blob[i + 6]
            width = (blob[i + 7] << 8) | blob[i + 8]
            return {"width": width, "height": height}
        if seg_len < 2:
            break
        i += 2 + seg_len
    return None


def parse_session(sid, status, raw):
    if status != 200:
        return {"sid": sid, "status": status, "records": [], "error": "http_%d" % status}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return {"sid": sid, "status": status, "records": [], "error": "outer_json: %s" % exc}
    data = payload.get("Data")
    if not data:
        return {"sid": sid, "status": status, "records": []}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception as exc:
            return {"sid": sid, "status": status, "records": [],
                    "error": "inner_json: %s" % exc}
    if not isinstance(data, dict):
        return {"sid": sid, "status": status, "records": []}
    return {"sid": sid, "status": status, "records": data.get("punchRecords") or []}


def encode_request(host, port, sid):
    body = json.dumps({"query": "runTouch:%s" % sid})
    head = (
        "POST %s HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Content-Type: application/json\r\n"
        "DomainName: sss\r\n"
        "lcap-calllogic-uuid: /runTouch/0\r\n"
        "Connection: keep-alive\r\n"
        "Content-Length: %d\r\n\r\n"
    ) % (REDIS_PATH, host, port, len(body.encode("utf-8")))
    return head.encode("utf-8") + body.encode("utf-8")


class Pipeline:
    def __init__(self, host, port, timeout, retries):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.retries = retries
        self.sock = None
        self.reader = None

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self.reader = self.sock.makefile("rb")

    def close(self):
        for item in (self.reader, self.sock):
            try:
                if item is not None:
                    item.close()
            except Exception:
                pass
        self.reader = None
        self.sock = None

    def _read_chunked(self):
        parts = []
        while True:
            line = self.reader.readline().strip()
            size = int(line.split(b";")[0], 16)
            if size == 0:
                while True:
                    trailer = self.reader.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            parts.append(self.reader.read(size))
            self.reader.read(2)
        return b"".join(parts)

    def _read_response(self):
        line = self.reader.readline()
        if not line:
            raise ConnectionError("connection closed")
        fields = line.split()
        status = int(fields[1])
        headers = {}
        while True:
            head = self.reader.readline()
            if head in (b"\r\n", b"\n", b""):
                break
            key, _, value = head.partition(b":")
            headers[key.strip().lower()] = value.strip().lower()
        if b"chunked" in headers.get(b"transfer-encoding", b""):
            body = self._read_chunked()
        else:
            length = int(headers.get(b"content-length", b"0") or 0)
            body = self.reader.read(length) if length else b""
        keep = headers.get(b"connection", b"keep-alive") != b"close"
        return status, body, keep

    def request_batch(self, sids):
        results = []
        failed = []
        pending = list(sids)
        for attempt in range(self.retries + 1):
            if not pending:
                break
            try:
                if self.sock is None:
                    self._connect()
                self.sock.sendall(b"".join(
                    encode_request(self.host, self.port, sid) for sid in pending))
                while pending:
                    status, body, keep = self._read_response()
                    results.append((pending.pop(0), status, body))
                    if not keep and pending:
                        raise ConnectionError("closed with %d pending" % len(pending))
            except Exception:
                self.close()
                if attempt == self.retries:
                    failed.extend(pending)
                    pending = []
        return results, failed


class Client:
    def __init__(self, host, port, timeout, source_address=None, retries=3):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.source_address = source_address
        self.retries = retries

    def _conn(self):
        src = (self.source_address, 0) if self.source_address else None
        return http.client.HTTPConnection(
            self.host, self.port, timeout=self.timeout, source_address=src
        )

    def read_session(self, sid):
        body = json.dumps({"query": "runTouch:%s" % sid})
        last = None
        for attempt in range(self.retries):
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
            return parse_session(sid, status, raw)
        return {"sid": sid, "status": 0, "records": [], "error": last or "retry exhausted"}

    def download(self, path):
        last = None
        for attempt in range(self.retries):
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
                if 400 <= status < 500:
                    return {"status": status, "ctype": ctype, "size": len(blob),
                            "error": "http_%d" % status}
                last = "http_%d" % status
                time.sleep(0.2 * (attempt + 1))
                continue
            info = jpeg_info(blob)
            if info is None:
                return {"status": status, "ctype": ctype, "size": len(blob),
                        "error": "not_jpeg"}
            return {"status": status, "ctype": ctype, "size": len(blob),
                    "sha256": hashlib.sha256(blob).hexdigest(),
                    "width": info["width"], "height": info["height"],
                    "blob": blob, "error": None}
        return {"status": 0, "ctype": "", "size": 0, "error": last or "retry exhausted"}


def load_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    return rows


def write_jsonl(path, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def build_sids(args):
    if args.all or args.full:
        sids = expand_all(args.full)
    else:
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


def scanned_path(out):
    return os.path.join(out, "state", "scanned.txt")


def load_scanned(out):
    path = scanned_path(out)
    done = set()
    if not os.path.exists(path):
        return done
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                done.add(line)
    return done


def load_sessions(out):
    sessions = {}
    for row in load_jsonl(os.path.join(out, "sessions.jsonl")):
        sid = row.get("sid")
        if sid is not None and row.get("records"):
            sessions[str(sid)] = row
    return sessions


def scan(client, sids, args, out, on_hit=None):
    scanned = load_scanned(out) if args.resume else set()
    todo = [s for s in sids if s not in scanned]
    sessions = load_sessions(out)
    log("[scan] 待扫 %d 个学号（已扫 %d 跳过，已有会话 %d），%d 连接 x %d 深度 -> %s:%d" % (
        len(todo), len(scanned), len(sessions), args.workers, args.batch,
        args.host, args.port))
    if not todo:
        return sessions

    os.makedirs(os.path.dirname(scanned_path(out)), exist_ok=True)
    session_fh = open(os.path.join(out, "sessions.jsonl"), "a", encoding="utf-8")
    scanned_fh = open(scanned_path(out), "a", encoding="utf-8")
    write_lock = threading.Lock()
    tasks = queue.Queue()
    for start in range(0, len(todo), args.batch):
        tasks.put(todo[start:start + args.batch])

    counters = {"done": 0, "hits": 0, "failed": 0}
    started = time.time()

    def flush(results, failed):
        fresh = []
        with write_lock:
            for sid, status, raw in results:
                res = parse_session(sid, status, raw)
                scanned_fh.write(sid + "\n")
                counters["done"] += 1
                recs = res.get("records") or []
                if recs:
                    sessions[sid] = res
                    session_fh.write(json.dumps(res, ensure_ascii=False) + "\n")
                    counters["hits"] += 1
                    fresh.append((sid, recs))
                    imgs = sum(1 for r in recs if r.get("punchRecordImg"))
                    log("[hit ] %s  %d 条打卡  %d 张照片  %s" % (
                        sid, len(recs), imgs, recs[0].get("createdBy", "")))
            counters["failed"] += len(failed)
            session_fh.flush()
            scanned_fh.flush()
            done = counters["done"]
            if done and done % 2000 < args.batch:
                elapsed = max(time.time() - started, 1e-6)
                rate = done / elapsed
                left = (len(todo) - done) / rate if rate > 0 else 0
                log("[scan] %d/%d  命中 %d 学号  失败 %d  %.0f 个/秒  剩余 %.0f 秒" % (
                    done, len(todo), counters["hits"], counters["failed"], rate, left))
        if on_hit is not None:
            for sid, recs in fresh:
                try:
                    on_hit(sid, recs)
                except Exception as exc:
                    log("[live] %s 下载失败 %s: %s" % (sid, type(exc).__name__, exc))

    def worker():
        pipe = Pipeline(args.host, args.port, args.timeout, args.retries)
        try:
            while True:
                try:
                    batch = tasks.get_nowait()
                except queue.Empty:
                    return
                results, failed = pipe.request_batch(batch)
                flush(results, failed)
        finally:
            pipe.close()

    try:
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(args.workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        session_fh.close()
        scanned_fh.close()

    elapsed = max(time.time() - started, 1e-6)
    log("[scan] 完成 %d 个学号，命中 %d，失败 %d，%.0f 个/秒，用时 %.1f 秒" % (
        counters["done"], counters["hits"], counters["failed"],
        counters["done"] / elapsed, elapsed))
    return sessions


def hit_row(sid, rec):
    path = rec.get("punchRecordImg")
    if not path:
        return None
    if not path.startswith("/"):
        path = "/" + path
    return {
        "path": path,
        "sid": sid,
        "createdBy": rec.get("createdBy"),
        "jobNumber": rec.get("jobNumber"),
        "clockingTime": rec.get("clockingTime"),
        "deviceId": rec.get("deviceId"),
        "sportRecordId": rec.get("sportRecordId"),
        "date": (rec.get("clockingTime") or "")[:10],
        "status": None,
        "size": 0,
        "error": None,
    }


class LiveSink:
    def __init__(self, client, out):
        self.client = client
        self.out = out
        self.lock = threading.Lock()
        self.fh = open(os.path.join(out, "photos_live.jsonl"), "a", encoding="utf-8")

    def photo_path(self, row):
        return os.path.join(self.out, "photos", safe_name(row["sid"]),
                            os.path.basename(row["path"]))

    def handle(self, sid, records):
        for rec in records:
            row = hit_row(sid, rec)
            if row is None:
                continue
            dest = self.photo_path(row)
            row["file"] = os.path.relpath(dest, self.out)
            if os.path.exists(dest) and os.path.getsize(dest) > 1024:
                row.update({"status": 200, "size": os.path.getsize(dest), "error": None})
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                res = self.client.download(row["path"])
                blob = res.pop("blob", None)
                if blob is not None:
                    tmp = dest + ".part"
                    with open(tmp, "wb") as fh:
                        fh.write(blob)
                    os.replace(tmp, dest)
                row.update(res)
            with self.lock:
                self.fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                self.fh.flush()
            log("[save] %s  %s  %s 字节  %s" % (
                row["sid"], os.path.basename(row["path"]), row.get("size"),
                row.get("createdBy")))

    def close(self):
        self.fh.close()


def collect_hits(sessions):
    hits = {}
    for sid, row in sessions.items():
        for rec in row.get("records") or []:
            item = hit_row(sid, rec)
            if item is None:
                continue
            prev = hits.setdefault(item["path"], item)
            if not prev.get("clockingTime") and item.get("clockingTime"):
                prev["clockingTime"] = item["clockingTime"]
    return hits


def write_manifest(path, old, hits):
    rows = dict(old)
    rows.update(hits)
    write_jsonl(path, list(rows.values()))


def fetch(client, hits, args, out):
    photos_dir = os.path.join(out, "photos")
    manifest_path = os.path.join(out, "manifest.jsonl")
    old = {row.get("path"): row for row in load_jsonl(manifest_path)}
    for row in load_jsonl(os.path.join(out, "photos_live.jsonl")):
        if row.get("path"):
            old[row["path"]] = row
    for path, row in old.items():
        if path in hits:
            for key in ("status", "size", "sha256", "width", "height", "error"):
                if row.get(key) is not None:
                    hits[path][key] = row.get(key)

    jobs = []
    skipped = 0
    for path, row in hits.items():
        dest = os.path.join(photos_dir, safe_name(row["sid"]), os.path.basename(path))
        row["file"] = os.path.relpath(dest, out)
        if os.path.exists(dest) and os.path.getsize(dest) > 1024:
            if row.get("error") is not None and args.retry_failed:
                row["status"] = None
                row["error"] = None
                jobs.append((path, row, dest))
                continue
            if row.get("status") != 200:
                row["status"] = 200
                row["size"] = os.path.getsize(dest)
            skipped += 1
            continue
        row["status"] = None
        row["error"] = None
        jobs.append((path, row, dest))

    if args.max_photos:
        jobs = jobs[:args.max_photos]

    log("[fetch] 照片总数 %d，待下载 %d，已存在 %d" % (len(hits), len(jobs), skipped))
    if not jobs:
        write_manifest(manifest_path, old, hits)
        return 0

    ok = 0
    fail = 0
    total = 0
    started = time.time()
    with ThreadPoolExecutor(max_workers=min(args.workers, 16)) as pool:
        futures = {}
        for path, row, dest in jobs:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            futures[pool.submit(client.download, path)] = (row, dest)
        for fut in as_completed(futures):
            row, dest = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"status": 0, "error": str(exc), "size": 0}
            blob = res.pop("blob", None)
            if blob is not None:
                tmp = dest + ".part"
                with open(tmp, "wb") as fh:
                    fh.write(blob)
                os.replace(tmp, dest)
            row.update(res)
            if row.get("error") is None:
                ok += 1
                total += row.get("size") or 0
            else:
                fail += 1
                log("[fail] %s  %s  %s" % (row["sid"], row["path"], row.get("error")))
            if (ok + fail) % 20 == 0 or (ok + fail) == len(jobs):
                elapsed = max(time.time() - started, 1e-6)
                log("[fetch] %d/%d  成功 %d  失败 %d  %.1f 张/秒  已存 %.1f MB" % (
                    ok + fail, len(jobs), ok, fail, (ok + fail) / elapsed, total / 1048576.0))
                write_manifest(manifest_path, old, hits)

    write_manifest(manifest_path, old, hits)
    return fail


def main():
    ap = argparse.ArgumentParser(description="批量保存 SSS 刷脸打卡照片到本地")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--all", action="store_true",
                    help="扫全部已知年级段（%s × %05d-%05d）" % (
                        "/".join(GRADE_PREFIXES), SUFFIX_SPAN[0], SUFFIX_SPAN[1]))
    ap.add_argument("--full", action="store_true",
                    help="扫全部年级段的完整六位学号空间（%s × %06d-%06d，共 800 万）" % (
                        "/".join(GRADE_PREFIXES), FULL_SPAN[0], FULL_SPAN[1]))
    ap.add_argument("--sids", help="逗号分隔的学号")
    ap.add_argument("--range", help="学号区间，例如 259050000-259059999，逗号分隔多段")
    ap.add_argument("--file", help="学号清单文件，每行一个")
    ap.add_argument("--out", default="data", help="输出目录")
    ap.add_argument("--workers", type=int, default=32, help="并发连接数")
    ap.add_argument("--batch", type=int, default=64, help="单连接流水线深度")
    ap.add_argument("--timeout", type=float, default=10.0, help="单请求超时秒数")
    ap.add_argument("--retries", type=int, default=2, help="批次失败重试次数")
    ap.add_argument("--source-address", help="绑定本地源 IP")
    ap.add_argument("--resume", action="store_true", default=True,
                    help="跳过 state/scanned.txt 中已扫过的学号（默认开启）")
    ap.add_argument("--no-resume", dest="resume", action="store_false",
                    help="重扫全部学号")
    ap.add_argument("--scan-only", action="store_true", help="只扫会话，不下载")
    ap.add_argument("--fetch-only", action="store_true", help="跳过扫描，直接用已有 sessions.jsonl")
    ap.add_argument("--retry-failed", action="store_true", help="重新下载此前失败的路径")
    ap.add_argument("--max-photos", type=int, default=0, help="本轮最多下载张数，0 为不限")
    args = ap.parse_args()

    out = args.out
    os.makedirs(os.path.join(out, "photos"), exist_ok=True)
    os.makedirs(os.path.join(out, "state"), exist_ok=True)
    client = Client(args.host, args.port, args.timeout, args.source_address, args.retries)

    if args.fetch_only:
        sessions = load_sessions(out)
        if not sessions:
            log("缺少 %s/sessions.jsonl 中的有效会话，先跑一次扫描" % out)
            return 2
        log("[fetch] 复用 %s/sessions.jsonl 中 %d 个会话" % (out, len(sessions)))
    else:
        sids = build_sids(args)
        if not sids:
            log("没有学号：用 --all / --range / --sids / --file 指定")
            return 2
        live = None
        if not args.scan_only:
            live = LiveSink(client, out)
        try:
            sessions = scan(client, sids, args, out, on_hit=live.handle if live else None)
        finally:
            if live is not None:
                live.close()

    hits = collect_hits(sessions)
    students = len({row["sid"] for row in hits.values()})
    log("[hits ] 学号 %d  会话 %d  照片 %d" % (students, len(sessions), len(hits)))
    write_jsonl(os.path.join(out, "hits.jsonl"), list(hits.values()))

    if args.scan_only or not hits:
        return 0

    fail = fetch(client, hits, args, out)
    done = [row for row in hits.values() if row.get("error") is None]
    total = sum(row.get("size") or 0 for row in hits.values())
    log("[done ] 学号 %d  照片 %d  已保存 %d  失败 %d  合计 %.2f MB" % (
        students, len(hits), len(done), fail, total / 1048576.0))
    log("[done ] 照片目录 %s" % os.path.join(out, "photos"))
    log("[done ] 清单 %s" % os.path.join(out, "manifest.jsonl"))
    summary = {
        "students": students,
        "sessions": len(sessions),
        "photos": len(hits),
        "saved": len(done),
        "failed": fail,
        "bytes": total,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
