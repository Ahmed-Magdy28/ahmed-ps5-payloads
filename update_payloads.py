from catalog import (
    save_catalog,
    load_catalog,
    load_archive,
    save_archive,
    filename_stem,
    payload_id,
)
import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone

JSON_FILE = "payloads.json"
JSON_V2_FILE = "payloads_v2.json"
ARCHIVE_V2_FILE = "payloads_archive_v2.json"
ARCHIVE_MD_FILE = "ARCHIVE.md"
MAX_ARCHIVE_VERSIONS = 3
PAYLOADS_DIR = "payloads"
DEFAULT_MIRROR_REPO = "Ahmed-Magdy28/ahmed-ps5-payloads"
MIRROR_REPO = os.environ.get("GITHUB_REPOSITORY", DEFAULT_MIRROR_REPO) or DEFAULT_MIRROR_REPO
MIRROR_OWNER, MIRROR_NAME = MIRROR_REPO.split("/", 1)
MIRROR_TAG = "payloads-mirror"
BASE_URL = f"https://github.com/{MIRROR_REPO}/releases/download/{MIRROR_TAG}"
STATS_FILE = "download_stats.json"
USER_AGENT = "ahmed-ps5-payloads-updater"

_PRERELEASE_RANKS = {
    "dev": -4,
    "nightly": -4,
    "snapshot": -4,
    "alpha": -3,
    "a": -3,
    "beta": -2,
    "b": -2,
    "pre": -1,
    "rc": -1,
}


def get_github_token():
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")


def github_api_request(endpoint, method="GET"):
    url = f"https://api.github.com/{endpoint.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = get_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        body = response.read()
        if not body:
            return None
        return json.loads(body.decode("utf-8"))


def get_repo_info(url):
    # Extract domain, owner and repo from various Git URL formats
    match = re.search(r"https?://([^/]+)/([^/]+)/([^/]+)", url)
    if match:
        domain = match.group(1)
        owner = match.group(2)
        repo = match.group(3).rstrip("/")
        if repo.endswith(".git"):
            repo = repo[:-4]
        if repo == "releases":
            parts = url.split("/")
            try:
                idx = parts.index(domain)
                owner = parts[idx + 1]
                repo = parts[idx + 2]
            except (ValueError, IndexError):
                pass
        return domain, owner, repo
    return None, None, None


def _parse_version(version_str):
    if not version_str:
        return None
    s = str(version_str).strip()
    # Handle prefixed tags like "HYPERHEN_V0_9_5", "vk-285-355", or "v1.2.3"
    prefix_match = re.match(r"^[A-Za-z][A-Za-z0-9_-]*?[_-][vV]?(?=\d)", s)
    if prefix_match:
        s = s[prefix_match.end():]
    elif re.match(r"^[vV]\d", s):
        s = s[1:]
    match = re.match(r"^(\d+(?:[._-]\d+)*)(.*)$", s)
    if not match:
        return None

    core = tuple(int(part) for part in re.split(r"[._-]", match.group(1)))
    rest = match.group(2).strip().lstrip("-_.")
    if not rest:
        return core, 0, ()

    rest_lower = rest.lower()
    tokens = []
    for part in re.findall(r"[a-z]+|\d+", rest_lower):
        if part.isdigit():
            tokens.append((1, int(part)))
        else:
            tokens.append((0, part))

    first_word = next((val for kind, val in tokens if kind == 0), "")
    if first_word in _PRERELEASE_RANKS:
        stability = _PRERELEASE_RANKS[first_word]
    elif "stable" in rest_lower or "final" in rest_lower or "release" in rest_lower:
        stability = 0
    else:
        stability = 1

    return core, stability, tuple(tokens)


