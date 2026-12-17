# -*- coding: utf-8 -*-
"""轻影 · 直播清单云端自动更新（在 GitHub Actions 里跑，不用电脑）

做的事（等价本地 publish_live.py 的电视档那一步，但完全自包含）：
  1. 拉订阅源 live.776512.xyz（每天北京时间 06:00 更新，GitHub Actions  suffices）
  2. 解析出纯 TS 线路（电视档）+ hls/m3u8 线路（手机档兜底），按频道名归一
  3. 以本仓现有最新一份清单为基础表（台名/分组/顺序不变），只把线路换成当天新的
  4. 校验（台数、央视/卫视、URL 合法）——不过就整个放弃，保留旧清单
  5. 内容确有变化才发布：写版本化清单 + 更新 live.json + 清旧表（只留最近 3 份）
  6. git 提交推送 + 清 jsDelivr 索引缓存

和本地脚本的区别 / 坑：
  * 基础表来自本仓最新的 live-*.txt，不是主仓 assets/live.txt（云端没有主仓）。
  * live.json 的 lan 字段是给 48 寸老电视的局域网地址（用户电脑上 --serve 的地址），
    云端 runner 的 IP 对它毫无意义 —— 所以原样保留旧值，绝不覆盖。
  * 文件名/version 用真实运行时间（UTC+8），避免同一天多次跑撞名；
    live.json 的 time 写计划时间（最近一个北京 06:30），App 显示稳定；
    built 另存真实生成时间，方便排查 GitHub Actions 延迟。
  * 订阅拉不到 / 解析为空 / 校验不过 / 内容与上版相同 → 都安全跳过，不动仓库。

本地验证：python3 update_live.py --dry-run [--sub-file 本地订阅.m3u]
"""
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.abspath(__file__))
KEEP_FILES = 3
TS_MAX_PER_CHANNEL = 6
HLS_MAX_PER_CHANNEL = 2
TS_SOURCES = ["https://live.776512.xyz"]
CDN_PURGE = "https://purge.jsdelivr.net/gh/Colddew96/qingying-update@main/live.json"
UA = ("Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36")

TS_LINE_RE = re.compile(r"(/udp/|/rtp/|\.ts(\?|$))", re.I)
HLS_LINE_RE = re.compile(r"(\.m3u8|/playlist|tsfile)", re.I)

# 云端不需要绕代理，但显式禁用可避免环境变量里的代理把订阅请求带偏
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(msg):
    print("[%s] %s" % (datetime.now(timezone(timedelta(hours=8)))
                       .strftime("%Y-%m-%d %H:%M:%S"), msg))


def fetch(url, timeout=20):
    """返回 (状态码, 文本)；失败给 (-1, '')。503/429 带退避重试。"""
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with OPENER.open(req, timeout=timeout) as r:
                return r.getcode(), r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code in (503, 429) and attempt < 2:
                time.sleep(1.5 + attempt * 1.5)
                continue
            return e.code, ""
        except Exception:
            return -1, ""
    return -1, ""


def is_hls(u):
    return bool(HLS_LINE_RE.search(u.lower()))


def is_pure_ts(u):
    low = u.lower()
    return (low.startswith("http://") or low.startswith("https://")) \
        and (not is_hls(u)) and bool(TS_LINE_RE.search(u))


def norm_ts(name):
    """订阅频道名 → 清单频道名的归一键（和本地 refresh_live.py 完全一致）"""
    s = re.sub(r"（.*?）|\(.*?\)|【.*?】", "", name.strip())
    s = re.sub(r"[\s\-_]+", "", s)
    s = s.replace("高清", "").replace("超清", "").replace("HD", "").replace("hd", "")
    m = re.match(r"(?i)^CCTV(\d+)(\+)?", s)
    if m:
        return "cctv" + m.group(1) + ("plus" if m.group(2) else "")
    m = re.match(r"(?i)^CETV(\d+)", s)
    if m:
        return "cetv" + m.group(1)
    return s.lower()


