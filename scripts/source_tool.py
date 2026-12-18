#!/usr/bin/env python3
"""ios-source —— 自建 SideStore / LiveContainer 源维护工具

子命令
    meta <ipa>            读取 IPA 元数据（bundle id / 版本 / 体积 / 最低系统）
    plan                  只检查上游，打印将要发生的变更，不写任何文件
    sync                  同步：本地种子包 → 上游新版本 → 上传 Release → 更新清单
    verify                校验线上清单、图标、各下载地址是否 200 且体积一致

设计要点
    * 清单 store/apps.json 是唯一真源；config/state.json 只存上游游标（避免重复下载）。
    * IPA 一律托管在 GitHub Release 资产，Pages 只放 apps.json + 图标（规避 100MB 单文件限制）。
    * 仅用 Python 标准库，GitHub Actions 的 ubuntu runner 开箱即用。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import plistlib
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE / "config" / "sources.json"
STATE_PATH = BASE / "config" / "state.json"
MANIFEST_PATH = BASE / "store" / "apps.json"
PACKAGES_DIR = BASE / "packages"

GH_API = "https://api.github.com"
GH_UPLOAD = "https://uploads.github.com"
UA = "ios-source-bot/1.0"
MAX_VERSIONS = 12          # 每个 App 在清单里保留的历史版本数
MAX_NEWS = 20


# ---------------------------------------------------------------- 基础工具
def load_json(path: Path, default=None):
    if not path.exists():
        return default if default is not None else {}
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_date(d: dt.datetime | None = None) -> str:
    return (d or now_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def token_from_env() -> str:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


def http_get(url: str, token: str = "", accept: str = "application/vnd.github+json", timeout: int = 60) -> bytes:
    headers = {"User-Agent": UA, "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_json(url: str, token: str = "") -> dict:
    return json.loads(http_get(url, token=token).decode("utf-8"))


def http_head(url: str, timeout: int = 30) -> tuple[int, int]:
    """返回 (status, 文件总字节数)。

    用 Range 请求探测，避免 HEAD 被 CDN 拒绝；服务器正确处理 Range 时会返回 206 +
    Content-Range（里面带文件总大小），属正常响应，不能当成错误。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cr = resp.headers.get("Content-Range", "")
            if "/" in cr:
                return resp.status, int(cr.rsplit("/", 1)[1])
            return resp.status, int(resp.headers.get("Content-Length", 0) or 0)
    except urllib.error.HTTPError as e:
        return e.code, 0


def http_ok(status: int) -> bool:
    """探测请求的成功状态：200（整体）与 206（Range 命中）都算通过。"""
    return status in (200, 206)


# ---------------------------------------------------------------- IPA 元数据
def ipa_meta(ipa_path: Path) -> dict:
    """从 IPA 里读出清单必需的三个值 + 体积 + 最低系统版本。"""
    with zipfile.ZipFile(ipa_path) as z:
        names = z.namelist()
        plist_path = next((n for n in names if re.match(r"^Payload/[^/]+\.app/Info\.plist$", n)), None)
        if not plist_path:
            raise ValueError(f"{ipa_path.name} 里找不到 Payload/*.app/Info.plist")
        info = plistlib.loads(z.read(plist_path))
    return {
        "app": plist_path.split("/")[1][:-4],
        "bundleIdentifier": info.get("CFBundleIdentifier", ""),
        "version": info.get("CFBundleShortVersionString", ""),
        "buildVersion": info.get("CFBundleVersion", ""),
        "minOSVersion": info.get("MinimumOSVersion", ""),
        "displayName": info.get("CFBundleDisplayName") or info.get("CFBundleName", ""),
        "size": ipa_path.stat().st_size,
    }


def entitlements_of(ipa_path: Path) -> list[str]:
    """从嵌入的描述文件里取 entitlements 键名（只取键名，不含任何证书内容）。"""
    try:
        with zipfile.ZipFile(ipa_path) as z:
            mp = next((n for n in z.namelist() if n.endswith("embedded.mobileprovision")), None)
            if not mp:
                return []
            data = z.read(mp)
        # mobileprovision 是 CMS 签名，plist 在签名之后；直接找 plist 体
        start = data.find(b"<?xml")
        if start < 0:
            start = data.find(b"<plist")
        if start < 0:
            return []
        plist = plistlib.loads(data[start:])
        ents = plist.get("Entitlements", {}) or {}
        return sorted(k for k, v in ents.items() if v not in (False, "", None, [], {}))
    except Exception:
        return []