def is_newer_version(current_version, remote_version, current_date=None, remote_date=None):
    """Return True if remote_version is strictly newer than current_version."""
    cur = (current_version or "").strip()
    rem = (remote_version or "").strip()
    if not rem:
        return False
    if not cur:
        return True
    if cur == rem:
        return False

    cur_parsed = _parse_version(cur)
    rem_parsed = _parse_version(rem)

    if cur_parsed and rem_parsed:
        cur_core, cur_stab, cur_tokens = cur_parsed
        rem_core, rem_stab, rem_tokens = rem_parsed

        max_len = max(len(cur_core), len(rem_core))
        cur_padded = cur_core + (0,) * (max_len - len(cur_core))
        rem_padded = rem_core + (0,) * (max_len - len(rem_core))
        if rem_padded != cur_padded:
            return rem_padded > cur_padded

        if rem_stab != cur_stab:
            # Handle post-release patch letter suffixes (e.g. "0.4" -> "0.4a")
            # that collide with single-letter pre-release tokens ("a"/"b") when
            # the remote release was published strictly after the current one.
            if (
                cur_stab == 0
                and not cur_tokens
                and len(rem_tokens) == 1
                and rem_tokens[0][0] == 0
                and rem_tokens[0][1] in ("a", "b")
                and remote_date
                and current_date
                and remote_date > current_date
            ):
                return True
            return rem_stab > cur_stab

        if rem_tokens != cur_tokens:
            return rem_tokens > cur_tokens

        return False

    if remote_date and current_date:
        return remote_date > current_date
    return True


def get_latest_release(domain, owner, repo):
    try:
        if domain == "github.com":
            return github_api_request(f"repos/{owner}/{repo}/releases/latest")
        else:
            api_url = f"https://{domain}/api/v1/repos/{owner}/{repo}/releases/latest"
            req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        hint = " (set GITHUB_TOKEN to avoid rate limits)" if e.code == 403 else ""
        print(f"Error fetching {domain}/{owner}/{repo}: HTTP {e.code}{hint}")
        return None
    except Exception as e:
        print(f"Error fetching {domain}/{owner}/{repo}: {e}")
        return None


def download_file(url, filename):
    os.makedirs(PAYLOADS_DIR, exist_ok=True)
    filepath = os.path.join(PAYLOADS_DIR, filename)
    print(f"  Downloading {filename}...")
    try:
        headers = {"User-Agent": USER_AGENT}
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as response:
            with open(filepath, "wb") as f:
                shutil.copyfileobj(response, f)
        return True
    except Exception as e:
        print(f"  Error downloading {filename}: {e}")
        return False


def calculate_checksum(filepath):
    sha256 = hashlib.sha256()
    try:
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                sha256.update(chunk)
        return sha256.hexdigest()
    except Exception as e:
        print(f"  Error calculating checksum: {e}")
        return None


def reorder_item(item):
    order = [
        "id",
        "payload_id",
        "name",
        "filename",
        "url",
        "source",
        "source_direct",
        "asset_pattern",
        "extract_file",
        "description",
        "last_update",
        "version",
        "category",
        "checksum",
        "icon_key",
    ]
    new_item = {}
    for key in order:
        if key in item:
            new_item[key] = item[key]
    for key in item:
        if key not in new_item:
            new_item[key] = item[key]
    return new_item


def select_release_asset(item, repo_name, release):
    assets = release.get("assets", [])
    if not assets:
        return None

    asset_pattern = item.get("asset_pattern")
    has_extract = "extract_file" in item
    preferred_ext = ".bin" if "etaHEN" in repo_name else ".elf"

    def score_asset(name):
        name_lower = name.lower()

        # If we already have extract_file, we might be looking for a zip
        if has_extract and name.endswith(".zip"):
            if asset_pattern and not re.search(asset_pattern, name, re.IGNORECASE):
                return -1
            return 20

        if not (name.endswith(".elf") or name.endswith(".bin") or (has_extract and name.endswith(".zip"))):
            if not name.endswith(preferred_ext):
                return -1

        if asset_pattern and not re.search(asset_pattern, name, re.IGNORECASE):
            return -1

        score = 0
        if name.endswith(preferred_ext):
            score += 5
        if "ps5" in name_lower:
            score += 10
        if "ps4" in name_lower:
            score -= 10

        repo_or_item_name = f"{repo_name} {item.get('name', '')}".lower()
        if "install" in name_lower and "install" not in repo_or_item_name:
            score -= 5
        if "helper" in name_lower and "helper" not in repo_or_item_name:
            score -= 10
        if "stub" in name_lower and "stub" not in repo_or_item_name:
            score -= 10

        raw_words = re.findall(r"[a-z0-9]+", repo_or_item_name)
        meaningful_words = [
            w for w in raw_words if len(w) > 2 and w not in {"ps5", "ps4", "release", "payload"}
        ]
        for w in meaningful_words:
            if w in name_lower:
                score += 3

        score -= len(name) / 100.0
        return score

    prev_source = item.get("source_direct", "")
    prev_name = prev_source.split("/")[-1] if prev_source else None
    old_version = item.get("version")
    new_version = release.get("tag_name")

    # 1. First check if only the version part of the last file name changed
    selected_asset = None
    if prev_name and old_version and new_version and not any(
        bad in prev_name.lower() for bad in ["helper", "stub"]
    ):
        old_raw = old_version.lstrip("v")
        new_raw = new_version.lstrip("v")
        expected_names = [
            prev_name.replace(old_version, new_version),
            prev_name.replace(old_raw, new_raw),
            prev_name.replace("v" + old_raw, "v" + new_raw),
            prev_name.replace(old_raw, "v" + new_raw),
            prev_name.replace("v" + old_raw, new_raw),
            prev_name,
        ]
        for exp in expected_names:
            for asset in assets:
                if asset["name"] == exp:
                    if not asset_pattern or re.search(asset_pattern, asset["name"], re.IGNORECASE):
                        selected_asset = asset
                        break
            if selected_asset:
                break

    # 2. Fallback to scoring if no direct version match
    if not selected_asset:
        best_score = -2
        for asset in assets:
            score = score_asset(asset["name"])
            if score > best_score:
                best_score = score
                selected_asset = asset
        if best_score <= -1:
            selected_asset = None

    return selected_asset


