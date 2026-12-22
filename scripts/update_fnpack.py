#!/usr/bin/env python3
"""Validate and update root fnpack.json according to the FnDepot External Source V2 specification.

Specification reference: https://github.com/EWEDLCM/FnDepot

Usage:
  # Validate fnpack.json against FnDepot V2 spec + local manifest/assets
  python3 scripts/update_fnpack.py --validate

  # Register a newly built release from a directory containing .fpk assets
  python3 scripts/update_fnpack.py --version 1.0.9 --assets-dir release-assets
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import urllib.parse

ROOT = Path(__file__).resolve().parent.parent
FNPACK_PATH = ROOT / "fnpack.json"
REPO_SLUG = "huidegit2/Hermes-Agent-fnOS"
APP_KEY = "com.hermes.agent"
CST = timezone(timedelta(hours=8))

ALLOWED_PLATFORMS = {"all", "x86", "arm"}
ALLOWED_CATEGORIES = {
    "影音娱乐",
    "系统工具",
    "编程开发",
    "AI赋能",
    "生活服务",
    "智能智控",
    "教育学习",
    "游戏地带",
    "硬件驱动",
}
ALLOWED_RUN_AS = {"package", "root"}
ALLOWED_INSTALL_TYPE = {"", "root"}
FORBIDDEN_IDENTITIES = {"fndepot"}

APP_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SEMVER_LIKE_RE = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")

MAX_FNPACK_BYTES = 2 * 1024 * 1024
MAX_ICON_BYTES = 500 * 1024
MAX_README_BYTES = 1024 * 1024
MAX_PREVIEW_COUNT = 8
MAX_APPS = 5000
MAX_RELEASES = 100


def _is_forbidden_identity(value: object) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip().lower().replace(" ", "")
    return norm in FORBIDDEN_IDENTITIES


def _parse_manifest(root: Path) -> dict[str, str]:
    manifest = root / "manifest"
    if not manifest.is_file():
        return {}
    data: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _parse_privilege_run_as(root: Path) -> str:
    priv = root / "config" / "privilege"
    if not priv.is_file():
        return ""
    try:
        parsed = json.loads(priv.read_text(encoding="utf-8"))
        return str((parsed.get("defaults") or {}).get("run-as") or "").strip()
    except (OSError, ValueError):
        return ""


def _validate_iso8601(value: object, field: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field} 必须是非空 ISO 8601 字符串")
        return
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        errors.append(f"{field} 不是有效的 ISO 8601 时间字符串: {value!r}")
        return
    if dt.tzinfo is None:
        errors.append(f"{field} 建议携带时区偏移（例如 +08:00）: {value!r}")


def _validate_url(
    value: object,
    field: str,
    errors: list[str],
    *,
    root: Path | None = None,
    max_local_bytes: int | None = None,
) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field} 必须是非空 URL 字符串")
        return
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme:
        if parsed.scheme not in {"http", "https"}:
            errors.append(f"{field} 仅允许 http/https 或相对路径: {value!r}")
            return
        if not parsed.netloc:
            errors.append(f"{field} 缺少主机名: {value!r}")
            return
        if parsed.username or parsed.password:
            errors.append(f"{field} 不得在 URL 中包含用户名或密码")
            return
    else:
        if value.startswith("//"):
            errors.append(f"{field} 不允许协议相对 URL: {value!r}")
            return
        if root is not None:
            rel = value.split("?", 1)[0].split("#", 1)[0]
            target = (root / rel).resolve()
            root_resolved = root.resolve()
            if target != root_resolved and root_resolved not in target.parents:
                errors.append(f"{field} 相对路径越界: {value!r}")
                return
            if not target.is_file():
                errors.append(f"{field} 指向的本地文件不存在: {value!r}")
                return
            if max_local_bytes is not None and target.stat().st_size > max_local_bytes:
                errors.append(f"{field} 文件大小超过限制 ({target.stat().st_size} > {max_local_bytes}): {value!r}")


def _validate_i18n(node: object, allowed_keys: set[str], field: str, errors: list[str]) -> None:
    if node is None:
        return
    if not isinstance(node, dict):
        errors.append(f"{field} 必须是对象")
        return
    for locale, mapping in node.items():
        if not isinstance(locale, str) or not locale.strip():
            errors.append(f"{field} 存在无效语言键: {locale!r}")
            continue
        if not isinstance(mapping, dict):
            errors.append(f"{field}.{locale} 必须是对象")
            continue
        extra = set(mapping.keys()) - allowed_keys
        if extra:
            errors.append(f"{field}.{locale} 包含该层级不允许的字段: {sorted(extra)}")
        for k, v in mapping.items():
            if not isinstance(v, str) or not v.strip():
                errors.append(f"{field}.{locale}.{k} 必须是非空字符串")


def validate_fnpack_data(data: object, *, root: Path | None = ROOT) -> list[str]:
    """Validate an in-memory FnDepot V2 document and return a list of errors (empty = valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["根节点必须是 JSON 对象"]

    # 3.1 schema_version
    sv = data.get("schema_version")
    if type(sv) is not str or sv != "2":
        errors.append(f'schema_version 必须是精确字符串 "2"，当前为 {sv!r}')

    # 3.2 source_info
    source_info = data.get("source_info")
    if not isinstance(source_info, dict):
        errors.append("缺少有效的 source_info 对象")
    else:
        for req in ("name", "author"):
            val = source_info.get(req)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"source_info.{req} 必须是非空字符串")
        if _is_forbidden_identity(source_info.get("author")):
            errors.append(f"source_info.author 禁止冒用 FnDepot 官方名称: {source_info.get('author')!r}")
        if "id" in source_info:
            errors.append("根据 FnDepot V2 规范，不应设置 source_info.id")
        if "details_updated_at" in source_info:
            errors.append("details_updated_at 只能放在应用节点，不能放在 source_info")
        if "homepage" in source_info and source_info["homepage"]:
            _validate_url(source_info["homepage"], "source_info.homepage", errors)
        if "description" in source_info and not isinstance(source_info["description"], str):
            errors.append("source_info.description 必须是字符串")
        _validate_i18n(source_info.get("i18n"), {"name", "description"}, "source_info.i18n", errors)

    # 4. apps
    apps = data.get("apps")
    if not isinstance(apps, dict) or not apps:
        errors.append("apps 必须是非空对象")
        return errors
    if len(apps) > MAX_APPS:
        errors.append(f"apps 数量超过上限 ({len(apps)} > {MAX_APPS})")

    manifest = _parse_manifest(root) if root is not None else {}
    priv_run_as = _parse_privilege_run_as(root) if root is not None else ""

    for app_key, app in apps.items():
        prefix = f"apps.{app_key}"
        if not isinstance(app_key, str) or not APP_KEY_RE.fullmatch(app_key):
            errors.append(f"{prefix} 键名不符合 FnDepot 规范")
        if not isinstance(app, dict):
            errors.append(f"{prefix} 必须是对象")
            continue

        if manifest.get("appname") and len(apps) == 1 and app_key != manifest["appname"]:
            errors.append(f"{prefix} 键名必须与 manifest appname ({manifest['appname']}) 完全一致")

        for req in ("display_name", "desc"):
            val = app.get(req)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{prefix}.{req} 必须是非空字符串")

        # platform
        plat_raw = app.get("platform")
        if isinstance(plat_raw, str):
            platforms = [plat_raw]
        elif isinstance(plat_raw, list) and plat_raw and all(isinstance(p, str) for p in plat_raw):
            platforms = plat_raw
        else:
            errors.append(f"{prefix}.platform 必须是字符串或非空字符串数组")
            platforms = []
        invalid_plats = [p for p in platforms if p not in ALLOWED_PLATFORMS]
        if invalid_plats:
            errors.append(f"{prefix}.platform 包含非法值: {invalid_plats}")

        # categories
        cats = app.get("categories")
        if not isinstance(cats, list) or not (1 <= len(cats) <= 2) or not all(isinstance(c, str) for c in cats):
            errors.append(f"{prefix}.categories 必须是包含 1-2 个固定分类的数组")
        else:
            bad_cats = [c for c in cats if c not in ALLOWED_CATEGORIES]
            if bad_cats:
                errors.append(f"{prefix}.categories 包含未在固定九分类中的值: {bad_cats}")

        # URLs
        _validate_url(app.get("icon_url"), f"{prefix}.icon_url", errors, root=root, max_local_bytes=MAX_ICON_BYTES)
        if "readme_url" in app and app["readme_url"]:
            _validate_url(app["readme_url"], f"{prefix}.readme_url", errors, root=root, max_local_bytes=MAX_README_BYTES)
        if "bug_report_url" in app and app["bug_report_url"]:
            _validate_url(app["bug_report_url"], f"{prefix}.bug_report_url", errors)
        if "maintainer_url" in app and app["maintainer_url"]:
            _validate_url(app["maintainer_url"], f"{prefix}.maintainer_url", errors)
        if "distributor_url" in app and app["distributor_url"]:
            _validate_url(app["distributor_url"], f"{prefix}.distributor_url", errors)
        if "preview_urls" in app:
            previews = app["preview_urls"]
            if not isinstance(previews, list) or len(previews) > MAX_PREVIEW_COUNT:
                errors.append(f"{prefix}.preview_urls 必须是最多 {MAX_PREVIEW_COUNT} 项的数组")
            else:
                for idx, pu in enumerate(previews):
                    _validate_url(pu, f"{prefix}.preview_urls[{idx}]", errors, root=root)

        if "details_updated_at" in app:
            _validate_iso8601(app["details_updated_at"], f"{prefix}.details_updated_at", errors)

        for id_field in ("maintainer", "distributor"):
            if _is_forbidden_identity(app.get(id_field)):
                errors.append(f"{prefix}.{id_field} 禁止冒用 FnDepot 官方名称: {app.get(id_field)!r}")

        # run_as / install_type / is_docker / service_port
        run_as = app.get("run_as")
        if not isinstance(run_as, str) or run_as not in ALLOWED_RUN_AS:
            errors.append(f"{prefix}.run_as 只允许 package 或 root，当前为 {run_as!r}")
        elif priv_run_as and run_as != priv_run_as:
            errors.append(f"{prefix}.run_as ({run_as}) 与 config/privilege ({priv_run_as}) 不一致")

        install_type = app.get("install_type")
        if not isinstance(install_type, str) or install_type not in ALLOWED_INSTALL_TYPE:
            errors.append(f'{prefix}.install_type 只允许 "" 或 "root"，当前为 {install_type!r}')

        is_docker = app.get("is_docker")
        if type(is_docker) is not bool:
            errors.append(f"{prefix}.is_docker 必须是布尔值，当前为 {is_docker!r}")

        if "service_port" in app:
            sp = app["service_port"]
            if not isinstance(sp, str):
                errors.append(f"{prefix}.service_port 必须是字符串，当前为 {sp!r}")
            elif manifest.get("service_port") and sp != manifest["service_port"]:
                errors.append(f"{prefix}.service_port ({sp}) 与 manifest ({manifest['service_port']}) 不一致")

        _validate_i18n(app.get("i18n"), {"display_name", "desc"}, f"{prefix}.i18n", errors)

        # 5. releases
        releases = app.get("releases")
        if not isinstance(releases, dict) or not releases:
            errors.append(f"{prefix}.releases 必须是非空对象")
            continue
        if len(releases) > MAX_RELEASES:
            errors.append(f"{prefix}.releases 超过上限 ({len(releases)} > {MAX_RELEASES})")

        for ver, rel in releases.items():
            rprefix = f"{prefix}.releases.{ver}"
            if not isinstance(ver, str) or not SEMVER_LIKE_RE.fullmatch(ver):
                errors.append(f"{rprefix} 版本键必须是可比较的 SemVer（不能为 latest 等）: {ver!r}")
            if not isinstance(rel, dict):
                errors.append(f"{rprefix} 必须是对象")
                continue
            if "updated_at" in rel:
                _validate_iso8601(rel["updated_at"], f"{rprefix}.updated_at", errors)
            _validate_i18n(rel.get("i18n"), {"changelog"}, f"{rprefix}.i18n", errors)

            pkgs = rel.get("packages")
            if not isinstance(pkgs, dict) or not pkgs:
                errors.append(f"{rprefix}.packages 必须是非空对象")
                continue
            bad_arches = set(pkgs.keys()) - ALLOWED_PLATFORMS
            if bad_arches:
                errors.append(f"{rprefix}.packages 包含非法架构键: {sorted(bad_arches)}")

            for plat in platforms:
                if plat == "all":
                    if "all" not in pkgs and len(pkgs) != 1:
                        errors.append(f"{rprefix}.packages 缺少 all 通用包分支")
                elif plat not in pkgs and "all" not in pkgs:
                    errors.append(f"{rprefix}.packages 未覆盖声明的平台 {plat!r}")

            for arch, pkg in pkgs.items():
                pprefix = f"{rprefix}.packages.{arch}"
                if not isinstance(pkg, dict):
                    errors.append(f"{pprefix} 必须是对象")
                    continue
                _validate_url(pkg.get("download_url"), f"{pprefix}.download_url", errors, root=root)
                if "sha256" in pkg:
                    sha = pkg["sha256"]
                    if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
                        errors.append(f"{pprefix}.sha256 必须是 64 位十六进制字符串")
                if "size" in pkg:
                    sz = pkg["size"]
                    if type(sz) is not int or sz < 0:
                        errors.append(f"{pprefix}.size 必须是非负整数（字节数）")
                if "updated_at" in pkg:
                    _validate_iso8601(pkg["updated_at"], f"{pprefix}.updated_at", errors)
                _validate_i18n(pkg.get("i18n"), {"changelog"}, f"{pprefix}.i18n", errors)

    return errors