# ---------------------------------------------------------------- GitHub
def gh_release_info(repo: str, tag: str | None, token: str) -> dict:
    url = f"{GH_API}/repos/{repo}/releases/tags/{tag}" if tag else f"{GH_API}/repos/{repo}/releases/latest"
    return http_get_json(url, token=token)


def pick_asset(release: dict, pattern: str | None) -> dict | None:
    assets = release.get("assets", []) or []
    if pattern:
        rx = re.compile(pattern)
        for a in assets:
            if rx.search(a.get("name", "")):
                return a
        return None
    for a in assets:
        if a.get("name", "").lower().endswith(".ipa"):
            return a
    return None


def list_assets(token: str, owner: str, repo: str, release_id: int) -> list[dict]:
    """列出某个 Release 的资产。

    注意：GitHub 的 List release assets 接口返回的是 **JSON 数组**（不是带 assets 键的对象），
    早期按对象解析会抛 AttributeError，导致同步在上传前就失败。
    """
    data = http_get_json(f"{GH_API}/repos/{owner}/{repo}/releases/{release_id}/assets", token)
    if isinstance(data, dict):      # 兼容个别情况下返回对象的情况
        data = data.get("assets", [])
    return data if isinstance(data, list) else []


def ensure_release(token: str, owner: str, repo: str, tag: str, name: str, body: str = "") -> dict:
    url = f"{GH_API}/repos/{owner}/{repo}/releases/tags/{urllib.parse.quote(tag)}"
    try:
        return http_get_json(url, token=token)
    except urllib.error.HTTPError:
        pass
    payload = json.dumps({"tag_name": tag, "name": name, "body": body, "draft": False, "prerelease": False}).encode()
    req = urllib.request.Request(
        f"{GH_API}/repos/{owner}/{repo}/releases",
        data=payload,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def upload_asset(token: str, owner: str, repo: str, release_id: int, filename: str, path: Path) -> str:
    """上传 IPA 作为 Release 资产；同名资产先删后传。返回下载 URL。"""
    for a in list_assets(token, owner, repo, release_id):
        if a.get("name") == filename:
            log(f"    删除同名旧资产 {filename}")
            dreq = urllib.request.Request(
                f"{GH_API}/repos/{owner}/{repo}/releases/assets/{a['id']}",
                method="DELETE",
                headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
            )
            urllib.request.urlopen(dreq, timeout=60)
    data = path.read_bytes()
    url = (f"{GH_UPLOAD}/repos/{owner}/{repo}/releases/{release_id}/assets"
           f"?name={urllib.parse.quote(filename)}")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=1800) as resp:
            return json.loads(resp.read().decode())["browser_download_url"]
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"上传 {filename} 失败：HTTP {e.code} {e.reason}｜{detail}") from e


def download(url: str, dest: Path, token: str = "") -> Path:
    headers = {"User-Agent": UA}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=1800) as resp, dest.open("wb") as f:
        shutil.copyfileobj(resp, f, length=1024 * 1024)
    return dest