def update_readme():
    try:
        payloads = load_catalog()
    except Exception:
        print(f"Error: {JSON_V2_FILE} / {JSON_FILE} not found. Cannot update README.")
        return

    table_rows = [
        "| Payload | Version | Description | Last Updated | Source | Download |",
        "| --- | --- | --- | --- | --- | --- |",
    ]

    for item in payloads:
        name = item.get("name", "Unknown")
        version = item.get("version", "Unknown")
        description = item.get("description", "")
        last_update = item.get("last_update", "Unknown")
        source = item.get("source", "#")
        url = item.get("url", "#")

        if not description:
            description = "No description provided."

        table_rows.append(
            f"| **{name}** | `{version}` | {description} | `{last_update}` | [Source]({source}) | [Download]({url}) |"
        )

    table_content = "\n".join(table_rows)
    readme_path = "README.md"

    template = f"""# PS5 Payloads Mirror

This repository contains an automated mirror of useful payloads for the PlayStation 5.

## Available Payloads

<!-- PAYLOADS_START -->
{table_content}
<!-- PAYLOADS_END -->

## Support & Suggestions

If you have suggestions for a new payload to be added or if there's an important issue with some payload, please report them in the [Issues section](https://github.com/{MIRROR_REPO}/issues/new).
"""

    if not os.path.exists(readme_path):
        print(f"Creating {readme_path}...")
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(template)
    else:
        with open(readme_path, "r", encoding="utf-8") as f:
            content = f.read()

        start_marker = "<!-- PAYLOADS_START -->"
        end_marker = "<!-- PAYLOADS_END -->"

        if start_marker in content and end_marker in content:
            pattern = re.compile(f"{start_marker}.*?{end_marker}", re.DOTALL)
            new_content = pattern.sub(f"{start_marker}\n{table_content}\n{end_marker}", content)
        else:
            print("Markers not found in README.md. Appending table at the end.")
            new_content = content + f"\n## Available Payloads\n\n{start_marker}\n{table_content}\n{end_marker}\n"

        if new_content != content:
            print(f"Updating {readme_path}...")
            with open(readme_path, "w", encoding="utf-8") as f:
                f.write(new_content)


def build_archive_entry(item):
    filename = item.get("filename")
    version = item.get("version")
    if not filename or not version:
        return None
    base_id = item.get("id") or payload_id(item.get("name", ""))
    base_name = item.get("name") or base_id
    archived = {
        "id": payload_id(f"{base_id}-{version}"),
        "payload_id": base_id,
        "name": f"{base_name} ({version})",
        "filename": filename,
        "url": f"{BASE_URL}/{filename}",
        "source": item.get("source", ""),
        "source_direct": item.get("source_direct", ""),
        "description": item.get("description", ""),
        "last_update": item.get("last_update", ""),
        "version": version,
        "category": item.get("category", "Uncategorized"),
        "checksum": item.get("checksum", ""),
    }
    if item.get("icon_key"):
        archived["icon_key"] = item["icon_key"]
    return reorder_item(archived)


