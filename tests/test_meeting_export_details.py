import csv
from datetime import date, timedelta

import openpyxl
import pytest

from app.services.committee_service import create_committee
from app.services.member_service import create_member
from app.services.meeting_service import (
    KIND_EVENT, create_meeting, export_csv, export_xlsx, export_reception_xlsx,
    set_event_attendance, update_actual_status, upsert_attendance,
)
from app.services.position_service import create_position


@pytest.mark.parametrize("exporter", [export_csv, export_xlsx, export_reception_xlsx])
@pytest.mark.parametrize("meeting_type", ["会議", "委員会", "イベント"])
def test_exports_include_separate_organization_and_proxy_details(
        db_session, tmp_path, exporter, meeting_type):
    position = create_position(db_session, "常議員", 1)
    committee = create_committee(db_session, "総務委員会", 1)
    member = create_member(
        db_session, "0000123", "テスト商事", "本人 太郎", title="代表取締役社長",
        organization_kana="ﾃｽﾄｼｮｳｼﾞ", position_id=position.id,
        committee_id=committee.id, committee_role="委員長")
    kwargs = {}
    if meeting_type == "委員会":
        kwargs["target_committee_ids"] = [committee.id]
    elif meeting_type == "イベント":
        kwargs["kind"] = KIND_EVENT
    meeting = create_meeting(db_session, "出力確認", date.today() + timedelta(days=1), **kwargs)
    if meeting_type == "イベント":
        set_event_attendance(db_session, meeting.id, member.id, True)
        proxy_title, proxy_name, status, actual_status = "", "", "出席", "出席"
    else:
        upsert_attendance(db_session, meeting.id, member.id, "代理", "営業部長", "代理 花子")
        update_actual_status(db_session, meeting.id, member.id, "欠席")
        proxy_title, proxy_name, status, actual_status = "営業部長", "代理 花子", "代理", "欠席"
    path = tmp_path / ("output.csv" if exporter == export_csv else "output.xlsx")
    exporter(db_session, meeting.id, str(path))
    expected = ["会員番号", "ステータス", "会議所役職", "事業所名", "事業所名フリガナ",
                "役職名", "氏名", "代理役職名", "代理氏名"]
    if meeting_type == "委員会":
        expected.insert(3, "委員会役職")
    if exporter == export_csv:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            next(stream)  # 会議名の行
            reader = csv.DictReader(stream)
            records = list(reader)
        assert reader.fieldnames == expected
        record = records[0]
        assert record["ステータス"] == status
    else:
        workbook = openpyxl.load_workbook(path)
        sheet = workbook["データ一覧"]
        headers = [cell.value for cell in sheet[1]]
        assert headers == [
            "事前出欠" if label == "ステータス" else label for label in expected
        ] + ["当日受付"]
        records = [dict(zip(headers, values)) for values in sheet.iter_rows(min_row=2, values_only=True)]
        record = records[0]
        assert record["事前出欠"] == status
        assert record["当日受付"] == actual_status
        assert workbook.active.title == ("当日受付" if exporter == export_reception_xlsx else "出欠一覧")
        assert sheet.freeze_panes == "A2"
        assert sheet.auto_filter.ref.endswith("2")
        workbook.close()
    assert len(records) == 1
    assert record["会員番号"] == "0000123"
    assert record["事業所名"] == "テスト商事"
    assert record["事業所名フリガナ"] == "ﾃｽﾄｼｮｳｼﾞ"
    assert record["会議所役職"] == "常議員"
    assert record["役職名"] == "代表取締役社長"
    assert record["氏名"] == "本人 太郎"
    assert (record["代理役職名"] or "") == proxy_title
    assert (record["代理氏名"] or "") == proxy_name
    if meeting_type == "委員会":
        assert record["委員会役職"] == "委員長"


@pytest.mark.parametrize("exporter", [export_xlsx, export_reception_xlsx])
def test_excel_data_sheet_contains_headers_when_no_members(db_session, tmp_path, exporter):
    meeting = create_meeting(db_session, "空の会議", date.today())
    path = tmp_path / "empty.xlsx"
    exporter(db_session, meeting.id, str(path))
    workbook = openpyxl.load_workbook(path)
    sheet = workbook["データ一覧"]
    assert sheet.max_row == 1
    assert "事業所名フリガナ" in [cell.value for cell in sheet[1]]
    assert "代理役職名" in [cell.value for cell in sheet[1]]
    assert "代理氏名" in [cell.value for cell in sheet[1]]
    workbook.close()