# ---------------------------------------------------------------- 清单
def build_manifest(cfg: dict, state: dict) -> dict:
    """由 config + state 重建 store/apps.json（幂等，可重复执行）。"""
    base = cfg["publicBaseUrl"].rstrip("/")
    manifest = {
        "name": cfg["source"]["name"],
        "identifier": cfg["source"]["identifier"],
        "website": f"https://github.com/{cfg['owner']}/{cfg['repo']}",
        "subtitle": cfg["source"]["subtitle"],
        "description": cfg["source"]["description"],
        "tintColor": cfg["source"]["tintColor"],
        "iconURL": f"{base}/icons/source-icon.png",
        "headerURL": f"{base}/icons/banner.png",
        "apps": [],
        "news": [],
    }

    for app_cfg in cfg["apps"]:
        aid = app_cfg["id"]
        st = state.get(aid, {})
        versions = st.get("versions", [])
        if not versions:
            log(f"  ! {aid} 尚无已发布版本，跳过")
            continue
        versions = sorted(versions, key=lambda v: (v.get("date", ""), v.get("version", "")), reverse=True)[:MAX_VERSIONS]
        latest = versions[0]
        entry = {
            "name": app_cfg["name"],
            "bundleIdentifier": app_cfg["bundleIdentifier"],
            "developerName": app_cfg["developerName"],
            "subtitle": app_cfg["subtitle"],
            "localizedDescription": app_cfg["localizedDescription"],
            "iconURL": f"{base}/icons/{app_cfg['icon']}",
            "tintColor": app_cfg["tintColor"],
            "category": app_cfg["category"],
            "version": latest["version"],
            "versionDate": latest.get("date", ""),
            "versionDescription": latest.get("localizedDescription", ""),
            "downloadURL": latest["downloadURL"],
            "size": latest["size"],
            "versions": versions,
        }
        if app_cfg.get("appPermissions"):
            entry["appPermissions"] = app_cfg["appPermissions"]
        manifest["apps"].append(entry)

        manifest["news"].append({
            "appID": app_cfg["bundleIdentifier"],
            "caption": f"{app_cfg['name']} {latest['version']} 已发布",
            "date": latest.get("date", ""),
            "identifier": f"{aid}-{latest['version']}",
            "tintColor": app_cfg["tintColor"],
            "title": f"{app_cfg['name']} {latest['version']}",
            "url": latest["downloadURL"],
        })

    manifest["news"] = sorted(manifest["news"], key=lambda n: n.get("date", ""), reverse=True)[:MAX_NEWS]
    return manifest


def release_tag(aid: str, version: str, build: str) -> str:
    # 不含斜杠：Release 下载 URL 里的 tag 是单段路径，斜杠容易引发解析歧义
    return f"pkg-{aid}-{version}-{build or '0'}"


def asset_name(app_cfg: dict, version: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "", app_cfg["name"])
    return f"{safe}-{version}.ipa"


def predicted_url(cfg: dict, aid: str, app_cfg: dict, meta: dict) -> str:
    """按发布规则预测该版本的下载地址（首次发布前清单就有可用的链接）。"""
    tag = release_tag(aid, meta["version"], meta["buildVersion"])
    name = asset_name(app_cfg, meta["version"])
    return (f"https://github.com/{cfg['owner']}/{cfg['repo']}/releases/download/"
            f"{urllib.parse.quote(tag)}/{urllib.parse.quote(name)}")


def bootstrap(cfg: dict, state: dict) -> dict:
    """用 packages/ 里的本地包生成初始 state 与清单（不联网、不上传）。"""
    for app_cfg in cfg["apps"]:
        aid = app_cfg["id"]
        st = state.setdefault(aid, {"versions": [], "upstream": {}})
        if not PACKAGES_DIR.exists():
            continue
        for ipa in sorted(PACKAGES_DIR.glob("*.ipa")):
            meta = ipa_meta(ipa)
            if meta["bundleIdentifier"] != app_cfg["bundleIdentifier"]:
                continue
            key = f"{meta['version']}-{meta['buildVersion']}"
            if any(f"{v['version']}-{v.get('buildVersion','')}" == key for v in st["versions"]):
                continue
            mtime = dt.datetime.fromtimestamp(ipa.stat().st_mtime, dt.timezone.utc)
            st["versions"].append({
                "version": meta["version"],
                "buildVersion": meta["buildVersion"],
                "date": iso_date(mtime),
                "size": meta["size"],
                "minOSVersion": meta["minOSVersion"],
                "downloadURL": predicted_url(cfg, aid, app_cfg, meta),
                "localizedDescription": app_cfg["localizedDescription"],
            })
            log(f"  + {app_cfg['name']} {meta['version']} ({meta['buildVersion']}) {meta['size']} B")
    return state


