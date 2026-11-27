import argparse
import collections
import json
import os
import re


def load(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def grade_of(sid):
    sid = str(sid)
    return sid[:3] if len(sid) >= 6 else "unknown"


def main():
    ap = argparse.ArgumentParser(description="把 sessions.jsonl 汇总成范围统计")
    ap.add_argument("--out", default="out")
    ap.add_argument("--scanned", type=int, default=0, help="本轮扫描的学号总数")
    args = ap.parse_args()

    sessions = {}
    for row in load(os.path.join(args.out, "sessions.jsonl")):
        sessions[row.get("sid")] = row
    hits = load(os.path.join(args.out, "hits.jsonl"))

    per_grade = collections.defaultdict(lambda: {"students": 0, "records": 0, "photos": 0})
    dates = collections.Counter()
    devices = set()
    total_records = 0
    total_photos = 0
    photo_paths = set()

    for sid, row in sessions.items():
        recs = row.get("records") or []
        g = grade_of(sid)
        per_grade[g]["students"] += 1
        per_grade[g]["records"] += len(recs)
        total_records += len(recs)
        for rec in recs:
            d = (rec.get("clockingTime") or "")[:10]
            if d:
                dates[d] += 1
            if rec.get("deviceId"):
                devices.add(rec["deviceId"])
            p = rec.get("punchRecordImg")
            if p:
                per_grade[g]["photos"] += 1
                total_photos += 1
                photo_paths.add(p)

    lines = []
    lines.append("# SSS 打卡照片暴露面统计")
    lines.append("")
    lines.append("| 项 | 数值 |")
    lines.append("| --- | --- |")
    lines.append("| 扫描学号数 | %d |" % args.scanned)
    lines.append("| 在线会话（有效） | %d |" % len(sessions))
    lines.append("| 打卡记录总数 | %d |" % total_records)
    lines.append("| 照片路径总数 | %d |" % total_photos)
    lines.append("| 去重照片路径 | %d |" % len(photo_paths))
    lines.append("| 涉及 deviceId | %d |" % len(devices))
    lines.append("| 记录日期跨度 | %s" % (
        ("%s ~ %s" % (min(dates), max(dates))) if dates else "无"))
    lines.append("")
    lines.append("## 按年级段")
    lines.append("")
    lines.append("| 段前三位 | 学生数 | 打卡记录 | 照片路径 |")
    lines.append("| --- | --- | --- | --- |")
    for g in sorted(per_grade):
        v = per_grade[g]
        lines.append("| %s | %d | %d | %d |" % (g, v["students"], v["records"], v["photos"]))
    lines.append("")
    if dates:
        lines.append("## 打卡日期分布")
        lines.append("")
        lines.append("| 日期 | 记录数 |")
        lines.append("| --- | --- |")
        for d in sorted(dates):
            lines.append("| %s | %d |" % (d, dates[d]))
        lines.append("")
    if hits:
        done = [h for h in hits if h.get("status") == 200]
        lines.append("## 下载结果")
        lines.append("")
        lines.append("| 项 | 数值 |")
        lines.append("| --- | --- |")
        lines.append("| 已下载 | %d |" % len(done))
        lines.append("| 字节合计 | %d |" % sum(h.get("size") or 0 for h in hits))
        lines.append("")
    text = "\n".join(lines)
    dest = os.path.join(args.out, "scope.md")
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    print("-> %s" % dest)


if __name__ == "__main__":
    main()
