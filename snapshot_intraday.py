"""盘中快照刷新: 每 5 分钟由 GitHub Actions 调用, 只替换 index.html 里
<!-- SNAPSHOT-START --> .. <!-- SNAPSHOT-END --> 之间的片段。
不碰缓存 (cache/market_history.json)、不发通知、不改其他内容。
非交易日 (快照行情日期 != 今天) 默认跳过, --force 可强制 (仅手动测试用)。

为什么必须走服务端: 申万一级无新浪/腾讯实时接口 (实测 s_sh801010 / sh801010
均为空), 只有申万现货 (swsresearch, runner 可达); 新浪无 CORS, 浏览器直拉会被拒。
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_dashboard as bd


def parse_sw_level1_from_html(html):
    """从已生成的 index.html 的 RAW_DATA 里取 sw_groups (一级 code/name, 官方顺序)。"""
    m = re.search(r'RAW_DATA\s*=\s*(\{.*?\});', html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except Exception:
        return []
    out = []
    for g in data.get("sw_groups", []):
        if g.get("code") and g.get("name"):
            out.append((g["code"], g["name"]))
    return out


def build_snapshot(html, force=False):
    """拉实时行情并组装快照 dict; 拉不到或非交易日 (且未 --force) 返回 None。"""
    snapshot = bd.fetch_sina_snapshot([c for _, c in bd.SNAPSHOT_BROAD_ORDER])
    if not snapshot:
        print("[WARN] 新浪快照拉取失败, 本次不更新")
        return None
    spot_map = bd.fetch_sw_spot()
    sw_level1 = []
    try:
        df1 = bd.fetch_with_retry(bd.ak.index_first_info_sw)
        for _, r in df1.iterrows():
            sw_level1.append((str(r["行业代码"]).replace(".SI", ""), str(r["行业名称"])))
    except Exception as e:
        print(f"[WARN] 申万一级名单拉取失败, 改用页面内名单: {e}")
    if not sw_level1:
        sw_level1 = parse_sw_level1_from_html(html)
    snap = bd.build_live_snapshot(snapshot, spot_map, sw_level1)
    if snap is None:
        print("[WARN] 快照组装失败")
        return None
    today = bd._beijing_now().strftime("%Y-%m-%d")
    if not force and snap["data_date"] != today:
        print(f"[INFO] 非交易日 (快照行情日期 {snap['data_date']} != 今天 {today}), 跳过")
        return None
    return snap


def patch_html(path, snapshot):
    """把快照片段替换进 index.html (原子写)。标记缺失则报错 (旧版页面须先跑一次每日构建)。"""
    with open(path, encoding="utf-8") as f:
        html = f.read()
    section = bd.render_snapshot_section(snapshot)
    new_html, n = re.subn(
        r'<!-- SNAPSHOT-START -->.*?<!-- SNAPSHOT-END -->',
        lambda _: section, html, count=1, flags=re.S)
    if n == 0:
        raise RuntimeError("index.html 缺少 <!-- SNAPSHOT-START/END --> 标记 (旧版页面, 须先跑一次每日构建)")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new_html)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", default="index.html")
    ap.add_argument("--force", action="store_true",
                    help="非交易日也用最新收盘数据更新快照 (仅手动测试用)")
    args = ap.parse_args()
    if not os.path.exists(args.html):
        print(f"[ERROR] 找不到 {args.html}")
        return 1
    with open(args.html, encoding="utf-8") as f:
        html = f.read()
    snap = build_snapshot(html, force=args.force)
    if snap is None:
        print("[INFO] 本次不更新快照")
        return 0
    patch_html(args.html, snap)
    print(f"[INFO] 快照已更新: {snap['updated_at']} {snap['status']} "
          f"两市 {snap['total_amt_yi']}亿 宽基 {len(snap['broad'])} 申万一级 {len(snap['sw_l1'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