# ---------------------------------------------------------------- sync
def sync(cfg: dict, state: dict, token: str, dry_run: bool = False, force: bool = False) -> tuple[dict, bool, list[str]]:
    owner, repo = cfg["owner"], cfg["repo"]
    workdir = Path(tempfile.mkdtemp(prefix="ios-source-"))
    changed = False
    errors: list[str] = []

    try:
        for app_cfg in cfg["apps"]:
            aid = app_cfg["id"]
            st = state.setdefault(aid, {"versions": [], "upstream": {}})
            log(f"=== {app_cfg['name']} ({aid}) ===")

            # ① 本地种子包（packages/*.ipa）
            if PACKAGES_DIR.exists():
                for ipa in sorted(PACKAGES_DIR.glob("*.ipa")):
                    meta = ipa_meta(ipa)
                    if meta["bundleIdentifier"] != app_cfg["bundleIdentifier"]:
                        log(f"  - 跳过 {ipa.name}（bundle id {meta['bundleIdentifier']} 不匹配）")
                        continue
                    key = f"{meta['version']}-{meta['buildVersion']}"
                    known = any(f"{v['version']}-{v.get('buildVersion','')}" == key for v in st["versions"])
                    if dry_run:
                        log(f"  * 种子包 {ipa.name} → v{meta['version']}（{meta['size']} B）{'[已记录]' if known else '[待发布]'}")
                        continue
                    dl = None
                    try:
                        dl = publish_ipa(cfg, app_cfg, ipa, meta, token)
                    except Exception as e:
                        msg = f"{app_cfg['name']} {ipa.name} 发布失败：{e}"
                        log(f"  ! {msg}")
                        errors.append(msg)
                        continue
                    if known:
                        continue
                    st["versions"].append({
                        "version": meta["version"],
                        "buildVersion": meta["buildVersion"],
                        "date": iso_date(),
                        "size": meta["size"],
                        "minOSVersion": meta["minOSVersion"],
                        "downloadURL": dl,
                        "localizedDescription": app_cfg["localizedDescription"],
                    })
                    changed = True

            # ② 上游 Release
            up = app_cfg.get("upstream") or {}
            gh_repo = up.get("repo")
            if not gh_repo:
                log("  · 无上游源（本地包手动维护）")
                continue
            try:
                rel = gh_release_info(gh_repo, up.get("tag"), token)
            except Exception as e:
                log(f"  ! 拉取上游失败：{e}")
                continue
            asset = pick_asset(rel, up.get("assetPattern"))
            if not asset:
                log("  · 上游暂无匹配 .ipa 资产")
                continue

            cursor = st["upstream"]
            same_asset = (cursor.get("asset_url") == asset["browser_download_url"]
                          and cursor.get("asset_updated_at") == asset.get("updated_at"))
            if same_asset and not force:
                log(f"  · 上游无变化（{asset['name']}）")
                continue

            log(f"  * 上游有新资产 {asset['name']}（{round(asset['size']/1024/1024,1)} MB）")
            if dry_run:
                continue
            tmp_ipa = workdir / asset["name"]
            download(asset["browser_download_url"], tmp_ipa)
            meta = ipa_meta(tmp_ipa)
            if meta["bundleIdentifier"] != app_cfg["bundleIdentifier"]:
                log(f"  ! 上游包 bundle id 不匹配（{meta['bundleIdentifier']}），已跳过")
                cursor.update({"asset_url": asset["browser_download_url"], "asset_updated_at": asset.get("updated_at")})
                continue
            key = f"{meta['version']}-{meta['buildVersion']}"
            if any(f"{v['version']}-{v.get('buildVersion','')}" == key for v in st["versions"]):
                log(f"    版本未变（v{meta['version']}），仅更新游标")
            else:
                try:
                    dl = publish_ipa(cfg, app_cfg, tmp_ipa, meta, token)
                except Exception as e:
                    msg = f"{app_cfg['name']} {meta['version']} 发布失败：{e}"
                    log(f"  ! {msg}")
                    errors.append(msg)
                    cursor.update({"asset_url": asset["browser_download_url"],
                                   "asset_updated_at": asset.get("updated_at"),
                                   "version": meta["version"]})
                    continue
                st["versions"].append({
                    "version": meta["version"],
                    "buildVersion": meta["buildVersion"],
                    "date": iso_date(),
                    "size": meta["size"],
                    "minOSVersion": meta["minOSVersion"],
                    "downloadURL": dl,
                    "localizedDescription": app_cfg["localizedDescription"],
                })
                changed = True
            cursor.update({
                "asset_url": asset["browser_download_url"],
                "asset_updated_at": asset.get("updated_at"),
                "version": meta["version"],
            })
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return state, changed, errors


