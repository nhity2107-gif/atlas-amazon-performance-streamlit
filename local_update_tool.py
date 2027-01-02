from __future__ import annotations

from datetime import date, datetime, timezone
from functools import partial
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pandas as pd
import streamlit as st

import ads_data as _ads_data
from lark_data import LarkConfig, fetch_lark_frames
import lark_snapshot_store as _lark_snapshot_store
import snapshot_store as _snapshot_store
import scripts.local_data_pipeline as _local_data_pipeline
from scripts.git_publish import (
    prepare_ads_snapshot_period_publish,
    prepare_order_snapshot_period_publish,
    push_with_remote_sync,
)
import target_data as _target_data


_ads_data = importlib.reload(_ads_data)
ads_fba_employee_summary = _ads_data.ads_fba_employee_summary
ads_fulfillment_summary = _ads_data.ads_fulfillment_summary
build_ads_employee_summary_from_reports = _ads_data.build_ads_employee_summary_from_reports
load_ads_snapshot = _ads_data.load_ads_snapshot
read_ads_workbook = _ads_data.read_ads_workbook
upsert_ads_snapshot = _ads_data.upsert_ads_snapshot
_lark_snapshot_store = importlib.reload(_lark_snapshot_store)
load_lark_snapshot = _lark_snapshot_store.load_lark_snapshot
save_encrypted_lark_snapshot = _lark_snapshot_store.save_encrypted_lark_snapshot
save_lark_snapshot = _lark_snapshot_store.save_lark_snapshot
_snapshot_store = importlib.reload(_snapshot_store)
_local_data_pipeline = importlib.reload(_local_data_pipeline)
export_snapshot = _local_data_pipeline.export_snapshot
ingest_order_report = _local_data_pipeline.ingest_order_report
prepare_order_rows = _local_data_pipeline.prepare_order_rows
_target_data = importlib.reload(_target_data)
read_fbm_target_workbook = _target_data.read_fbm_target_workbook
save_fbm_target_snapshot = _target_data.save_fbm_target_snapshot
target_for_month = _target_data.target_for_month


DASHBOARD_ROOT = Path(__file__).resolve().parent
_configured_data_root = os.environ.get("ATLAS_LOCAL_DATA_ROOT", "").strip()
if _configured_data_root:
    ATLAS_ROOT = Path(_configured_data_root).expanduser().resolve()
elif sys.platform == "win32":
    # The PC installation keeps the repository in
    # D:\\Atlas Amazon Performance\\dashboard and data beside it.
    ATLAS_ROOT = DASHBOARD_ROOT.parent
else:
    # Keep Mac/Linux runtime data inside the writable project workspace.
    # This folder is gitignored and never published with the dashboard.
    ATLAS_ROOT = DASHBOARD_ROOT / ".local-data"
DATABASE = ATLAS_ROOT / "database" / "atlas.db"
ORDER_SNAPSHOT = DASHBOARD_ROOT / "snapshot" / "dashboard_snapshot.csv"
LARK_SNAPSHOT = DASHBOARD_ROOT / "snapshot" / "lark"
ADS_SNAPSHOT = DASHBOARD_ROOT / "snapshot" / "ads"
PUBLISHED_LARK = DASHBOARD_ROOT / "snapshot" / "published_lark_snapshot.enc"
FBM_TARGET_SNAPSHOT = DASHBOARD_ROOT / "snapshot" / "fbm_target.csv"


def order_snapshot_months(path: Path) -> list[str]:
    return _snapshot_store.snapshot_months(path)


def capture_order_snapshot(path: Path) -> dict[Path, bytes | None]:
    return _snapshot_store.capture_snapshot(path)


def restore_order_snapshot(backup: dict[Path, bytes | None]) -> None:
    _snapshot_store.restore_snapshot(backup)


