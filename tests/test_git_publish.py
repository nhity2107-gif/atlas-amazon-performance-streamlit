from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
import pandas as pd

from ads_data import SCHEMA_VERSION, SUMMARY_COLUMNS, decode_ads_snapshot, encode_ads_snapshot

from scripts.git_publish import (
    ADS_SNAPSHOT,
    RemoteSyncError,
    is_non_fast_forward_error,
    order_months_from_csv,
    prepare_ads_snapshot_period_publish,
    prepare_order_snapshot_period_publish,
    run_git,
    sync_remote_preserving,
)


class GitPublishTests(unittest.TestCase):
    def test_ads_publish_merges_target_stores_into_latest_remote(self) -> None:
        def snapshot(*entries):
            return {
                "schema_version": SCHEMA_VERSION,
                "imports": [
                    {"month": month, "store": store, "report": spend}
                    for month, store, spend in entries
                ],
                "summary": pd.DataFrame(
                    [(month, store, "Owner", 1, spend, 100, 2, spend / 100)
                     for month, store, spend in entries],
                    columns=["Month", "Store", *SUMMARY_COLUMNS],
                ),
            }

        primary, legacy = (Fernet.generate_key().decode() for _ in range(2))
        incoming = snapshot(("2026-09", "A", 999), ("2026-12", "A", 40))
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            path = repo / ADS_SNAPSHOT
            for september_spend in (10, 12):
                remote = snapshot(
                    ("2026-09", "A", september_spend),
                    ("2026-11", "A", 20),
                    ("2026-12", "A", 30),
                    ("2026-12", "B", 35),
                )
                encrypted = encode_ads_snapshot(remote, legacy).decode()
                with patch("scripts.git_publish.run_git", side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=ADS_SNAPSHOT),
                    subprocess.CompletedProcess([], 0, stdout=encrypted),
                ]):
                    prepare_ads_snapshot_period_publish(
                        repo, incoming, {"2026-12"}, (primary, legacy), "origin/main"
                    )
                result = decode_ads_snapshot(path.read_bytes(), (primary,))
                spends = result["summary"].set_index(["Month", "Store"])["Ads_Spend"]
                self.assertEqual(spends.to_dict(), {
                    ("2026-09", "A"): september_spend,
                    ("2026-11", "A"): 20,
                    ("2026-12", "A"): 40,
                    ("2026-12", "B"): 35,
                })
                self.assertEqual(result["imports"][-1], incoming["imports"][-1])

            before = path.read_bytes()
            with patch("scripts.git_publish.run_git", side_effect=[
                subprocess.CompletedProcess([], 0, stdout=ADS_SNAPSHOT),
                subprocess.CompletedProcess([], 0, stdout=encrypted),
            ]):
                with self.assertRaisesRegex(RemoteSyncError, "Không đọc được Ads snapshot"):
                    prepare_ads_snapshot_period_publish(
                        repo, incoming, {"2026-12"}, (primary,), "origin/main"
                    )
            self.assertEqual(path.read_bytes(), before)

    def test_order_month_parser_returns_distinct_months(self) -> None:
        content = "Store,Date,ASIN\nA,2026-07-01,X\nA,2026-08-02,Y\nA,2026-08-03,Z\n"
        self.assertEqual(order_months_from_csv(content), {"2026-07", "2026-08"})

    def test_detects_fetch_first_error(self) -> None:
        error = subprocess.CalledProcessError(
            1,
            ["git", "push"],
            stderr="! [rejected] main -> main (fetch first)",
        )
        self.assertTrue(is_non_fast_forward_error(error))

    def test_detects_remote_ref_lock_race_as_retryable(self) -> None:
        error = subprocess.CalledProcessError(
            1,
            ["git", "push"],
            stderr=(
                "! [remote rejected] main -> main "
                "(cannot lock ref 'refs/heads/main': is at 5139efd "
                "but expected 60186ad)"
            ),
        )
        self.assertTrue(is_non_fast_forward_error(error))

    def test_period_publish_preserves_remote_history_and_replaces_only_month(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            remote = root / "remote.git"
            seed = root / "seed"
            local = root / "local"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
            run_git(seed, "config", "user.email", "tests@example.com")
            run_git(seed, "config", "user.name", "Tests")
            (seed / "snapshot").mkdir()
            (seed / "snapshot" / "dashboard_snapshot.csv").write_text(
                "Store,Date,ASIN,Revenue\n"
                "A,2025-01-01,OLD-JAN,10\n"
                "A,2026-11-30,OLD-NOV,20\n"
                "A,2026-12-17,OLD-DEC,30\n",
                encoding="utf-8",
            )
            (seed / "snapshot" / "dashboard_snapshot.metadata.json").write_text(
                json.dumps({
                    "rows": 3,
                    "date_min": "2025-01-01",
                    "date_max": "2026-12-17",
                    "fbm_monthly": {"2025-01": {"kept": True}},
                }),
                encoding="utf-8",
            )
            run_git(seed, "add", ".")
            run_git(seed, "commit", "-m", "remote history")
            run_git(seed, "branch", "-M", "main")
            run_git(seed, "push", "-u", "origin", "main")

            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                check=True,
                capture_output=True,
            )
            (local / "snapshot" / "dashboard_snapshot.csv").write_text(
                "Store,Date,ASIN,Revenue\n"
                "A,2026-11-01,LOCAL-NOV,999\n"
                "A,2026-12-18,NEW-DEC,40\n",
                encoding="utf-8",
            )
            (local / "snapshot" / "dashboard_snapshot.metadata.json").write_text(
                json.dumps({"report_as_of_date": "2026-12-18"}),
                encoding="utf-8",
            )

            result = prepare_order_snapshot_period_publish(local, {"2026-12"})
            snapshot = (local / "snapshot" / "dashboard_snapshot.csv").read_text(
                encoding="utf-8"
            )
            metadata = json.loads(
                (local / "snapshot" / "dashboard_snapshot.metadata.json").read_text(
                    encoding="utf-8"
                )
            )

            self.assertIn("OLD-JAN", snapshot)
            self.assertIn("OLD-NOV", snapshot)
            self.assertIn("NEW-DEC", snapshot)
            self.assertNotIn("LOCAL-NOV", snapshot)
            self.assertNotIn("OLD-DEC", snapshot)
            self.assertEqual(result["remote_rows_preserved"], 2)
            self.assertEqual(result["local_rows_replaced"], 1)
            self.assertEqual(metadata["rows"], 3)
            self.assertEqual(metadata["date_min"], "2025-01-01")
            self.assertEqual(metadata["date_max"], "2026-12-18")
            self.assertEqual(metadata["report_as_of_date"], "2026-12-18")
            self.assertEqual(metadata["fbm_monthly"], {"2025-01": {"kept": True}})

    def test_sync_keeps_local_snapshot_and_merges_remote_code(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            remote = root / "remote.git"
            seed = root / "seed"
            local = root / "local"
            other = root / "other"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
            run_git(seed, "config", "user.email", "tests@example.com")
            run_git(seed, "config", "user.name", "Tests")
            (seed / "snapshot").mkdir()
            (seed / "snapshot" / "dashboard_snapshot.csv").write_text("base\n", encoding="utf-8")
            (seed / "app.py").write_text("base\n", encoding="utf-8")
            run_git(seed, "add", ".")
            run_git(seed, "commit", "-m", "base")
            run_git(seed, "branch", "-M", "main")
            run_git(seed, "push", "-u", "origin", "main")

            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(other)],
                check=True,
                capture_output=True,
            )
            for repo in (local, other):
                run_git(repo, "config", "user.email", "tests@example.com")
                run_git(repo, "config", "user.name", "Tests")

            (local / "snapshot" / "dashboard_snapshot.csv").write_text("local latest\n", encoding="utf-8")
            run_git(local, "add", ".")
            run_git(local, "commit", "-m", "local snapshot")

            (other / "snapshot" / "dashboard_snapshot.csv").write_text("remote snapshot\n", encoding="utf-8")
            (other / "app.py").write_text("remote code\n", encoding="utf-8")
            run_git(other, "add", ".")
            run_git(other, "commit", "-m", "remote update")
            run_git(other, "push", "origin", "main")

            sync_remote_preserving(local, ["snapshot/dashboard_snapshot.csv"])

            self.assertEqual(
                (local / "snapshot" / "dashboard_snapshot.csv").read_text(encoding="utf-8"),
                "local latest\n",
            )
            self.assertEqual((local / "app.py").read_text(encoding="utf-8"), "remote code\n")
            self.assertEqual(run_git(local, "status", "--porcelain").stdout, "")

    def test_sync_blocks_local_snapshot_that_drops_remote_months(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            remote = root / "remote.git"
            seed = root / "seed"
            local = root / "local"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
            run_git(seed, "config", "user.email", "tests@example.com")
            run_git(seed, "config", "user.name", "Tests")
            (seed / "snapshot").mkdir()
            (seed / "snapshot" / "dashboard_snapshot.csv").write_text(
                "Store,Date,ASIN\nA,2026-07-01,X\nA,2026-08-01,Y\n",
                encoding="utf-8",
            )
            run_git(seed, "add", ".")
            run_git(seed, "commit", "-m", "historical snapshot")
            run_git(seed, "branch", "-M", "main")
            run_git(seed, "push", "-u", "origin", "main")

            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                check=True,
                capture_output=True,
            )
            run_git(local, "config", "user.email", "tests@example.com")
            run_git(local, "config", "user.name", "Tests")
            (local / "snapshot" / "dashboard_snapshot.csv").write_text(
                "Store,Date,ASIN\nA,2026-08-02,Z\n",
                encoding="utf-8",
            )
            run_git(local, "add", ".")
            run_git(local, "commit", "-m", "drops July")

            with self.assertRaisesRegex(RemoteSyncError, "2026-07"):
                sync_remote_preserving(
                    local, ["snapshot/dashboard_snapshot.csv"]
                )


if __name__ == "__main__":
    unittest.main()