def trim_archive(archive, active_filenames, max_per_payload=MAX_ARCHIVE_VERSIONS):
    counts = {}
    seen_ids = set()
    seen_files = set()
    trimmed = []
    for entry in archive:
        filename = entry.get("filename")
        entry_id = entry.get("id")
        if not filename or filename in active_filenames or filename in seen_files:
            continue
        if entry_id and entry_id in seen_ids:
            continue
        group_key = entry.get("payload_id") or filename_stem(entry)
        count = counts.get(group_key, 0)
        if count >= max_per_payload:
            continue
        counts[group_key] = count + 1
        seen_files.add(filename)
        if entry_id:
            seen_ids.add(entry_id)
        trimmed.append(reorder_item(entry))
    trimmed.sort(key=lambda x: x.get("last_update", ""), reverse=True)
    return trimmed


def update_archive_md(archive=None):
    if archive is None:
        archive = load_archive()

    raw_url = f"https://raw.githubusercontent.com/{MIRROR_REPO}/main/{ARCHIVE_V2_FILE}"
    lines = [
        "# PS5 Payloads Archive (Previous Versions)",
        "",
        f"This archive keeps up to the last **{MAX_ARCHIVE_VERSIONS}** previous versions of each payload for easy rollback or manual download.",
        "",
        "## Use in Payload Manager (`pldmgr`)",
        "",
        "In **Payload Manager → Settings → Manage Sources**, add this custom repository URL:",
        "",
        "```text",
        raw_url,
        "```",
        "",
        "## Archived Payloads",
        "",
    ]

    if archive:
        lines.append("| Payload | Version | Released | Category | Source | Download |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item in archive:
            name = item.get("name", "Unknown")
            version = item.get("version", "Unknown")
            last_update = item.get("last_update", "Unknown")
            category = item.get("category", "")
            source = item.get("source", "#")
            url = item.get("url", "#")
            lines.append(
                f"| **{name}** | `{version}` | `{last_update}` | {category} | [Source]({source}) | [Download]({url}) |"
            )
    else:
        lines.append("_No previous versions archived yet. Previous versions will appear here automatically as payloads update._")

    new_content = "\n".join(lines) + "\n"
    existing = None
    if os.path.exists(ARCHIVE_MD_FILE):
        with open(ARCHIVE_MD_FILE, "r", encoding="utf-8") as f:
            existing = f.read()

    if new_content != existing:
        print(f"Updating {ARCHIVE_MD_FILE}...")
        with open(ARCHIVE_MD_FILE, "w", encoding="utf-8") as f:
            f.write(new_content)


def get_mirror_assets():
    try:
        release_info = github_api_request(f"repos/{MIRROR_OWNER}/{MIRROR_NAME}/releases/tags/{MIRROR_TAG}")
        if release_info:
            return {asset["name"] for asset in release_info.get("assets", [])}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"Mirror release '{MIRROR_TAG}' not found on {MIRROR_REPO} yet.")
        else:
            print(f"Error fetching mirror assets from {MIRROR_REPO}: HTTP {e.code}")
    except Exception as e:
        print(f"Error fetching mirror assets from {MIRROR_REPO}: {e}")
    return set()


def cleanup_and_record_stats():
    print("\nChecking for stale release assets to record stats and clean up...")
    if not get_github_token():
        print("  GITHUB_TOKEN not set; skipping remote stale asset cleanup.")
        return

    try:
        payloads = load_catalog()
        archive = load_archive()
        expected_files = {p["filename"] for p in payloads if "filename" in p} | {
            a["filename"] for a in archive if "filename" in a
        }

        release_info = github_api_request(f"repos/{MIRROR_OWNER}/{MIRROR_NAME}/releases/tags/{MIRROR_TAG}")
        if not release_info:
            return

        assets = release_info.get("assets", [])

        stats = {}
        if os.path.exists(STATS_FILE):
            try:
                with open(STATS_FILE, "r", encoding="utf-8") as f:
                    stats = json.load(f)
            except Exception:
                pass

        deleted_count = 0
        stats_updated = False
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        for asset in assets:
            asset_name = asset["name"]
            asset_id = asset["id"]
            download_count = asset.get("download_count", 0)

            if asset_name not in expected_files:
                print(f"  Recording stats for stale asset: {asset_name} (Downloads: {download_count})...")
                stats[asset_name] = {
                    "download_count": download_count,
                    "deleted_at": today_utc,
                }
                stats_updated = True

                print(f"  Removing stale asset: {asset_name} (ID: {asset_id})...")
                github_api_request(
                    f"repos/{MIRROR_OWNER}/{MIRROR_NAME}/releases/assets/{asset_id}",
                    method="DELETE",
                )
                print(f"  Successfully removed {asset_name}.")
                deleted_count += 1

        if stats_updated:
            with open(STATS_FILE, "w", encoding="utf-8") as f:
                json.dump(stats, f, indent=2)
                f.write("\n")

        if deleted_count == 0:
            print("  No stale assets to remove.")
        else:
            print(f"  Removed {deleted_count} stale assets and recorded their stats.")

    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"  Mirror release '{MIRROR_TAG}' does not exist on {MIRROR_REPO} yet; skipping cleanup.")
        else:
            print(f"Error cleaning up release assets: HTTP {e.code}")
    except Exception as e:
        print(f"Error cleaning up release assets: {e}")