def parse_subscribe(text):
    """一份 M3U 订阅 → (ts_map, hls_map)：{归一频道名: [线路...]}"""
    ts_map, hls_map = OrderedDict(), OrderedDict()
    cur = None
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            m = re.search(r'group-title="([^"]*)"', line)
            if "公告" in (m.group(1) if m else ""):
                cur = None
                continue
            cur = norm_ts(line.split(",")[-1].strip())
            ts_map.setdefault(cur, [])
            hls_map.setdefault(cur, [])
        elif line.startswith("http") and cur:
            u = line.split("$")[0].strip()   # 剥掉清单里的 $备注
            if is_pure_ts(u) and u not in ts_map[cur] \
                    and len(ts_map[cur]) < TS_MAX_PER_CHANNEL:
                ts_map[cur].append(u)
            if is_hls(u) and u not in hls_map[cur] \
                    and len(hls_map[cur]) < HLS_MAX_PER_CHANNEL:
                hls_map[cur].append(u)
    ts_map = OrderedDict((k, v) for k, v in ts_map.items() if v)
    hls_map = OrderedDict((k, v) for k, v in hls_map.items() if v)
    return ts_map, hls_map


def latest_base():
    """本仓最新一份版本化清单 → (文本, 文件名)。没有就返回 ('', '')。"""
    files = sorted(f for f in os.listdir(REPO)
                   if f.startswith("live-") and f.endswith(".txt"))
    if not files:
        return "", ""
    name = files[-1]
    with io.open(os.path.join(REPO, name), encoding="utf-8") as f:
        return f.read(), name


def merge_lines(base_text, ts_map, hls_map):
    """基础表台名/分组/顺序不动，只把线路换成当天订阅的新线路。"""
    out = []
    touched = untouched = 0
    for raw in base_text.replace("\r", "").split("\n"):
        if not raw.strip() or raw.lstrip().startswith("#"):
            out.append(raw)
            continue
        col = raw.split("\t")
        if len(col) < 3:
            out.append(raw)
            continue
        grp, name = col[0], col[1]
        key = norm_ts(name)
        fresh_ts = ts_map.get(key)
        fresh_hls = hls_map.get(key)
        if fresh_ts or fresh_hls:
            urls = (list(fresh_ts) if fresh_ts else []) + (list(fresh_hls) if fresh_hls else [])
            touched += 1
        else:
            # 没匹配上的频道（CGTN、地方台等）原样保留，别让电视凭空少台
            urls = [u.strip() for u in col[2:] if u.strip()]
            untouched += 1
        out.append("\t".join([grp, name] + urls))
    return "\n".join(out).rstrip("\n") + "\n", touched, untouched


def validate(text):
    """和设备端 LiveListUpdater.validate 同一套门槛"""
    if not text or len(text) < 2000:
        return "内容太少"
    rows = 0
    has_cctv = has_sat = False
    bad = 0
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        col = line.split("\t")
        if len(col) < 3:
            bad += 1
            continue
        name = col[1].strip()
        if not name:
            bad += 1
            continue
        urls = 0
        for u in col[2:]:
            u = u.strip()
            if not u:
                continue
            urls += 1
            if not (u.lower().startswith("http://") or u.lower().startswith("https://")):
                bad += 1
        if urls == 0:
            bad += 1
            continue
        rows += 1
        if name.startswith("CCTV"):
            has_cctv = True
        if "卫视" in name:
            has_sat = True
    if rows < 40:
        return "台数太少（%d）" % rows
    if not has_cctv:
        return "缺央视频道"
    if not has_sat:
        return "缺卫视频道"
    if bad > 5:
        return "有 %d 行地址不合法" % bad
    return None


def stats(text):
    rows = ts = m3u = 0
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        col = line.split("\t")
        if len(col) < 3:
            continue
        rows += 1
        for u in col[2:]:
            u = u.strip().lower()
            if not u:
                continue
            if "/udp/" in u or "/rtp/" in u or u.endswith(".ts"):
                ts += 1
            else:
                m3u += 1
    return rows, ts, m3u


def beijing_now():
    return datetime.now(timezone(timedelta(hours=8)))


def planned_beijing():
    """当前时刻之前最近一个计划发布点：北京 06:30。

    GitHub Actions 的 schedule 会延迟，live.json 的 time 用计划点，
    不跟着实际运行时刻乱跳；version/文件名仍用真实时间避免撞名。
    """
    now = beijing_now()
    target = now.replace(hour=6, minute=30, second=0, microsecond=0)
    if now < target:
        target -= timedelta(days=1)
    return target


def old_lan():
    """保留旧 live.json 里的 lan（48 寸局域网地址），云端绝不覆盖。"""
    try:
        with io.open(os.path.join(REPO, "live.json"), encoding="utf-8") as f:
            return json.load(f).get("lan", "")
    except Exception:
        return ""