def publish_ipa(cfg: dict, app_cfg: dict, ipa_path: Path, meta: dict, token: str) -> str:
    """把 IPA 发布成本仓库的 Release 资产，返回下载 URL。

    幂等：Release / 同名资产已存在时直接复用其 URL，不重复上传。
    """
    owner, repo = cfg["owner"], cfg["repo"]
    tag = release_tag(app_cfg["id"], meta["version"], meta["buildVersion"])
    name = asset_name(app_cfg, meta["version"])
    rel = ensure_release(token, owner, repo, tag,
                         f"{app_cfg['name']} {meta['version']}",
                         f"自动发布自 {app_cfg.get('upstream', {}).get('repo') or '本地包'}")
    for a in list_assets(token, owner, repo, rel["id"]):
        if a.get("name") == name:
            log(f"    已存在同名资产 {name}，复用")
            return a["browser_download_url"]
    log(f"    发布 → release {tag} / {name}")
    url = upload_asset(token, owner, repo, rel["id"], name, ipa_path)
    log(f"    下载 URL: {url}")
    return url


# ---------------------------------------------------------------- verify
def verify(cfg: dict, base_url: str = "", timeout: int = 30) -> int:
    base = (base_url or cfg["publicBaseUrl"]).rstrip("/")
    problems = []
    log(f"校验 {base}/apps.json")
    status, length = http_head(f"{base}/apps.json", timeout)
    if not http_ok(status):
        problems.append(f"apps.json HTTP {status}")
    else:
        log(f"  ✓ apps.json HTTP {status}（{length} B）")
    for icon in ["source-icon.png", "banner.png"] + [a["icon"] for a in cfg["apps"]]:
        s, _ = http_head(f"{base}/icons/{icon}", timeout)
        if not http_ok(s):
            problems.append(f"图标 {icon} HTTP {s}")
        else:
            log(f"  ✓ icons/{icon} HTTP {s}")

    manifest = http_get_json(f"{base}/apps.json")
    for app in manifest.get("apps", []):
        s, length = http_head(app["downloadURL"], timeout)
        if not http_ok(s):
            problems.append(f"{app['bundleIdentifier']} 下载地址 HTTP {s}")
            log(f"  ✗ {app['name']} {app['version']} 下载 HTTP {s}")
            continue
        declared = app.get("size")
        if declared and length and length != declared:
            problems.append(f"{app['bundleIdentifier']} 体积不符：清单 {declared} / 实际 {length}")
            log(f"  ✗ {app['name']} 体积不符 {declared} vs {length}")
        else:
            log(f"  ✓ {app['name']} {app['version']} 下载 HTTP {s}（{length} B）")

    if problems:
        log("\n发现问题：")
        for p in problems:
            log(f"  - {p}")
        return 1
    log("\n全部校验通过 ✓")
    return 0


