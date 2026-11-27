# Hziee-SSS 证据目录

SSS 校园跑刷脸打卡照片未授权访问的评估数据。2026-11-27 采集。

## 目录

```
data/sessions.jsonl   命中会话原文，16 条，key 为 runTouch:<学号>
data/hits.jsonl       照片路径清单，25 条，含姓名/学号/打卡时间/deviceId/sportRecordId
data/verify.jsonl     25 条路径的 HEAD 验证结果：status / ctype / length
data/scan.log         50,000 个学号遍历的完整日志
report/scope.md       范围统计
tools/harvest.py      分阶段采集脚本（扫描 / 取路径 / 下载 / HEAD 验证）
tools/grab_all.py     批量保存脚本（一条命令扫描 + 下载 + 断点续传 + 清单）
tools/report.py       统计生成脚本
tools/README.md       脚本用法
```

`data/` 下含真实姓名、学号与 deviceId 的采集结果只在本地保留，不纳入版本库；仓库内保留脚本、统计报告与 `data/summary.json`。

## 数据规模

| 项 | 数值 |
| --- | --- |
| 扫描学号 | 50,000 |
| 有效会话 | 16 |
| 打卡记录 | 30 |
| 照片路径 | 25 |
| 匿名可读 | 25 / 25 |
| 合计字节 | 2,083,803 |

## 批量保存照片

```bash
python3 tools/grab_all.py --all --workers 32 --batch 64 --out data    # 已知年级段 80,000 个学号
python3 tools/grab_all.py --full --workers 32 --batch 64 --out data   # 完整六位空间 800 万
python3 tools/grab_all.py --full --out data                           # 中断后继续
```

扫描走 HTTP 流水线，实测约 900 个学号/秒。

照片落在 `data/photos/<学号>/<uuid>.jpg`，元数据在 `data/manifest.jsonl`，已扫学号记录在 `data/state/scanned.txt`。

## 复验

```bash
python3 tools/harvest.py --verify --out <输出目录>
```

对 data/hits.jsonl 中每条路径发 HEAD 请求，不取图片字节，逐条核对 `200 image/jpeg` 与 Content-Length。

## 说明

sessions.jsonl 与 hits.jsonl 含真实姓名与学号，仅限内部评估与整改使用。照片本体未存放在本目录。