def update_payloads(target_name=None, dry_run=False):
    if not os.path.exists(JSON_V2_FILE) and not os.path.exists(JSON_FILE):
        print(f"Error: Neither {JSON_V2_FILE} nor {JSON_FILE} found.")
        return 1

    payloads = load_catalog()
    archive = load_archive()
    print(
        f"Loaded {len(payloads)} payloads and {len(archive)} archived versions "
        f"(mirror target: {MIRROR_REPO}, keeping last {MAX_ARCHIVE_VERSIONS} old versions/payload)."
    )
    if dry_run:
        print("Running in DRY-RUN mode: no files will be downloaded or modified.")
    else:
        os.makedirs(PAYLOADS_DIR, exist_ok=True)

    mirror_assets = get_mirror_assets()

    updated = False
    archive_updated = False
    checked_count = 0
    updates_found = 0
    mirror_syncs = 0
    errors = 0

    for item in payloads:
        if target_name and item.get("name") != target_name and item.get("id") != target_name:
            continue

        source = item.get("source")
        if not source:
            if item.get("name") == "ps5debug" and item.get("filename") in mirror_assets:
                expected_url = f"{BASE_URL}/{item['filename']}"
                if item.get("url") != expected_url:
                    if dry_run:
                        print(f"[DRY-RUN] Would update URL for {item['name']} -> {expected_url}")
                    else:
                        item["url"] = expected_url
                        updated = True
            continue

        domain, owner, repo_name = get_repo_info(source)
        if not owner:
            continue

        checked_count += 1
        print(f"Checking {item.get('name', repo_name)} ({owner}/{repo_name} on {domain})...")
        release = get_latest_release(domain, owner, repo_name)
        if not release:
            errors += 1
            continue

        selected_asset = select_release_asset(item, repo_name, release)
        if not selected_asset:
            print(f"  No suitable asset found for {source}")
            continue

        gh_url = selected_asset["browser_download_url"]
        original_filename = selected_asset["name"]
        old_version = item.get("version")
        new_version = release["tag_name"]
        published_at = release.get("published_at") or ""
        release_date = (
            published_at[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}", published_at)
            else datetime.now(timezone.utc).strftime("%Y-%m-%d")
        )
        is_zip = original_filename.endswith(".zip")

        final_name = item.get("name", repo_name)
        if is_zip:
            ext = "elf"
        else:
            ext = original_filename.rsplit(".", 1)[1] if "." in original_filename else "bin"

        new_filename = f"{filename_stem(item)}_{new_version}.{ext}"
        expected_url = f"{BASE_URL}/{new_filename}"
        filepath = os.path.join(PAYLOADS_DIR, new_filename)

        version_is_newer = is_newer_version(old_version, new_version, item.get("last_update"), release_date)
        same_version = (old_version or "").strip() == (new_version or "").strip()

        if not version_is_newer and not same_version:
            print(f"  Skipping older remote tag {new_version} (current: {old_version})")
            continue

        needs_mirror_download = same_version and (
            new_filename not in mirror_assets
            or item.get("filename") != new_filename
            or item.get("source_direct") != gh_url
            or not item.get("checksum")
        )
        needs_download = version_is_newer or needs_mirror_download

        if needs_download:
            if version_is_newer:
                updates_found += 1
                reason = f"Update found: {old_version or 'none'} -> {new_version}"
            else:
                mirror_syncs += 1
                reason = f"Mirror sync needed for {new_version} ({new_filename})"

            if dry_run:
                print(f"  [DRY-RUN] {reason}")
                print(f"            Asset: {original_filename} -> {new_filename}")
                print(f"            URL:   {expected_url}")
                continue

            print(f"  {reason}")

            if item.get("filename") and item["filename"] != new_filename:
                old_path = os.path.join(PAYLOADS_DIR, item["filename"])
                if os.path.exists(old_path):
                    print(f"  Removing old file {item['filename']}...")
                    os.remove(old_path)

            success = False
            extract_file = item.get("extract_file")

            if is_zip:
                print(f"  Processing ZIP update: {original_filename}")
                with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
                    tmp_path = tmp_file.name

                try:
                    req = urllib.request.Request(gh_url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=60) as response:
                        with open(tmp_path, "wb") as f:
                            shutil.copyfileobj(response, f)

                    with zipfile.ZipFile(tmp_path, "r") as z:
                        if not extract_file:
                            elf_files = [f for f in z.namelist() if f.lower().endswith(".elf")]
                            if len(elf_files) == 1:
                                extract_file = elf_files[0]
                                print(f"  Auto-detected internal file: {extract_file}")
                            elif len(elf_files) > 1:
                                print("  Error: Multiple .elf files in zip and no extract_file in JSON.")
                                continue
                            else:
                                print("  Error: No .elf files found in zip.")
                                continue

                        print(f"  Extracting {extract_file} to {new_filename}...")
                        with z.open(extract_file) as source_f, open(filepath, "wb") as target_f:
                            shutil.copyfileobj(source_f, target_f)
                    success = True
                except Exception as e:
                    print(f"  Error processing zip update: {e}")
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
            else:
                success = download_file(gh_url, new_filename)
                if success and "extract_file" in item:
                    del item["extract_file"]

            if success:
                checksum = calculate_checksum(filepath)
                if not checksum:
                    print("  Skipping update due to checksum calculation failure.")
                    errors += 1
                    continue
                if version_is_newer and item.get("filename") and item["filename"] != new_filename:
                    if item["filename"] in mirror_assets:
                        archived_entry = build_archive_entry(item)
                        if archived_entry:
                            archive.insert(0, archived_entry)
                            archive_updated = True
                            print(f"  Archived previous version: {item['filename']}")
                item["name"] = final_name
                item["version"] = new_version
                item["filename"] = new_filename
                item["url"] = expected_url
                item["source_direct"] = gh_url
                item["last_update"] = release_date
                item["checksum"] = checksum
                if extract_file and is_zip:
                    item["extract_file"] = extract_file
                mirror_assets.add(new_filename)
                updated = True
            else:
                print("  Skipping update due to download failure.")
                errors += 1
        elif item.get("url") != expected_url and new_filename in mirror_assets:
            mirror_syncs += 1
            if dry_run:
                print(f"  [DRY-RUN] Would update mirror URL -> {expected_url}")
            else:
                item["url"] = expected_url
                updated = True
                print(f"  Updated mirror URL ({new_version})")
        else:
            print(f"  Already up to date ({new_version})")

    if dry_run:
        print(
            f"\n[DRY-RUN] Summary: checked={checked_count}, updates={updates_found}, "
            f"mirror_syncs={mirror_syncs}, errors={errors}"
        )
        return 0

    for item in payloads:
        filename = item.get("filename")
        if filename and filename in mirror_assets:
            expected_url = f"{BASE_URL}/{filename}"
            if item.get("url") != expected_url:
                item["url"] = expected_url
                updated = True

    if updated:
        payloads.sort(key=lambda x: x.get("last_update", ""), reverse=True)
        payloads = [reorder_item(p) for p in payloads]
        save_catalog(payloads)
        print(f"\nSuccessfully updated {JSON_V2_FILE} and {JSON_FILE}.")
        update_readme()
    else:
        print(f"\nNo payload updates required; {JSON_V2_FILE} and {JSON_FILE} left unchanged.")

    active_filenames = {p["filename"] for p in payloads if p.get("filename")}
    trimmed_archive = trim_archive(archive, active_filenames, max_per_payload=MAX_ARCHIVE_VERSIONS)
    if archive_updated or trimmed_archive != archive or not os.path.exists(ARCHIVE_V2_FILE):
        save_archive(trimmed_archive)
        update_archive_md(trimmed_archive)
        print(f"Successfully updated {ARCHIVE_V2_FILE} and {ARCHIVE_MD_FILE} ({len(trimmed_archive)} archived entries).")

    if not target_name:
        cleanup_and_record_stats()

    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Update PS5 payloads catalog and mirror release binaries."
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional payload name or id to check/update exclusively.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check remote releases without downloading binaries or modifying files.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(update_payloads(target_name=args.target, dry_run=args.dry_run))
