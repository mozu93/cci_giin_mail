import csv
from datetime import date

import pytest
from PyQt6.QtWidgets import QMessageBox

from app.database.models import AttendanceRecord, ReceptionLog
from app.services.meeting_service import (
    create_meeting, export_csv, get_attendance_data, upsert_attendance,
    update_actual_status,
)
from app.services.member_service import create_member
from app.services.reception_import_service import (
    apply_reception_import, load_reception_csv, load_reception_undo,
    plan_reception_import, undo_reception_import,
)


@pytest.fixture(autouse=True)
def _isolated_appdata(monkeypatch, tmp_path):
    """取り消し用の控えを、実際のAPPDATAに書かない。"""
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


def _write(path, rows, encoding="utf-8-sig"):
    with open(path, "w", newline="", encoding=encoding) as stream:
        writer = csv.writer(stream)
        writer.writerow(["会議名", "総会"])
        writer.writerow(["会員番号", "ステータス", "氏名", "代理役職名", "代理氏名"])
        writer.writerows(rows)


def _by_number(session, meeting_id):
    return {d["member_number"]: d for d in get_attendance_data(session, meeting_id)}


def test_exported_csv_is_reflected_to_reception(db_session, tmp_path):
    proxy = create_member(db_session, "001", "甲社", "甲")
    pending = create_member(db_session, "002", "乙社", "乙")
    meeting = create_meeting(db_session, "総会", date.today())
    upsert_attendance(db_session, meeting.id, proxy.id, "代理", "部長", "代理者")
    path = tmp_path / "out.csv"
    export_csv(db_session, meeting.id, str(path))
    update_actual_status(db_session, meeting.id, pending.id, "出席")

    plan = plan_reception_import(db_session, meeting.id, load_reception_csv(str(path)))
    assert plan.skipped == 1
    assert apply_reception_import(db_session, meeting.id, plan.changes, "担当") == 1

    data = _by_number(db_session, meeting.id)
    assert data["001"]["actual_status"] == "代理"
    assert data["001"]["status"] == "代理"
    assert data["001"]["proxy_name"] == "代理者"
    # 未回答の行は、入力済みの当日受付を消さない
    assert data["002"]["actual_status"] == "出席"
    assert db_session.query(ReceptionLog).count() == 1


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp932"])
def test_plan_matches_numbers_and_reports_problems(db_session, tmp_path, encoding):
    create_member(db_session, "007", "甲社", "甲")
    create_member(db_session, "008", "乙社", "乙")
    create_member(db_session, "009", "丙社", "丙")
    meeting = create_meeting(db_session, "総会", date.today())
    path = tmp_path / "in.csv"
    _write(path, [
        ["7", "代理", "甲", "課長", "花子"],
        ["008", "出席", "乙", "", ""],
        ["008", "欠席", "乙", "", ""],
        ["009", "出張", "丙", "", ""],
        ["999", "出席", "不明", "", ""],
    ], encoding)

    source = load_reception_csv(str(path))
    plan = plan_reception_import(db_session, meeting.id, source)

    assert source.meeting_name == "総会"
    assert [(c.number, c.new_status, c.proxy_name) for c in plan.changes] == [
        ("007", "代理", "花子")]
    assert plan.not_found == ["999 不明"]
    assert len(plan.problems) == 2
    assert db_session.query(AttendanceRecord).count() == 0


def test_file_without_required_columns_is_rejected(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("氏名\n甲\n", encoding="utf-8")
    with pytest.raises(ValueError, match="会員番号"):
        load_reception_csv(str(path))


@pytest.mark.parametrize("answer, expected", [
    (QMessageBox.StandardButton.Yes, "出席"),
    (QMessageBox.StandardButton.No, ""),
])
def test_widget_imports_only_after_confirmation(
        qtbot, db_session, tmp_path, monkeypatch, answer, expected):
    from app.ui.meeting_widgets import reception_widget as module

    create_member(db_session, "001", "甲社", "甲")
    meeting = create_meeting(db_session, "総会", date.today())
    path = tmp_path / "in.csv"
    _write(path, [["001", "出席", "甲", "", ""]])
    monkeypatch.setattr(module, "get_session", lambda: db_session)
    monkeypatch.setattr(
        module.QFileDialog, "getOpenFileName", lambda *a: (str(path), ""))
    monkeypatch.setattr(module.QMessageBox, "exec", lambda self: answer)
    monkeypatch.setattr(module.QMessageBox, "information", lambda *a: None)
    warnings = []
    monkeypatch.setattr(module.QMessageBox, "warning", lambda *a: warnings.append(a))
    widget = module.ReceptionWidget()
    qtbot.addWidget(widget)
    widget.load(meeting.id)

    widget._import_reception_csv()

    assert warnings == []
    assert _by_number(db_session, meeting.id)["001"]["actual_status"] == expected


def test_undo_restores_previous_values_but_keeps_later_changes(db_session, tmp_path):
    first = create_member(db_session, "001", "甲社", "甲")
    second = create_member(db_session, "002", "乙社", "乙")
    meeting = create_meeting(db_session, "総会", date.today())
    upsert_attendance(db_session, meeting.id, first.id, "代理", "旧役職", "旧代理")
    update_actual_status(db_session, meeting.id, first.id, "欠席")
    path = tmp_path / "in.csv"
    _write(path, [["001", "代理", "甲", "新役職", "新代理"],
                  ["002", "出席", "乙", "", ""]])
    plan = plan_reception_import(db_session, meeting.id, load_reception_csv(str(path)))
    apply_reception_import(db_session, meeting.id, plan.changes, "担当")
    update_actual_status(db_session, meeting.id, second.id, "欠席")

    assert undo_reception_import(db_session, meeting.id, "担当") == (1, 1)

    data = _by_number(db_session, meeting.id)
    assert data["001"]["actual_status"] == "欠席"
    assert data["001"]["proxy_title"] == "旧役職"
    assert data["001"]["proxy_name"] == "旧代理"
    assert data["002"]["actual_status"] == "欠席"
    assert load_reception_undo(db_session, meeting.id) is None
    with pytest.raises(ValueError):
        undo_reception_import(db_session, meeting.id)


def test_widget_undo_button(qtbot, db_session, tmp_path, monkeypatch):
    from app.ui.meeting_widgets import reception_widget as module

    create_member(db_session, "001", "甲社", "甲")
    meeting = create_meeting(db_session, "総会", date.today())
    path = tmp_path / "in.csv"
    _write(path, [["001", "出席", "甲", "", ""]])
    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(module, "get_session", lambda: db_session)
    monkeypatch.setattr(
        module.QFileDialog, "getOpenFileName", lambda *a: (str(path), ""))
    monkeypatch.setattr(module.QMessageBox, "exec", lambda self: yes)
    monkeypatch.setattr(module.QMessageBox, "question", lambda *a: yes)
    monkeypatch.setattr(module.QMessageBox, "information", lambda *a: None)
    widget = module.ReceptionWidget()
    qtbot.addWidget(widget)
    widget.load(meeting.id)
    assert not widget._btn_undo_import.isEnabled()

    widget._import_reception_csv()
    assert widget._btn_undo_import.isEnabled()
    widget._undo_reception_import()

    assert _by_number(db_session, meeting.id)["001"]["actual_status"] == ""
    assert not widget._btn_undo_import.isEnabled()