# ---------------------------------------------------------------- doctor
def doctor(cfg: dict, timeout: int = 20) -> int:
    """体检：把「仓库 → Release → 清单 → Pages → 线上地址」逐层查一遍。"""
    owner, repo = cfg["owner"], cfg["repo"]
    base = cfg["publicBaseUrl"].rstrip("/")
    problems = []

    log(f"仓库 {owner}/{repo}")
    try:
        info = http_get_json(f"{GH_API}/repos/{owner}/{repo}")
        log(f"  ✓ 存在｜{'公开' if not info.get('private') else '私有（Pages 需公开）'}"
            f"｜默认分支 {info.get('default_branch')}")
        if info.get("private"):
            problems.append("仓库是私有的：GitHub Free 下 Pages 不支持私有仓库；Release 资产也无法匿名下载")
    except urllib.error.HTTPError as e:
        problems.append(f"仓库不可访问：HTTP {e.code}")
        log(f"  ✗ 不可访问 HTTP {e.code}")

    log("\nRelease 与资产")
    try:
        releases = http_get_json(f"{GH_API}/repos/{owner}/{repo}/releases?per_page=50")
        if not releases:
            problems.append("还没有任何 Release")
            log("  · 无 Release")
        for r in releases:
            assets = list_assets("", owner, repo, r["id"])
            names = [a["name"] for a in assets]
            mark = "✓" if names else "·"
            log(f"  {mark} {r['tag_name']}：{names or '（无资产）'}")
    except Exception as e:
        problems.append(f"读取 Release 失败：{e}")
        log(f"  ✗ {e}")

    log("\n清单里的下载地址")
    manifest_path = MANIFEST_PATH
    if manifest_path.exists():
        man = load_json(manifest_path)
        for app in man.get("apps", []):
            s, length = http_head(app["downloadURL"], timeout)
            declared = app.get("size")
            ok = http_ok(s) and (not declared or not length or length == declared)
            log(f"  {'✓' if ok else '✗'} {app['name']} {app['version']}：HTTP {s}｜{length} B"
                f"（清单声明 {declared} B）")
            if not ok:
                problems.append(f"{app['name']} 下载地址异常（HTTP {s}，实际 {length} B / 声明 {declared} B）")
    else:
        problems.append("本地没有 store/apps.json")
        log("  ✗ 本地没有 store/apps.json")

    log(f"\nPages 源地址 {base}/apps.json")
    s, length = http_head(f"{base}/apps.json", timeout)
    if http_ok(s):
        log(f"  ✓ HTTP {s}（{length} B）")
    else:
        problems.append(f"Pages 地址返回 HTTP {s}（未部署 / 地址不对）")
        log(f"  ✗ HTTP {s}")

    log("\n本地配置")
    st = load_json(STATE_PATH, {})
    for app in cfg["apps"]:
        vs = st.get(app["id"], {}).get("versions", [])
        log(f"  · {app['name']}：本地记录 {len(vs)} 个版本"
            + (f"（最新 {vs[0]['version']}）" if vs else "（无）"))
    log(f"  · publicBaseUrl：{base}")

    if problems:
        log(f"\n发现 {len(problems)} 个问题：")
        for p in problems:
            log(f"  - {p}")
        return 1
    log("\n体检通过 ✓")
    return 0


# ---------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(description="自建 SideStore/LiveContainer 源维护工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("meta", help="读取 IPA 元数据")
    p.add_argument("ipa")

    p = sub.add_parser("plan", help="只检查上游，打印变更")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("sync", help="同步并更新清单")
    p.add_argument("--dry-run", action="store_true", help="只打印不写文件")
    p.add_argument("--force", action="store_true", help="忽略上游游标，强制重新下载比对")

    p = sub.add_parser("verify", help="校验线上清单与下载地址")
    p.add_argument("--base-url", default="")
    p.add_argument("--timeout", type=int, default=30)

    p = sub.add_parser("bootstrap", help="用本地 packages/ 生成初始清单（不联网）")

    p = sub.add_parser("doctor", help="体检：仓库可见性 / Pages / Release 资产 / 清单链接")
    p.add_argument("--timeout", type=int, default=20)

    args = ap.parse_args()

    cfg = load_json(CONFIG_PATH)
    state = load_json(STATE_PATH, {"version": 1})

    if args.cmd == "meta":
        meta = ipa_meta(Path(args.ipa))
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0

    if args.cmd in ("plan", "sync"):
        dry = args.cmd == "plan" or args.dry_run
        token = token_from_env()
        if not dry and not token:
            log("！没有 GITHUB_TOKEN，无法上传 Release。请设置 GITHUB_TOKEN 环境变量。")
            return 2
        new_state, changed, errors = sync(cfg, state, token, dry_run=dry, force=args.force)
        if dry:
            log("\n（dry-run，未写入任何文件）")
            return 0
        if changed:
            save_json(STATE_PATH, new_state)
            manifest = build_manifest(cfg, new_state)
            save_json(MANIFEST_PATH, manifest)
            log(f"已更新 {STATE_PATH.relative_to(BASE)} 与 {MANIFEST_PATH.relative_to(BASE)}")
        else:
            log("清单无变化")
        if errors:
            log(f"\n{len(errors)} 项失败：")
            for e in errors:
                log(f"  - {e}")
            return 1
        return 0

    if args.cmd == "verify":
        return verify(cfg, args.base_url, args.timeout)

    if args.cmd == "doctor":
        return doctor(cfg, args.timeout)

    if args.cmd == "bootstrap":
        new_state = bootstrap(cfg, state)
        save_json(STATE_PATH, new_state)
        manifest = build_manifest(cfg, new_state)
        save_json(MANIFEST_PATH, manifest)
        log(f"已生成 {STATE_PATH.relative_to(BASE)} 与 {MANIFEST_PATH.relative_to(BASE)}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