def git(*args):
    return subprocess.run(["git"] + list(args), cwd=REPO,
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def publish(text, dry):
    new_text, touched, untouched = text
    rows, ts_cnt, m3u_cnt = stats(new_text)
    now = beijing_now()
    plan = planned_beijing()
    version = int(now.strftime("%Y%m%d%H%M"))
    fname = "live-%d.txt" % version
    while os.path.exists(os.path.join(REPO, fname)):
        version += 1
        fname = "live-%d.txt" % version
    meta = {
        "version": version,
        "file": fname,
        "time": plan.strftime("%Y-%m-%d %H:%M"),
        "built": now.strftime("%Y-%m-%d %H:%M"),
        "channels": rows,
        "ts": ts_cnt,
        "m3u8": m3u_cnt,
        "lan": old_lan(),
    }
    log("待发布：%d 台 / ts %d / m3u8 %d → %s（换源 %d 台，保留 %d 台）"
        % (rows, ts_cnt, m3u_cnt, fname, touched, untouched))
    if dry:
        log("--dry-run，没有写文件、没有推送")
        return True

    with io.open(os.path.join(REPO, fname), "w", encoding="utf-8", newline="") as f:
        f.write(new_text)
    with io.open(os.path.join(REPO, "live.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(meta, ensure_ascii=False, indent=2))

    olds = sorted(f for f in os.listdir(REPO)
                  if f.startswith("live-") and f.endswith(".txt"))
    removed = []
    for f in olds[:-KEEP_FILES]:
        try:
            os.remove(os.path.join(REPO, f))
            removed.append(f)
        except OSError:
            pass
    legacy = os.path.join(REPO, "live.txt")
    if os.path.exists(legacy):
        try:
            os.remove(legacy)
            removed.append("live.txt")
        except OSError:
            pass
    if removed:
        log("清理旧清单：%s" % "、".join(removed))

    r = git("add", "-A", "--", "live*.txt", "live.json")
    if r.returncode != 0:
        log("暂存失败：%s" % ((r.stdout or "") + (r.stderr or ""))[:200])
        return False
    r = git("-c", "user.name=Colddew", "-c",
            "user.email=colddew96@users.noreply.github.com",
            "commit", "-m", "直播清单 %s（%d 台，云端自动）" % (meta["time"], rows))
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 and "nothing to commit" not in out:
        log("提交失败：%s" % out[:200])
        return False
    r = git("push", "origin", "HEAD:main")
    if r.returncode != 0:
        log("推送失败：%s" % ((r.stdout or "") + (r.stderr or ""))[:200])
        return False
    log("推送成功")

    try:
        req = urllib.request.Request(CDN_PURGE, headers={"User-Agent": UA})
        OPENER.open(req, timeout=25).read()
        log("已清 jsDelivr 索引缓存")
    except Exception as e:
        log("清缓存失败（不影响）：%s" % type(e).__name__)
    return True


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    sub_file = None
    if "--sub-file" in args:
        i = args.index("--sub-file")
        if i + 1 < len(args):
            sub_file = args[i + 1]

    ts_map = hls_map = None
    if sub_file:
        log("从本地文件读订阅：%s" % sub_file)
        with io.open(sub_file, encoding="utf-8", errors="ignore") as f:
            ts_map, hls_map = parse_subscribe(f.read())
    else:
        for src in TS_SOURCES:
            code, body = fetch(src)
            log("订阅 %s → HTTP %s，%d 字节" % (src, code, len(body)))
            if code == 200 and body:
                ts_map, hls_map = parse_subscribe(body)
                break
    if not ts_map and not hls_map:
        log("订阅没解析出线路，保留现有清单，本次跳过")
        return 0
    log("解析出 %d 频道 ts / %d 频道 hls" % (len(ts_map), len(hls_map)))

    base, base_name = latest_base()
    if not base:
        log("本仓没有基础清单，无法换源，本次跳过")
        return 0
    log("基础表：%s" % base_name)

    new_text, touched, untouched = merge_lines(base, ts_map, hls_map)
    if touched == 0:
        log("没有一个频道匹配上新线路（订阅格式可能变了），保留现有清单，本次跳过")
        return 0

    bad = validate(new_text)
    if bad:
        log("校验不通过，不发布：%s" % bad)
        return 1

    if new_text.strip() == base.strip():
        log("线路和上一版完全相同，无需发布，本次跳过")
        return 0

    return 0 if publish((new_text, touched, untouched), dry) else 1


if __name__ == "__main__":
    sys.exit(main())
