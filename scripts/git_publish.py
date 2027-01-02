from __future__ import annotations

from collections.abc import Callable
import csv
from io import StringIO
import json
from pathlib import Path
import subprocess

from ads_data import decode_ads_snapshot, merge_ads_snapshot_periods, write_encrypted_ads_snapshot


class RemoteSyncError(RuntimeError):
    """Raised when publishing cannot safely synchronize with the remote branch."""


ORDER_SNAPSHOT = "snapshot/dashboard_snapshot.csv"
ORDER_METADATA = "snapshot/dashboard_snapshot.metadata.json"
ADS_SNAPSHOT = "snapshot/published_ads_snapshot.enc"


def prepare_ads_snapshot_period_publish(
    repo: Path,
    incoming: dict,
    months: set[str],
    keys: tuple[str, ...],
    remote_ref: str,
) -> None:
    remote_files = run_git(repo, "ls-tree", remote_ref, "--", ADS_SNAPSHOT).stdout
    base = None
    if remote_files:
        remote_content = run_git(repo, "show", f"{remote_ref}:{ADS_SNAPSHOT}").stdout
        base = decode_ads_snapshot(remote_content.strip().encode("ascii"), keys)
        if base is None:
            raise RemoteSyncError("Không đọc được Ads snapshot trên remote; đã dừng publish để giữ lịch sử.")

    path = repo / ADS_SNAPSHOT
    combined = merge_ads_snapshot_periods(base, incoming, months)
    if path.exists():
        current = decode_ads_snapshot(path.read_bytes(), keys[:1])
        if (
            current is not None
            and current["imports"] == combined["imports"]
            and current["summary"].equals(combined["summary"])
        ):
            return
    write_encrypted_ads_snapshot(combined, path, keys[0])


def order_months_from_csv(content: str) -> set[str]:
    try:
        rows = csv.DictReader(StringIO(content))
        return {
            value[:7]
            for row in rows
            if len(value := str(row.get("Date", "")).strip()) >= 7
        }
    except (csv.Error, TypeError):
        return set()


def prepare_order_snapshot_period_publish(
    repo: Path,
    replace_months: set[str],
    remote: str = "origin",
    branch: str = "main",
) -> dict[str, int]:
    """Use the remote snapshot as the base and replace only selected months.

    The local import tool may have a shorter history than the live dashboard.
    Publishing must never replace that remote history wholesale: rows outside
    ``replace_months`` are copied byte-for-data from the latest remote snapshot,
    while only rows in the selected reporting month come from the local import.
    """
    months = {str(value).strip()[:7] for value in replace_months if str(value).strip()}
    if not months:
        raise RemoteSyncError("Thiếu tháng cần thay thế trong Order snapshot.")

    local_path = repo / ORDER_SNAPSHOT
    if not local_path.exists():
        raise RemoteSyncError("Không tìm thấy Order snapshot local để publish.")

    run_git(repo, "fetch", remote, branch)
    remote_ref = f"{remote}/{branch}"
    remote_snapshot = run_git(
        repo, "show", f"{remote_ref}:{ORDER_SNAPSHOT}", check=False
    )
    if remote_snapshot.returncode != 0:
        return {"remote_rows_preserved": 0, "local_rows_replaced": 0}

    local_text = local_path.read_text(encoding="utf-8")
    local_reader = csv.DictReader(StringIO(local_text))
    remote_reader = csv.DictReader(StringIO(remote_snapshot.stdout))
    local_fields = list(local_reader.fieldnames or [])
    remote_fields = list(remote_reader.fieldnames or [])
    if not local_fields or set(local_fields) != set(remote_fields):
        raise RemoteSyncError(
            "Schema Order snapshot local không khớp remote; đã dừng để bảo toàn lịch sử."
        )

    remote_rows = list(remote_reader)
    local_rows = list(local_reader)
    preserved = [
        row for row in remote_rows if str(row.get("Date", ""))[:7] not in months
    ]
    replacements = [
        row for row in local_rows if str(row.get("Date", ""))[:7] in months
    ]
    replacements_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}
    for row in replacements:
        key = (str(row.get("Store", "")), str(row.get("Date", ""))[:7])
        replacements_by_key.setdefault(key, []).append(row)

    # Replace each Store/month block where it already appears so every remote
    # row outside the selected month keeps its original order as well as value.
    combined: list[dict[str, str]] = []
    inserted: set[tuple[str, str]] = set()
    for row in remote_rows:
        month = str(row.get("Date", ""))[:7]
        if month not in months:
            combined.append(row)
            continue
        key = (str(row.get("Store", "")), month)
        if key not in inserted:
            combined.extend(replacements_by_key.get(key, []))
            inserted.add(key)
    for key, rows in replacements_by_key.items():
        if key not in inserted:
            combined.extend(rows)

    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=local_fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(combined)
    temporary = local_path.with_suffix(local_path.suffix + ".tmp")
    temporary.write_text(output.getvalue(), encoding="utf-8")
    temporary.replace(local_path)

    metadata_path = repo / ORDER_METADATA
    local_metadata: dict = {}
    if metadata_path.exists():
        try:
            local_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            local_metadata = {}
    remote_metadata_result = run_git(
        repo, "show", f"{remote_ref}:{ORDER_METADATA}", check=False
    )
    try:
        remote_metadata = (
            json.loads(remote_metadata_result.stdout)
            if remote_metadata_result.returncode == 0
            else {}
        )
    except (ValueError, json.JSONDecodeError):
        remote_metadata = {}
    metadata = {**remote_metadata, **local_metadata}
    dates = sorted(
        str(row.get("Date", ""))
        for row in combined
        if str(row.get("Date", "")).strip()
    )
    metadata["rows"] = len(combined)
    metadata["date_min"] = dates[0] if dates else ""
    metadata["date_max"] = dates[-1] if dates else ""
    metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "remote_rows_preserved": len(preserved),
        "local_rows_replaced": len(replacements),
    }