def validate_fnpack_file(path: Path = FNPACK_PATH, *, root: Path | None = ROOT) -> list[str]:
    if not path.is_file():
        return [f"找不到 {path}"]
    raw = path.read_bytes()
    if len(raw) > MAX_FNPACK_BYTES:
        return [f"{path.name} 体积超过 2MB 上限 ({len(raw)} bytes)"]
    if raw.startswith(b"\xef\xbb\xbf"):
        return [f"{path.name} 包含 UTF-8 BOM"]
    if b"\r" in raw:
        return [f"{path.name} 包含 CR/CRLF 换行符"]
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"{path.name} JSON 解析失败: {exc}"]
    return validate_fnpack_data(data, root=root)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_changelog_summary(changelog_path: Path, version: str) -> str:
    if not changelog_path.is_file():
        return ""
    lines = changelog_path.read_text(encoding="utf-8", errors="replace").splitlines()
    header = f"## [{version}]"
    collecting = False
    bullets: list[str] = []
    for line in lines:
        if line.startswith("## ["):
            if collecting:
                break
            if line.startswith(header):
                collecting = True
            continue
        if not collecting:
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", stripped[2:]).replace("`", "")
            bullets.append(clean.rstrip("。"))
    return "；".join(bullets) + "。" if bullets else ""


def _semver_sort_key(ver: str) -> tuple[int, int, int, int, str]:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?(.*)$", ver)
    if not m:
        return (0, 0, 0, 0, ver)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0), m.group(5))


def update_release(
    fnpack_path: Path,
    version: str,
    assets_dir: Path,
    *,
    repo_slug: str = REPO_SLUG,
    x86_variant: str = "slim",
    updated_at: str = "",
    changelog_zh: str = "",
    changelog_en: str = "",
    allow_overwrite: bool = False,
    root: Path | None = ROOT,
) -> dict:
    version = version.lstrip("v").strip()
    if not SEMVER_LIKE_RE.fullmatch(version):
        raise ValueError(f"非法版本号: {version!r}")

    data = json.loads(fnpack_path.read_text(encoding="utf-8"))
    app = data["apps"][APP_KEY]
    releases = app.setdefault("releases", {})

    x86_name = f"{APP_KEY}-{x86_variant}-x86_64.fpk"
    arm_name = f"{APP_KEY}-slim-arm64.fpk"
    x86_file = assets_dir / x86_name
    arm_file = assets_dir / arm_name

    packages: dict[str, dict] = {}
    for arch, fpk_file, asset_name in (
        ("x86", x86_file, x86_name),
        ("arm", arm_file, arm_name),
    ):
        if not fpk_file.is_file():
            raise FileNotFoundError(f"缺少 {arch} 架构安装包: {fpk_file}")
        packages[arch] = {
            "download_url": f"https://github.com/{repo_slug}/releases/download/v{version}/{asset_name}",
            "sha256": _sha256_file(fpk_file),
            "size": fpk_file.stat().st_size,
        }

    if version in releases and not allow_overwrite:
        existing_pkgs = (releases[version] or {}).get("packages") or {}
        if existing_pkgs != packages:
            raise RuntimeError(
                f"版本 {version} 已存在于 fnpack.json 且安装包哈希/大小不同；"
                "遵循 FnDepot 不可变规范，拒绝静默替换（如需覆盖请显式传入 --allow-overwrite）"
            )

    ts = updated_at.strip() or datetime.now(CST).replace(microsecond=0).isoformat()
    zh = changelog_zh.strip() or _extract_changelog_summary((root or ROOT) / "CHANGELOG.md", version) or (
        f"同步上游 NousResearch/hermes-agent v{version}，发布 x86_64 与 ARM64 原生安装包。"
    )
    en = changelog_en.strip() or (
        f"Synced with upstream NousResearch/hermes-agent v{version} for x86_64 and ARM64 fnOS."
    )

    releases[version] = {
        "changelog": zh,
        "updated_at": ts,
        "i18n": {
            "en-US": {
                "changelog": en,
            }
        },
        "packages": packages,
    }
    app["releases"] = {k: releases[k] for k in sorted(releases.keys(), key=_semver_sort_key)}
    app["details_updated_at"] = ts

    errors = validate_fnpack_data(data, root=root)
    if errors:
        raise ValueError("更新后的 fnpack.json 未通过 FnDepot V2 校验:\n- " + "\n- ".join(errors))

    fnpack_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fnpack", type=Path, default=FNPACK_PATH, help="Path to fnpack.json")
    parser.add_argument("--validate", action="store_true", help="Validate fnpack.json against FnDepot V2 spec")
    parser.add_argument("--version", default="", help="Release version to record (e.g. 1.0.8)")
    parser.add_argument("--assets-dir", type=Path, help="Directory containing built .fpk release assets")
    parser.add_argument("--x86-variant", choices=("slim", "full"), default="slim", help="x86_64 variant for FnDepot")
    parser.add_argument("--updated-at", default="", help="ISO 8601 timestamp with timezone offset")
    parser.add_argument("--changelog-zh", default="", help="Chinese release changelog override")
    parser.add_argument("--changelog-en", default="", help="English release changelog override")
    parser.add_argument("--allow-overwrite", action="store_true", help="Allow updating an existing version entry")
    args = parser.parse_args()

    if args.version:
        if not args.assets_dir:
            parser.error("--assets-dir is required when --version is specified")
        update_release(
            args.fnpack,
            args.version,
            args.assets_dir,
            x86_variant=args.x86_variant,
            updated_at=args.updated_at,
            changelog_zh=args.changelog_zh,
            changelog_en=args.changelog_en,
            allow_overwrite=args.allow_overwrite,
            root=args.fnpack.resolve().parent,
        )
        print(f"Updated {args.fnpack} with release v{args.version.lstrip('v')}")

    if args.validate or not args.version:
        errors = validate_fnpack_file(args.fnpack, root=args.fnpack.resolve().parent)
        if errors:
            print("FnDepot V2 validation failed:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
        print(f"FnDepot V2 validation passed: {args.fnpack}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
