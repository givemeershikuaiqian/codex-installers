#!/usr/bin/env python3
"""
Sync latest stable OpenAI Codex Desktop App and VS Code extension (openai.chatgpt)
installers to GitHub Releases and maintain README.md + manifest.json.

Uses only the Python standard library + curl + gh CLI.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

MARKETPLACE_QUERY_URL = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery"
)
VSIX_URL_TEMPLATE = (
    "https://marketplace.visualstudio.com/_apis/public/gallery/publishers/openai/"
    "vsextensions/chatgpt/{version}/vspackage?targetPlatform={platform}"
)
DESKTOP_BASE_URL = "https://persistent.oaistatic.com/codex-app-prod"
WINDOWS_MANIFEST_URL = f"{DESKTOP_BASE_URL}/windows-store-update.json"

DEFAULT_PLATFORMS = [
    "win32-x64",
    "win32-arm64",
    "darwin-arm64",
    "darwin-x64",
    "linux-x64",
    "linux-arm64",
]

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "manifest.json"
README_PATH = ROOT / "README.md"
DOWNLOAD_DIR = ROOT / "downloads"


def http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> Any:
    req_headers = {"User-Agent": "codex-installer-archive/1.0"}
    if headers:
        req_headers.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def head_check(url: str) -> tuple[bool, int | None]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "codex-installer-archive/1.0"},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            length = resp.headers.get("Content-Length")
            return resp.status == 200, int(length) if length and length.isdigit() else None
    except urllib.error.HTTPError:
        return False, None
    except Exception:
        return False, None


def format_size(num_bytes: int | None) -> str:
    if not num_bytes:
        return "-"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


def fetch_stable_vscode_versions(keep_count: int) -> list[dict[str, Any]]:
    body = {
        "filters": [
            {
                "criteria": [{"filterType": 7, "value": "openai.chatgpt"}],
                "pageNumber": 1,
                "pageSize": 1,
            }
        ],
        "assetTypes": [],
        # IncludeVersions (0x1) | IncludeVersionProperties (0x10)
        "flags": 0x1 | 0x10,
    }
    headers = {
        "Accept": "application/json;api-version=3.0-preview.1",
        "Content-Type": "application/json",
    }
    data = http_json(MARKETPLACE_QUERY_URL, method="POST", body=body, headers=headers)
    ext = data["results"][0]["extensions"][0]

    grouped: dict[str, dict[str, Any]] = {}
    for entry in ext.get("versions", []):
        version = entry["version"]
        props = {p["key"]: p["value"] for p in entry.get("properties", [])}
        if str(props.get("Microsoft.VisualStudio.Code.PreRelease", "")).lower() == "true":
            continue
        platform = entry.get("targetPlatform") or "universal"
        last_updated = entry.get("lastUpdated", "")
        record = grouped.setdefault(
            version,
            {"version": version, "date": last_updated, "platforms": set()},
        )
        record["platforms"].add(platform)
        if last_updated > record["date"]:
            record["date"] = last_updated

    # Keep only platform-specific stable builds (skip very old universal-only stubs if newer exist)
    sorted_versions = sorted(grouped.values(), key=lambda x: x["date"], reverse=True)
    result = []
    for item in sorted_versions:
        if len(item["platforms"]) == 1 and "universal" in item["platforms"]:
            continue
        item["platforms"] = sorted(item["platforms"])
        result.append(item)
        if len(result) >= keep_count:
            break
    return result


def fetch_windows_manifest() -> dict[str, Any] | None:
    try:
        return http_json(WINDOWS_MANIFEST_URL)
    except Exception as exc:
        print(f"[warn] Failed to fetch Windows manifest: {exc}", file=sys.stderr)
        return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def download_file(url: str, dest: Path, *, compressed: bool = False, expect_zip: bool = False) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    cmd = ["curl", "-fsSL", "--retry", "3", "--retry-delay", "3", "-o", str(tmp)]
    if compressed:
        cmd.append("--compressed")
    cmd.append(url)
    try:
        run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        print(f"[warn] Download failed: {url} ({exc})", file=sys.stderr)
        if tmp.exists():
            tmp.unlink()
        return False

    if not tmp.exists() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink()
        return False

    if expect_zip:
        with tmp.open("rb") as f:
            magic = f.read(2)
        if magic != b"PK":
            print(f"[warn] Downloaded file is not a valid ZIP/VSIX (magic={magic!r}): {url}", file=sys.stderr)
            tmp.unlink()
            return False

    tmp.replace(dest)
    return True


def gh_release_exists(repo: str, tag: str) -> bool:
    proc = run(["gh", "release", "view", tag, "--repo", repo], check=False, capture=True)
    return proc.returncode == 0


def gh_release_assets(repo: str, tag: str) -> set[str]:
    proc = run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "assets"],
        check=False,
        capture=True,
    )
    if proc.returncode != 0:
        return set()
    data = json.loads(proc.stdout or "{}")
    return {a["name"] for a in data.get("assets", [])}


def gh_create_release(repo: str, tag: str, title: str, notes: str) -> None:
    run(
        [
            "gh",
            "release",
            "create",
            tag,
            "--repo",
            repo,
            "--title",
            title,
            "--notes",
            notes,
        ],
        check=True,
    )


def gh_upload_asset(repo: str, tag: str, path: Path) -> None:
    run(
        ["gh", "release", "upload", tag, str(path), "--repo", repo, "--clobber"],
        check=True,
    )


def build_asset_plan(
    version_info: dict[str, Any],
    platforms: list[str],
    include_desktop: bool,
    windows_manifest: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    version = version_info["version"]
    assets: list[dict[str, Any]] = []

    for plat in platforms:
        if plat not in version_info["platforms"]:
            continue
        assets.append(
            {
                "name": f"codex-vscode-{version}-{plat}.vsix",
                "kind": "vscode",
                "platform": plat,
                "url": VSIX_URL_TEMPLATE.format(version=version, platform=plat),
                "compressed": True,
                "expect_zip": True,
                "size": None,
            }
        )

    if include_desktop:
        for arch in ("arm64", "x64"):
            url = f"{DESKTOP_BASE_URL}/ChatGPT-darwin-{arch}-{version}.zip"
            ok, size = head_check(url)
            if ok:
                assets.append(
                    {
                        "name": f"ChatGPT-darwin-{arch}-{version}.zip",
                        "kind": "desktop-macos",
                        "platform": f"darwin-{arch}",
                        "url": url,
                        "compressed": False,
                        "expect_zip": True,
                        "size": size,
                    }
                )

        if windows_manifest and windows_manifest.get("releaseVersion") == version:
            for arch in ("x64", "arm64"):
                url = f"{DESKTOP_BASE_URL}/ChatGPT-{arch}.msix"
                ok, size = head_check(url)
                if ok:
                    assets.append(
                        {
                            "name": f"ChatGPT-win32-{arch}-{version}.msix",
                            "kind": "desktop-windows",
                            "platform": f"win32-{arch}",
                            "url": url,
                            "compressed": False,
                            "expect_zip": False,
                            "size": size,
                        }
                    )
            lic_url = f"{DESKTOP_BASE_URL}/ChatGPT-License.xml"
            ok, size = head_check(lic_url)
            if ok:
                assets.append(
                    {
                        "name": f"ChatGPT-License-{version}.xml",
                        "kind": "desktop-windows-license",
                        "platform": "win32",
                        "url": lic_url,
                        "compressed": False,
                        "expect_zip": False,
                        "size": size,
                    }
                )

    return assets


def load_manifest() -> dict[str, Any]:
    if MANIFEST_PATH.exists():
        try:
            return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"updated_at": "", "repository": "Pasquale-Depietro/codex-installers", "releases": []}


def render_readme(manifest: dict[str, Any]) -> str:
    repo = manifest.get("repository", "Pasquale-Depietro/codex-installers")
    updated = manifest.get("updated_at") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    releases = manifest.get("releases", [])
    win_info = manifest.get("windows_latest") or {}

    lines = [
        "# OpenAI Codex 安装包归档仓库",
        "",
        "持续收集并永久归档 **OpenAI Codex / ChatGPT 桌面端** 与 **VS Code 扩展 (`openai.chatgpt`)** 各历史稳定版本的安装包到 [GitHub Releases](../../releases)。",
        "",
        f"> 最后更新：`{updated}`",
        "",
        "## 版本目录",
        "",
        "| 版本 | 发布日期 | Release | VS Code 扩展 (`.vsix`) | 桌面端 (macOS / Windows) |",
        "| --- | --- | --- | --- | --- |",
    ]

    for rel in releases:
        ver = rel["version"]
        tag = f"v{ver}"
        date = (rel.get("date") or "")[:10]
        rel_link = f"[{tag}](https://github.com/{repo}/releases/tag/{tag})"
        assets = rel.get("assets", [])
        vsix_items = [a for a in assets if a.get("kind") == "vscode"]
        desk_items = [a for a in assets if str(a.get("kind", "")).startswith("desktop")]

        vsix_cell = "<br>".join(
            f"[{a['platform']}](https://github.com/{repo}/releases/download/{tag}/{a['name']})"
            if rel.get("synced")
            else f"[{a['platform']}]({a['url']})"
            for a in vsix_items
        ) or "-"

        desk_parts = []
        for a in desk_items:
            if a.get("kind") == "desktop-windows-license":
                continue
            size_txt = f" ({format_size(a.get('size'))})" if a.get("size") else ""
            label = f"{a['platform']}{size_txt}"
            href = (
                f"https://github.com/{repo}/releases/download/{tag}/{a['name']}"
                if rel.get("synced")
                else a["url"]
            )
            desk_parts.append(f"[{label}]({href})")
        desk_cell = "<br>".join(desk_parts) or "-"

        status_badge = "" if rel.get("synced") else " *(待同步)*"
        lines.append(f"| `{ver}` | `{date}` | {rel_link}{status_badge} | {vsix_cell} | {desk_cell} |")

    lines.extend(
        [
            "",
            "## 最新官方直链（备用）",
            "",
            "- **Windows 桌面端 (x64 MSIX)**: https://persistent.oaistatic.com/codex-app-prod/ChatGPT-x64.msix",
            "- **Windows 桌面端 (ARM64 MSIX)**: https://persistent.oaistatic.com/codex-app-prod/ChatGPT-arm64.msix",
            "- **macOS 桌面端 (Codex.dmg)**: https://persistent.oaistatic.com/codex-app-prod/Codex.dmg",
            "- **macOS 桌面端 (ChatGPT.dmg)**: https://persistent.oaistatic.com/codex-app-prod/ChatGPT.dmg",
        ]
    )

    if win_info.get("releaseVersion"):
        lines.append(
            f"- **Windows 当前清单版本**: `{win_info.get('releaseVersion')}` "
            f"(build `{win_info.get('buildVersion', '-')}`, Store ID `{win_info.get('storeProductId', '-')}`)"
        )

    lines.extend(
        [
            "",
            "> 说明：OpenAI 官方仅保留最新版的 Windows MSIX 直链（无版本号文件名）；本仓库的 GitHub Actions 每天会自动检查 `windows-store-update.json`，一旦有新版本就会按版本号永久归档到 Releases 中。",
            "",
            "## 安装说明",
            "",
            "### VS Code 扩展 (`.vsix`)",
            "1. 下载对应平台（如 `win32-x64`、`darwin-arm64`、`linux-x64`）的 `.vsix` 文件。",
            "2. 在 VS Code / Cursor / Windsurf 中打开命令面板，执行 `Extensions: Install from VSIX...`，或运行：",
            "   ```bash",
            "   code --install-extension codex-vscode-<version>-<platform>.vsix",
            "   ```",
            "",
            "### Windows 桌面端 (`.msix`)",
            "双击 `.msix` 安装，或在 PowerShell 中运行：",
            "```powershell",
            "Add-AppxPackage -Path .\\ChatGPT-win32-x64-<version>.msix",
            "```",
            "也可通过微软商店 / winget 安装：`winget install --id 9PLM9XGG6VKS -s msstore`",
            "",
            "### macOS 桌面端 (`.zip` / `.dmg`)",
            "解压 `ChatGPT-darwin-arm64-<version>.zip`（Apple Silicon）或 `ChatGPT-darwin-x64-<version>.zip`（Intel），将应用拖入 `Applications` 目录。",
            "",
            "## 自动同步（GitHub Actions）",
            "",
            "仓库已内置工作流 [`.github/workflows/sync-codex.yml`](.github/workflows/sync-codex.yml)：",
            "- **定时运行**：每天 UTC `04:00`（北京时间 `12:00`）自动检测新版本并上传到 GitHub Releases。",
            "- **手动触发**：进入仓库 `Actions` → `Sync Codex Installers` → `Run workflow`，可自定义单次巡检版本数、是否包含桌面端、以及目标平台。",
            "",
            "已归档到 Releases 的历史稳定版本会永久保留在版本目录中，方便随时按需回退。",
            "",
        ]
    )

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Codex installers to GitHub Releases")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "Pasquale-Depietro/codex-installers"))
    parser.add_argument("--keep-count", type=int, default=5)
    parser.add_argument("--platforms", default=",".join(DEFAULT_PLATFORMS))
    parser.add_argument("--include-desktop", action="store_true", default=False)
    parser.add_argument("--dry-run", action="store_true", default=False)
    parser.add_argument("--update-docs", action="store_true", default=False)
    args = parser.parse_args()

    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    print(f"[info] Repo: {args.repo}")
    print(f"[info] Fetching latest {args.keep_count} stable versions of openai.chatgpt...")

    versions = fetch_stable_vscode_versions(args.keep_count)
    windows_manifest = fetch_windows_manifest() if args.include_desktop else None
    if windows_manifest:
        print(
            f"[info] Windows latest: releaseVersion={windows_manifest.get('releaseVersion')} "
            f"buildVersion={windows_manifest.get('buildVersion')}"
        )

    existing_manifest = load_manifest()
    existing_by_ver = {r["version"]: r for r in existing_manifest.get("releases", [])}

    new_releases_meta: list[dict[str, Any]] = []

    for info in versions:
        ver = info["version"]
        tag = f"v{ver}"
        print(f"\n[info] === Processing {tag} (date={info['date']}) ===")
        plan = build_asset_plan(info, platforms, args.include_desktop, windows_manifest)
        print(f"[info] Planned assets ({len(plan)}): {', '.join(a['name'] for a in plan)}")

        prev = existing_by_ver.get(ver, {})
        synced = bool(prev.get("synced", False))

        if args.dry_run:
            new_releases_meta.append(
                {
                    "version": ver,
                    "tag": tag,
                    "date": info["date"],
                    "synced": synced,
                    "assets": plan,
                }
            )
            continue

        # Ensure GitHub release exists
        if not gh_release_exists(args.repo, tag):
            notes = (
                f"Automated archive of OpenAI Codex / ChatGPT (`openai.chatgpt`) **{ver}**.\n\n"
                f"- Release date (VS Code Marketplace): `{info['date']}`\n"
                f"- Includes VS Code `.vsix` packages"
                + (" and Desktop App installers" if args.include_desktop else "")
                + ".\n"
            )
            print(f"[info] Creating GitHub Release {tag}...")
            gh_create_release(args.repo, tag, f"Codex {ver}", notes)

        existing_assets = gh_release_assets(args.repo, tag)
        checksums: dict[str, str] = {}
        uploaded_any = False

        for asset in plan:
            name = asset["name"]
            if name in existing_assets:
                print(f"[skip] Already uploaded: {name}")
                continue
            dest = DOWNLOAD_DIR / ver / name
            print(f"[down] {name} <- {asset['url']}")
            ok = download_file(
                asset["url"],
                dest,
                compressed=asset["compressed"],
                expect_zip=asset["expect_zip"],
            )
            if not ok:
                print(f"[warn] Skipping failed download: {name}", file=sys.stderr)
                continue
            asset["size"] = dest.stat().st_size
            asset["sha256"] = sha256_file(dest)
            checksums[name] = asset["sha256"]
            print(f"[up]   Uploading {name} ({format_size(asset['size'])}) to {tag}...")
            gh_upload_asset(args.repo, tag, dest)
            uploaded_any = True
            # Free runner disk immediately
            dest.unlink(missing_ok=True)

        if uploaded_any or "SHA256SUMS.txt" not in existing_assets:
            # Merge with any previously recorded checksums
            prev_sums = {a["name"]: a["sha256"] for a in prev.get("assets", []) if a.get("sha256")}
            prev_sums.update(checksums)
            if prev_sums:
                sums_path = DOWNLOAD_DIR / ver / "SHA256SUMS.txt"
                sums_path.parent.mkdir(parents=True, exist_ok=True)
                sums_path.write_text(
                    "\n".join(f"{h}  {n}" for n, h in sorted(prev_sums.items())) + "\n",
                    encoding="utf-8",
                )
                gh_upload_asset(args.repo, tag, sums_path)
                sums_path.unlink(missing_ok=True)

        # Clean up version dir
        ver_dir = DOWNLOAD_DIR / ver
        if ver_dir.exists():
            try:
                ver_dir.rmdir()
            except OSError:
                pass

        # Preserve sha256/size from previous manifest for skipped assets
        prev_assets = {a["name"]: a for a in prev.get("assets", [])}
        final_assets = []
        for a in plan:
            pa = prev_assets.get(a["name"], {})
            if a.get("size") is None and pa.get("size") is not None:
                a["size"] = pa["size"]
            if not a.get("sha256") and pa.get("sha256"):
                a["sha256"] = pa["sha256"]
            final_assets.append(a)

        new_releases_meta.append(
            {
                "version": ver,
                "tag": tag,
                "date": info["date"],
                "synced": True,
                "assets": final_assets,
            }
        )

    # Keep older synced releases in manifest (e.g. archived Windows MSIX versions)
    current_vers = {r["version"] for r in new_releases_meta}
    for old_ver, old_rel in existing_by_ver.items():
        if old_ver not in current_vers and old_rel.get("synced"):
            new_releases_meta.append(old_rel)
    new_releases_meta.sort(key=lambda x: x.get("date", ""), reverse=True)

    manifest = {
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "repository": args.repo,
        "windows_latest": windows_manifest or existing_manifest.get("windows_latest"),
        "releases": new_releases_meta,
    }

    if not args.dry_run or args.update_docs:
        MANIFEST_PATH.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        README_PATH.write_text(render_readme(manifest), encoding="utf-8")
        print(f"\n[ok] Updated {MANIFEST_PATH.name} and {README_PATH.name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