def ensure_remote_order_history_preserved(
    repo: Path,
    remote_ref: str,
    publish_files: list[str],
) -> None:
    if ORDER_SNAPSHOT not in {Path(item).as_posix() for item in publish_files}:
        return
    local_path = repo / ORDER_SNAPSHOT
    if not local_path.exists():
        return
    remote = run_git(
        repo, "show", f"{remote_ref}:{ORDER_SNAPSHOT}", check=False
    )
    if remote.returncode != 0:
        return
    remote_months = order_months_from_csv(remote.stdout)
    local_months = order_months_from_csv(local_path.read_text(encoding="utf-8"))
    missing = sorted(remote_months.difference(local_months))
    if missing:
        raise RemoteSyncError(
            "Đã chặn publish vì snapshot local thiếu tháng đang có trên remote: "
            + ", ".join(missing)
        )


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def is_non_fast_forward_error(error: subprocess.CalledProcessError) -> bool:
    message = f"{error.stdout or ''}\n{error.stderr or ''}".lower()
    return (
        "fetch first" in message
        or "non-fast-forward" in message
        or (
            "remote rejected" in message
            and "cannot lock ref" in message
            and "but expected" in message
        )
    )


def sync_remote_preserving(
    repo: Path,
    publish_files: list[str],
    remote: str = "origin",
    branch: str = "main",
    *,
    refresh_ads: Callable[[str], None] | None = None,
) -> None:
    """Merge the remote branch while keeping the just-built publish artifacts.

    Only conflicts in ``publish_files`` are resolved automatically. Any code or
    configuration conflict aborts the merge so the import tool cannot silently
    overwrite work from another computer.
    """

    run_git(repo, "fetch", remote, branch)
    remote_ref = f"{remote}/{branch}"
    ensure_remote_order_history_preserved(repo, remote_ref, publish_files)
    if refresh_ads is not None:
        refresh_ads(remote_ref)
    preserved = {
        relative: (repo / relative).read_bytes()
        for relative in publish_files
        if (repo / relative).exists()
    }
    allowed = {Path(relative).as_posix() for relative in publish_files}

    if refresh_ads is not None and run_git(
        repo, "diff", "--name-only", "HEAD", "--", ADS_SNAPSHOT
    ).stdout:
        run_git(repo, "add", "--", ADS_SNAPSHOT)
        run_git(repo, "commit", "-m", "Preserve remote Ads history", "--", ADS_SNAPSHOT)

    ancestor = run_git(
        repo, "merge-base", "--is-ancestor", remote_ref, "HEAD", check=False
    )
    if ancestor.returncode == 0:
        return

    merge = run_git(
        repo, "merge", "--no-commit", "--no-edit", remote_ref, check=False
    )
    conflicts = {
        Path(item).as_posix()
        for item in run_git(
            repo, "diff", "--name-only", "--diff-filter=U", check=False
        ).stdout.splitlines()
        if item.strip()
    }
    unexpected = conflicts - allowed
    if merge.returncode != 0 and (not conflicts or unexpected):
        merge_head = run_git(
            repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
        )
        if merge_head.returncode == 0:
            run_git(repo, "merge", "--abort", check=False)
        details = (merge.stderr or merge.stdout or "Git merge failed").strip()
        if unexpected:
            details += "\nXung đột ngoài snapshot: " + ", ".join(sorted(unexpected))
        raise RemoteSyncError(details)

    for relative, content in preserved.items():
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
    run_git(repo, "add", *publish_files)

    merge_head = run_git(
        repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
    )
    if merge_head.returncode == 0:
        run_git(repo, "commit", "-m", f"Merge {remote_ref} before publishing snapshot")


def push_with_remote_sync(
    repo: Path,
    publish_files: list[str],
    remote: str = "origin",
    branch: str = "main",
    *,
    refresh_ads: Callable[[str], None] | None = None,
) -> None:
    """Synchronize then push, retrying once if another publisher wins the race."""

    for attempt in range(2):
        sync_remote_preserving(
            repo, publish_files, remote=remote, branch=branch, refresh_ads=refresh_ads
        )
        try:
            run_git(repo, "push", remote, branch)
            return
        except subprocess.CalledProcessError as error:
            if attempt == 0 and is_non_fast_forward_error(error):
                continue
            raise
