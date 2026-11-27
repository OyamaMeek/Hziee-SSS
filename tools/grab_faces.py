import argparse
import datetime
import hashlib
import http.client
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

DEFAULT_HOST = "124.160.107.92"
DEFAULT_PORT = 1004
FACE_DIR = "/upload/sports/user_face_photo"
_print_lock = threading.Lock()
_local = threading.local()


def log(msg):
    with _print_lock:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        c = http.client.HTTPConnection(DEFAULT_HOST, DEFAULT_PORT, timeout=10)
        _local.conn = c
    return c


def head(path):
    for attempt in range(2):
        try:
            c = conn()
            c.request("HEAD", path)
            r = c.getresponse()
            r.read()
            return r.status, r.getheader("Content-Length")
        except Exception:
            _local.conn = None
            if attempt:
                return 0, None
    return 0, None


def get(path):
    for attempt in range(2):
        try:
            c = conn()
            c.request("GET", path)
            r = c.getresponse()
            body = r.read()
            if r.status == 200:
                return body
        except Exception:
            pass
        _local.conn = None
    return None


def parse_ranges(spec):
    out = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            lo, hi = chunk.split("-", 1)
            out.append((int(lo), int(hi)))
        else:
            out.append((int(chunk), int(chunk)))
    return out


def date_range(lo, hi):
    a = datetime.date.fromisoformat(lo)
    b = datetime.date.fromisoformat(hi)
    return [(a + datetime.timedelta(days=i)).strftime("%Y%m%d") for i in range((b - a).days + 1)]


def find_dates(sid, dates, workers):
    def work(d):
        status, length = head("%s/%s/%s.jpg" % (FACE_DIR, d, sid))
        if status == 200:
            return d, int(length or 0)
        return None

    found = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for item in ex.map(work, dates):
            if item:
                found.append(item)
    return sorted(found)


def is_jpeg(body):
    # 部分对象没有结尾 EOI 标记，只校验 SOI 与 SOF，完整性由解码头和宽高兜底
    if body is None or len(body) < 4 or body[:3] != b"\xff\xd8\xff":
        return False
    return image_size(body)[0] is not None


def fetch(path):
    body = get(path)
    if not is_jpeg(body):
        return None
    return body


def save(out_dir, sid, date, body):
    target_dir = os.path.join(out_dir, "faces", sid)
    os.makedirs(target_dir, exist_ok=True)
    rel = os.path.join("faces", sid, "%s.jpg" % date)
    path = os.path.join(out_dir, rel)
    with open(path, "wb") as fh:
        fh.write(body)
    return rel.replace(os.sep, "/"), len(body), hashlib.sha256(body).hexdigest()


def image_size(body):
    i = 2
    while i < len(body) - 9:
        if body[i] != 0xFF:
            i += 1
            continue
        marker = body[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            h = int.from_bytes(body[i + 5:i + 7], "big")
            w = int.from_bytes(body[i + 7:i + 9], "big")
            return w, h
        seg = int.from_bytes(body[i + 2:i + 4], "big")
        i += 2 + seg
    return None, None


def write_manifest(path, old_rows, new_rows):
    merged = {}
    for row in old_rows + new_rows:
        merged[(row["sid"], row["date"])] = row
    rows = [merged[k] for k in sorted(merged)]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return len(rows)


def load_manifest(path):
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def grab(out_dir, sid, dates, workers, keep_all, force):
    found = find_dates(sid, dates, workers)
    if not found:
        return []
    if not keep_all:
        found = [found[-1]]
    rows = []
    for date, length in found:
        rel = "faces/%s/%s.jpg" % (sid, date)
        path = os.path.join(out_dir, rel)
        if not force and os.path.exists(path) and os.path.getsize(path) == length:
            body = open(path, "rb").read()
        else:
            body = fetch("%s/%s/%s.jpg" % (FACE_DIR, date, sid))
        if body is None:
            log("FAIL %s %s %d bytes (not jpeg)" % (sid, date, length))
            continue
        rel, size, digest = save(out_dir, sid, date, body)
        w, h = image_size(body)
        rows.append({
            "sid": sid,
            "date": date,
            "path": "/%s/%s/%s.jpg" % (FACE_DIR.strip("/"), date, sid),
            "file": rel,
            "size": size,
            "sha256": digest,
            "width": w,
            "height": h,
            "placeholder": size < 200,
        })
        log("OK %s %s %d bytes %sx%s" % (sid, date, size, w, h))
    return rows


def scan_dir(out_dir, date, ranges, workers, force, sids_out):
    targets = []
    for lo, hi in ranges:
        targets.extend(range(lo, hi + 1))
    log("scanning %s over %d ids" % (date, len(targets)))

    def work(sid):
        status, length = head("%s/%s/%09d.jpg" % (FACE_DIR, date, sid))
        if status == 200:
            return sid, int(length or 0)
        return None

    hits = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for item in ex.map(work, targets):
            if item:
                hits.append(item)
    log("hits %d" % len(hits))
    rows = []
    for sid, length in hits:
        sid = "%09d" % sid
        rel = "faces/%s/%s.jpg" % (sid, date)
        path = os.path.join(out_dir, rel)
        if not force and os.path.exists(path) and os.path.getsize(path) == length:
            body = open(path, "rb").read()
        else:
            body = fetch("%s/%s/%s.jpg" % (FACE_DIR, date, sid))
        if body is None:
            log("FAIL %s %d bytes (not jpeg)" % (sid, length))
            continue
        rel, size, digest = save(out_dir, sid, date, body)
        w, h = image_size(body)
        rows.append({
            "sid": sid,
            "date": date,
            "path": "/%s/%s/%s.jpg" % (FACE_DIR.strip("/"), date, sid),
            "file": rel,
            "size": size,
            "sha256": digest,
            "width": w,
            "height": h,
            "placeholder": size < 200,
        })
    if sids_out:
        with open(sids_out, "w", encoding="utf-8") as fh:
            for sid, _ in sorted(hits):
                fh.write("%09d\n" % sid)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sids", default="")
    ap.add_argument("--sids-file", default="")
    ap.add_argument("--dir", default="")
    ap.add_argument("--range", default="")
    ap.add_argument("--date-from", default="2024-01-01")
    ap.add_argument("--date-to", default=datetime.date.today().isoformat())
    ap.add_argument("--workers", type=int, default=64)
    ap.add_argument("--out", default="data")
    ap.add_argument("--all-versions", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--sids-out", default="")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    manifest_path = os.path.join(args.out, "faces.jsonl")
    old = load_manifest(manifest_path)
    rows = []

    if args.dir:
        ranges = parse_ranges(args.range)
        rows = scan_dir(args.out, args.dir, ranges, args.workers, args.force, args.sids_out)
    else:
        sids = [s.strip() for s in args.sids.split(",") if s.strip()]
        if args.sids_file:
            with open(args.sids_file, encoding="utf-8") as fh:
                sids.extend(line.strip() for line in fh if line.strip())
        sids = sorted(set(sids))
        dates = date_range(args.date_from, args.date_to)
        log("students %d, dates %d" % (len(sids), len(dates)))
        for sid in sids:
            rows.extend(grab(args.out, sid, dates, args.workers, args.all_versions, args.force))

    total = write_manifest(manifest_path, old, rows)
    log("manifest %s rows %d" % (manifest_path, total))


if __name__ == "__main__":
    main()