def save_upload(upload, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(upload.getvalue())
    return path


def validate_order_window(path: Path, store: str, month: str, as_of: date) -> dict:
    rows = prepare_order_rows(path, store, "mtd")
    if rows.empty:
        return {
            "rows": 0,
            "date_min": None,
            "date_max": None,
            "status": "no-orders",
        }
    start = f"{month}-01"
    end = as_of.isoformat()
    minimum = str(rows["purchase_date_pacific"].min())
    maximum = str(rows["purchase_date_pacific"].max())
    if minimum < start or maximum > end:
        raise ValueError(
            f"Order report {store} có Purchase Date {minimum}–{maximum}, "
            f"nằm ngoài kỳ MTD {start}–{end}."
        )
    return {
        "rows": len(rows),
        "date_min": minimum,
        "date_max": maximum,
        "status": "valid",
    }


def run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=DASHBOARD_ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def refresh_lark_for_update() -> tuple[dict, str, bool]:
    secret_names = {
        "app_id": "LARK_APP_ID",
        "app_secret": "LARK_APP_SECRET",
        "base_token": "LARK_BASE_TOKEN",
        "total_asin_table_id": "LARK_TOTAL_ASIN_TABLE_ID",
        "mrnd_idea_table_id": "LARK_MRND_IDEA_TABLE_ID",
        "cliparts_table_id": "LARK_CLIPARTS_TABLE_ID",
    }
    values = {
        field: str(st.secrets.get(secret_name, "")).strip()
        for field, secret_name in secret_names.items()
    }
    missing = [secret_names[field] for field, value in values.items() if not value]
    existing = load_lark_snapshot(LARK_SNAPSHOT)
    if missing:
        if existing is None:
            raise ValueError("Thiếu Streamlit Secrets: " + ", ".join(missing))
        return existing, "Không refresh được Lark vì thiếu secrets; đang dùng snapshot cũ.", False
    try:
        live = fetch_lark_frames(LarkConfig(**values))
        save_lark_snapshot(LARK_SNAPSHOT, live)
        counts = live["record_counts"]
        status = (
            f"Lark live: TOTAL ASIN {counts['TOTAL ASIN']:,} · "
            f"MRND IDEA {counts['MRND IDEA']:,} · CLIPARTS {counts['CLIPARTS']:,}"
        )
        return live, status, True
    except Exception as exc:
        if existing is None:
            raise
        return existing, f"Refresh Lark lỗi ({exc}); đang dùng snapshot cũ.", False


st.set_page_config(page_title="Atlas Local Update Tool", page_icon="🟧", layout="wide")
st.title("Atlas · Local Update Tool")
st.caption(
    "Nạp report month-to-date trên PC → kiểm tra → sinh snapshot → publish GitHub/Streamlit. "
    "Raw report chỉ lưu tại ổ D và không được đưa lên Git."
)
try:
    publish_keys = tuple(
        key for name in ("DASHBOARD_DATA_KEY", "PUBLISHED_SNAPSHOT_KEY")
        if (key := str(st.secrets.get(name, "")).strip())
    )
except Exception:
    publish_keys = ()
shared_publish_key = publish_keys[0] if publish_keys else ""
if not shared_publish_key:
    st.warning(
        "Máy này chưa có DASHBOARD_DATA_KEY dùng chung. Hãy copy đúng key từ PC "
        "hoặc Streamlit Cloud vào .streamlit/secrets.toml; không tạo key mới vì sẽ "
        "không giải mã được snapshot Ads/Lark hiện tại."
    )

today = date.today()
left, right = st.columns(2)
as_of = left.date_input("Ngày dữ liệu đến hết", value=today, max_value=today)
month = right.text_input("Tháng báo cáo", value=as_of.strftime("%Y-%m"))
if not as_of.isoformat().startswith(month + "-"):
    st.error("Ngày dữ liệu phải nằm trong tháng báo cáo.")
    st.stop()

st.markdown("### Order Report · từ ngày 01 đến ngày input")
order_cols = st.columns(2)
wr_order = order_cols[0].file_uploader(
    "Wrappiness Order", type=["txt", "tsv", "csv"], key="wr_order"
)
paw_order = order_cols[1].file_uploader(
    "Pawsionate Order", type=["txt", "tsv", "csv"], key="paw_order"
)

st.markdown("### FBM Revenue Target · chỉ upload khi thay đổi")
st.caption(
    "Chỉ đọc sheet `Revenue Forecast Q1&2 - 2026`: Date, DAILY REV 2025 và "
    "FORECAST 2026 theo từng ngày. Target áp dụng cho All Stores · FBM."
)
fbm_target_upload = st.file_uploader(
    "Revenue Forecast", type=["xlsx"], key="fbm_target"
)
if fbm_target_upload is None:
    if FBM_TARGET_SNAPSHOT.exists():
        st.info("Không upload target mới: dashboard tiếp tục dùng target đã lưu gần nhất.")
    else:
        st.warning("Chưa có target đã lưu. Hãy upload file forecast để bật so sánh Actual vs Target.")

include_ads = st.checkbox(
    "Import 6 Ads report cuối tháng",
    value=False,
    help="Để tắt khi cập nhật Order MTD hằng ngày. Chỉ bật sau khi đã tải đủ SP/SB/SD của cả hai store.",
)
wr_sp = wr_sb = wr_sd = paw_sp = paw_sb = paw_sd = None
if include_ads:
    st.markdown("### Ads Report cuối tháng · từ ngày 01 đến ngày cuối tháng")
    st.caption("Wrappiness · đủ SP, SB và SD")
    wr_ads_cols = st.columns(3)
    wr_sp = wr_ads_cols[0].file_uploader("Wrappiness SP", type=["xlsx", "csv"], key="wr_sp")
    wr_sb = wr_ads_cols[1].file_uploader("Wrappiness SB", type=["xlsx"], key="wr_sb")
    wr_sd = wr_ads_cols[2].file_uploader("Wrappiness SD", type=["xlsx"], key="wr_sd")
    st.caption("Pawsionate · đủ SP, SB và SD")
    paw_ads_cols = st.columns(3)
    paw_sp = paw_ads_cols[0].file_uploader("Pawsionate SP", type=["xlsx", "csv"], key="paw_sp")
    paw_sb = paw_ads_cols[1].file_uploader("Pawsionate SB", type=["xlsx"], key="paw_sb")
    paw_sd = paw_ads_cols[2].file_uploader("Pawsionate SD", type=["xlsx"], key="paw_sd")
else:
    st.info("Chế độ hằng ngày: chỉ cập nhật 2 Order MTD; Ads snapshot hiện tại được giữ nguyên.")

current_local_ads = load_ads_snapshot(ADS_SNAPSHOT)
if current_local_ads is not None:
    current_ads_imports = [
        item
        for item in current_local_ads.get("imports", [])
        if item.get("month") == month
    ]
    if current_ads_imports:
        period_ends = [item.get("period_end", "") for item in current_ads_imports]
        period_ends = [value for value in period_ends if value]
        period_label = (
            pd.Timestamp(max(period_ends)).strftime("%d/%m/%Y")
            if period_ends
            else "không rõ ngày"
        )
        st.markdown("### Ads snapshot hiện tại · FBM / FBA")
        st.caption(
            f"Dữ liệu tháng {month}, cập nhật đến hết {period_label}. "
            "FBA chỉ dùng để đối soát và không tính vào Team KPI FBM."
        )
        fulfillment_preview = ads_fulfillment_summary(
            current_local_ads, month, "All Stores"
        )
        fba_owner_preview = ads_fba_employee_summary(
            current_local_ads, month, "All Stores"
        )
        preview_left, preview_right = st.columns(2)
        preview_left.markdown("**Tổng theo fulfillment**")
        preview_left.dataframe(
            fulfillment_preview,
            hide_index=True,
            width="stretch",
            column_config={
                "Ads_Spend": st.column_config.NumberColumn(format="$%.2f"),
                "Ads_Sales": st.column_config.NumberColumn(format="$%.2f"),
                "Ads_Orders": st.column_config.NumberColumn(format="%d"),
                "ACOS": st.column_config.NumberColumn(format="%.1%%"),
            },
        )
        preview_right.markdown("**FBA theo nhân sự**")
        preview_right.dataframe(
            fba_owner_preview,
            hide_index=True,
            width="stretch",
            column_config={
                "ASINs": st.column_config.NumberColumn(format="%d"),
                "Ads_Spend": st.column_config.NumberColumn(format="$%.2f"),
                "Ads_Sales": st.column_config.NumberColumn(format="$%.2f"),
                "Ads_Orders": st.column_config.NumberColumn(format="%d"),
                "ACOS": st.column_config.NumberColumn(format="%.1%%"),
            },
        )

required_uploads = {
    "Wrappiness Order": wr_order,
    "Pawsionate Order": paw_order,
}
if include_ads:
    required_uploads.update(
        {
            "Wrappiness SP": wr_sp,
            "Wrappiness SB": wr_sb,
            "Wrappiness SD": wr_sd,
            "Pawsionate SP": paw_sp,
            "Pawsionate SB": paw_sb,
            "Pawsionate SD": paw_sd,
        }
    )

if st.button("1 · Kiểm tra và sinh dashboard", type="primary", use_container_width=True):
    st.session_state.pop("last_build", None)
    missing = [name for name, upload in required_uploads.items() if upload is None]
    if missing:
        st.error("Còn thiếu: " + ", ".join(missing))
    else:
        try:
            order_snapshot_backup = capture_order_snapshot(ORDER_SNAPSHOT)
            order_months_before = order_snapshot_months(ORDER_SNAPSHOT)
            raw_root = ATLAS_ROOT / "daily-reports" / month / as_of.isoformat()
            files = {
                "wr_order": save_upload(
                    wr_order,
                    raw_root / "Wrappiness" / "Order" / f"wrappiness-orders-mtd{Path(wr_order.name).suffix}",
                ),
                "paw_order": save_upload(
                    paw_order,
                    raw_root / "Pawsionate" / "Order" / f"pawsionate-orders-mtd{Path(paw_order.name).suffix}",
                ),
            }
            if include_ads:
                files.update(
                    {
                        "wr_sp": save_upload(wr_sp, raw_root / "Wrappiness" / "Ads" / f"wrappiness-sp-mtd{Path(wr_sp.name).suffix}"),
                        "wr_sb": save_upload(wr_sb, raw_root / "Wrappiness" / "Ads" / f"wrappiness-sb-mtd{Path(wr_sb.name).suffix}"),
                        "wr_sd": save_upload(wr_sd, raw_root / "Wrappiness" / "Ads" / f"wrappiness-sd-mtd{Path(wr_sd.name).suffix}"),
                        "paw_sp": save_upload(paw_sp, raw_root / "Pawsionate" / "Ads" / f"pawsionate-sp-mtd{Path(paw_sp.name).suffix}"),
                        "paw_sb": save_upload(paw_sb, raw_root / "Pawsionate" / "Ads" / f"pawsionate-sb-mtd{Path(paw_sb.name).suffix}"),
                        "paw_sd": save_upload(paw_sd, raw_root / "Pawsionate" / "Ads" / f"pawsionate-sd-mtd{Path(paw_sd.name).suffix}"),
                    }
                )

            target_updated = fbm_target_upload is not None
            target_rows = 0
            target_july = None
            if target_updated:
                target_file = save_upload(
                    fbm_target_upload,
                    raw_root / "Targets" / "fbm-revenue-forecast.xlsx",
                )
                target_frame = read_fbm_target_workbook(target_file)
                save_fbm_target_snapshot(
                    FBM_TARGET_SNAPSHOT,
                    target_frame,
                    source_name=fbm_target_upload.name,
                )
                target_rows = len(target_frame)
                target_july = target_for_month(target_frame, "2026-07")

            order_checks = {
                "Wrappiness": validate_order_window(files["wr_order"], "Wrappiness", month, as_of),
                "Pawsionate": validate_order_window(files["paw_order"], "Pawsionate", month, as_of),
            }
            with st.spinner("Đang refresh snapshot Lark trước khi sinh KPI…"):
                lark, lark_status, lark_refreshed = refresh_lark_for_update()
            ads_spend = ads_sales = None
            if include_ads:
                wr_reports = [
                    read_ads_workbook(files["wr_sp"], "SP"),
                    read_ads_workbook(files["wr_sb"], "SB"),
                    read_ads_workbook(files["wr_sd"], "SD"),
                ]
                paw_reports = [
                    read_ads_workbook(files["paw_sp"], "SP"),
                    read_ads_workbook(files["paw_sb"], "SB"),
                    read_ads_workbook(files["paw_sd"], "SD"),
                ]
                wr_summary, wr_diagnostics = build_ads_employee_summary_from_reports(
                    wr_reports, lark["total"]
                )
                paw_summary, paw_diagnostics = build_ads_employee_summary_from_reports(
                    paw_reports, lark["total"]
                )

            order_results = [
                ingest_order_report(
                    DATABASE, files["wr_order"], "Wrappiness", "mtd", as_of_date=as_of.isoformat()
                ),
                ingest_order_report(
                    DATABASE, files["paw_order"], "Pawsionate", "mtd", as_of_date=as_of.isoformat()
                ),
            ]
            order_snapshot_result = export_snapshot(
                DATABASE,
                ORDER_SNAPSHOT,
                period_start=f"{month}-01",
                period_end=as_of.isoformat(),
                as_of_date=as_of.isoformat(),
            )
            order_months_after = order_snapshot_months(ORDER_SNAPSHOT)
            missing_order_months = _snapshot_store.missing_snapshot_months(
                order_months_before, order_months_after
            )
            if missing_order_months:
                restore_order_snapshot(order_snapshot_backup)
                raise ValueError(
                    "Đã chặn build vì snapshot làm mất tháng lịch sử: "
                    + ", ".join(missing_order_months)
                    + ". Snapshot trước build đã được phục hồi."
                )
            if include_ads:
                common_metadata = {
                    "month": month,
                    "report_scope": "monthly-final",
                    "period_start": f"{month}-01",
                    "period_end": as_of.isoformat(),
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                }
                for store_name, summary, diagnostics in (
                    ("Wrappiness", wr_summary, wr_diagnostics),
                    ("Pawsionate", paw_summary, paw_diagnostics),
                ):
                    upsert_ads_snapshot(
                        ADS_SNAPSHOT,
                        summary,
                        {**common_metadata, "store": store_name, "mapping_mode": "complete-sp-sb-sd", "diagnostics": diagnostics},
                    )
                ads_spend = round(float(wr_summary["Ads_Spend"].sum() + paw_summary["Ads_Spend"].sum()), 2)
                ads_sales = round(float(wr_summary["Ads_Sales"].sum() + paw_summary["Ads_Sales"].sum()), 2)
            st.session_state["last_build"] = {
                "month": month,
                "as_of": as_of.isoformat(),
                "raw_root": str(raw_root),
                "order_checks": order_checks,
                "order_results": order_results,
                "order_snapshot": order_snapshot_result,
                "required_order_months": sorted(
                    set(order_months_before).union(order_months_after)
                ),
                "lark_status": lark_status,
                "lark_refreshed": lark_refreshed,
                "ads_updated": include_ads,
                "ads_spend": ads_spend,
                "ads_sales": ads_sales,
                "target_updated": target_updated,
                "target_rows": target_rows,
                "target_july": target_july,
            }
            st.success("Đã kiểm tra và sinh snapshot dashboard thành công.")
            if lark_refreshed:
                st.success(lark_status)
            else:
                st.warning(lark_status)
            zero_order_stores = [
                store for store, check in order_checks.items() if check["rows"] == 0
            ]
            if zero_order_stores:
                st.warning(
                    "Đã chấp nhận report 0 order và xóa dữ liệu MTD cũ: "
                    + ", ".join(zero_order_stores)
                )
        except Exception as exc:
            st.exception(exc)

if "last_build" in st.session_state:
    build = st.session_state["last_build"]
    st.markdown("### Kết quả gần nhất")
    metrics = st.columns(4)
    metrics[0].metric("Order snapshot rows", f"{build['order_snapshot']['rows']:,}")
    metrics[1].metric("Order revenue", f"${build['order_snapshot']['revenue']:,.2f}")
    metrics[2].metric("Ads spend", f"${build['ads_spend']:,.2f}" if build["ads_updated"] else "Không cập nhật")
    metrics[3].metric("Ads sales", f"${build['ads_sales']:,.2f}" if build["ads_updated"] else "Không cập nhật")
    if build.get("target_updated"):
        target_label = (
            f" · Target 07/2026: ${build['target_july']:,.0f}"
            if build.get("target_july") is not None
            else ""
        )
        st.success(
            f"Đã lưu {build['target_rows']} dòng target ngày từ sheet Revenue Forecast Q1&2 - 2026"
            + target_label
        )
    elif FBM_TARGET_SNAPSHOT.exists():
        st.caption("FBM target: giữ nguyên snapshot đã lưu gần nhất.")
    order_status = ", ".join(
        f"{store}: {check['rows']:,} dòng"
        + (" (0 order hợp lệ)" if check["rows"] == 0 else "")
        for store, check in build["order_checks"].items()
    )
    st.caption(f"Order reports · {order_status}")
    st.caption(build.get("lark_status", ""))
    st.caption(f"Raw reports: {build['raw_root']}")

    st.markdown("### Publish lên Streamlit")
    if build["ads_updated"]:
        st.warning(
            "Repository GitHub là public. Ads và Lark snapshot sẽ được mã hóa trước khi "
            "commit; không publish raw report, database hoặc dữ liệu plaintext."
        )
        publish_label = "2 · Mã hóa Ads + Lark, kiểm thử và push"
    else:
        target_note = " và FBM target" if build.get("target_updated") else ""
        st.info(
            f"Lần cập nhật này publish Order + Lark snapshot{target_note}; "
            "Ads snapshot không thay đổi."
        )
        publish_label = f"2 · Mã hóa Lark, kiểm thử và push Order{target_note}"
    if st.button(
        publish_label,
        use_container_width=True,
        disabled=not shared_publish_key,
        help=(
            None
            if shared_publish_key
            else "Cần DASHBOARD_DATA_KEY giống Streamlit Cloud để mã hóa snapshot."
        ),
    ):
        try:
            period_merge = prepare_order_snapshot_period_publish(
                DASHBOARD_ROOT,
                {build["month"]},
            )
            current_order_months = order_snapshot_months(ORDER_SNAPSHOT)
            missing_order_months = _snapshot_store.missing_snapshot_months(
                build.get("required_order_months", []), current_order_months
            )
            if missing_order_months:
                raise ValueError(
                    "Đã chặn publish vì snapshot đang thiếu tháng lịch sử: "
                    + ", ".join(missing_order_months)
                )
            publish_key = shared_publish_key
            save_encrypted_lark_snapshot(LARK_SNAPSHOT, PUBLISHED_LARK, publish_key)
            refresh_ads = None
            if build["ads_updated"]:
                incoming_ads = load_ads_snapshot(ADS_SNAPSHOT)
                if incoming_ads is None:
                    raise ValueError("Không tìm thấy Ads snapshot local để publish.")
                refresh_ads = partial(
                    prepare_ads_snapshot_period_publish,
                    DASHBOARD_ROOT,
                    incoming_ads,
                    {build["month"]},
                    publish_keys,
                )
                refresh_ads("origin/main")
            tests = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
                cwd=DASHBOARD_ROOT,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            run_git("diff", "--check")
            publish_files = [
                "snapshot/dashboard_snapshot.csv",
                "snapshot/dashboard_snapshot.metadata.json",
                "snapshot/published_lark_snapshot.enc",
            ]
            if build["ads_updated"]:
                publish_files.append("snapshot/published_ads_snapshot.enc")
            if build.get("target_updated"):
                publish_files.extend(
                    [
                        "snapshot/fbm_target.csv",
                        "snapshot/fbm_target.metadata.json",
                    ]
                )
            run_git("add", *publish_files)
            staged = run_git("diff", "--cached", "--name-only").stdout.strip()
            if not staged:
                st.info("Snapshot không thay đổi; không cần push.")
            else:
                run_git("commit", "-m", f"Update live dashboard through {build['as_of']}")
                push_with_remote_sync(DASHBOARD_ROOT, publish_files, refresh_ads=refresh_ads)
                commit = run_git("rev-parse", "--short", "HEAD").stdout.strip()
                st.success(f"Đã push commit {commit}. Streamlit sẽ tự redeploy từ main.")
                st.caption(
                    f"Giữ nguyên {period_merge['remote_rows_preserved']:,} dòng remote ngoài "
                    f"tháng {build['month']}; thay {period_merge['local_rows_replaced']:,} dòng "
                    "của đúng tháng đang cập nhật."
                )
                st.caption(tests.stderr.strip() or tests.stdout.strip())
        except subprocess.CalledProcessError as exc:
            st.error(exc.stderr or exc.stdout or str(exc))
        except Exception as exc:
            st.exception(exc)
