import csv
import io
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QPushButton, QMessageBox

from app.services.member_comparison_service import (
    MATCHED, DIFFERENT, APP_ONLY, CSV_ONLY, UNCERTAIN,
    load_comparison_csv, compare_members, export_comparison_csv, apply_comparison_updates,
)
from app.services.member_service import create_member, get_members
from app.services.position_service import create_position


HEADERS = ["事業所コード", "組立事業所名", "事業所内役職名", "個人名", "組織団体内役職名"]


def _csv(tmp_path, rows, encoding="cp932", headers=None):
    path = tmp_path / "議員一覧.Csv"
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(HEADERS if headers is None else headers)
    writer.writerows(rows)
    path.write_bytes(stream.getvalue().encode(encoding))
    return path


@pytest.mark.parametrize("encoding", ["cp932", "utf-8-sig"])
def test_system_columns_compare_width_spaces_zero_padding_without_changes(
        db_session, tmp_path, encoding):
    position = create_position(db_session, "常議員", 1)
    member = create_member(db_session, "3", "テスト㈱", "山田 太郎",
                           title="代表取締役 社長", position_id=position.id)
    path = _csv(tmp_path, [["0000003", "テスト（株）", "代表取締役社長", "山田　太郎", "常議員"]], encoding)
    original = path.read_bytes()
    result = compare_members(load_comparison_csv(str(path)), get_members(db_session))
    assert result.is_match
    assert result.counts[MATCHED] == 1
    assert path.read_bytes() == original
    db_session.refresh(member)
    assert member.organization_name == "テスト㈱" and member.name == "山田 太郎"
    assert member.history == []


def test_differences_and_missing_members_are_listed_both_directions(db_session, tmp_path):
    create_member(db_session, "1", "旧商事", "山田太郎", title="社長")
    create_member(db_session, "2", "アプリのみ商事", "鈴木花子")
    create_member(db_session, "4", "退任商事", "退任太郎", is_active=False)
    path = _csv(tmp_path, [["1", "新商事", "会長", "山田次郎", ""],
                           ["3", "CSV商事", "社長", "佐藤一郎", ""],
                           ["4", "退任商事", "", "退任太郎", ""]])
    result = compare_members(load_comparison_csv(str(path)), get_members(db_session, active_only=False))
    assert result.app_count == 2 and result.source_count == 3
    assert result.counts == {MATCHED: 0, DIFFERENT: 1, CSV_ONLY: 2, APP_ONLY: 1, UNCERTAIN: 0}
    changed = next(row for row in result.rows if row.status == DIFFERENT)
    assert changed.differences == ("organization_name", "title", "name")
    assert changed.app["title"] == "社長" and changed.source["title"] == "会長"
    assert not result.is_match


def test_chamber_position_is_separate_from_company_title(db_session, tmp_path):
    position = create_position(db_session, "議員", 1)
    create_member(db_session, "1", "会社", "山田太郎", title="社長", position_id=position.id)
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, [
        ["1", "会社", "社長", "山田太郎", "常議員"]]))), get_members(db_session))
    assert result.rows[0].differences == ("position_name",)


def test_duplicate_and_missing_numbers_never_pick_arbitrary_person(db_session, tmp_path):
    create_member(db_session, "1", "会社", "一郎")
    create_member(db_session, "01", "会社", "二郎")
    create_member(db_session, "2", "会社", "三郎")
    path = _csv(tmp_path, [["1", "会社", "", "一郎", ""],
                           ["2", "会社", "", "三郎", ""],
                           ["0002", "会社", "", "四郎", ""],
                           ["", "会社", "", "五郎", ""]])
    result = compare_members(load_comparison_csv(str(path)), get_members(db_session))
    assert result.counts[UNCERTAIN] == 3
    assert not result.is_match
    assert next(row for row in result.rows if row.number == "2").lines == (3, 4)


def test_empty_required_values_are_not_reported_as_match(db_session, tmp_path):
    create_member(db_session, "1", "", "")
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, [["1", "", "", "", ""]]))),
                             get_members(db_session))
    assert result.rows[0].status == UNCERTAIN


def test_standard_headers_and_optional_position_column(db_session, tmp_path):
    create_member(db_session, "12", "株式会社テスト", "山田太郎")
    path = _csv(tmp_path, [['="0000012"', "（株）テスト", "", "山田太郎"]],
                headers=["会員番号", "事業所名", "役職名", "氏名"])
    result = compare_members(load_comparison_csv(str(path)), get_members(db_session))
    # 法人格の展開・位置変更は自動で同一視しない。
    assert result.rows[0].differences == ("organization_name",)
    assert result.fields == ("organization_name", "title", "name")


@pytest.mark.parametrize("contents,message", [
    ("", "空"),
    ("会員番号,事業所名,氏名\n1,会社,名前", "必要な列"),
    ("事業所コード,組立事業所名,事業所内役職名,個人名\n", "議員データがありません"),
    ("事業所コード,組立事業所名,事業所内役職名,個人名\n1,会社", "列数"),
    ("事業所コード,会員番号,組立事業所名,事業所内役職名,個人名\n1,1,会社,社長,名前", "複数"),
])
def test_invalid_csv_is_rejected(tmp_path, contents, message):
    path = tmp_path / "invalid.csv"
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_comparison_csv(str(path))


def test_export_includes_both_values_and_keeps_formulas_as_text(db_session, tmp_path):
    create_member(db_session, "1", "会社", "名前", title="社長")
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, [
        ["1", "=1+2", "会長", "名前", ""]]))), get_members(db_session))
    report = tmp_path / "report.csv"
    export_comparison_csv(result, str(report))
    with report.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["事業所名（アプリ）"] == "会社"
    assert rows[0]["事業所名（TOAS）"] == "'=1+2"
    assert rows[0]["役職名（TOAS）"] == "会長"


def test_dialog_shows_differences_and_resets_old_results_after_error(
        qtbot, monkeypatch, db_sessionmaker, tmp_path):
    from app.ui.dialogs.member_comparison_dialog import MemberComparisonDialog
    monkeypatch.setattr("app.ui.dialogs.member_comparison_dialog.get_session", db_sessionmaker)
    with db_sessionmaker() as session:
        create_member(session, "1", "会社", "一郎", title="社長")
        create_member(session, "2", "会社", "二郎")
    path = _csv(tmp_path, [["1", "会社", "会長", "一郎", ""], ["2", "会社", "", "二郎", ""]])
    dialog = MemberComparisonDialog()
    qtbot.addWidget(dialog)
    dialog._compare_file(str(path))
    assert dialog._table.rowCount() == 1
    assert "相違あり：1件" in dialog._summary.text()
    assert dialog._details.item(1, 1).text() == "社長"
    assert dialog._details.item(1, 2).text() == "会長"
    dialog._show_matches.setChecked(True)
    assert dialog._table.rowCount() == 2
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    dialog._compare_file(str(tmp_path / "missing.csv"))
    assert dialog._result is None and dialog._table.rowCount() == 0
    assert not dialog._export.isEnabled()


def test_member_tab_comparison_button_opens_dialog(qtbot, monkeypatch, db_sessionmaker):
    from app.ui.member_tab import MemberTab
    from app.ui.dialogs.member_comparison_dialog import MemberComparisonDialog
    monkeypatch.setattr("app.ui.member_tab.get_session", db_sessionmaker)
    opened = []
    monkeypatch.setattr(MemberComparisonDialog, "exec", lambda self: opened.append(self) or 0)
    tab = MemberTab()
    qtbot.addWidget(tab)
    button = next(button for button in tab.findChildren(QPushButton) if button.text() == "TOASデータと照合")
    button.click()
    assert len(opened) == 1
    qtbot.addWidget(opened[0])


def test_apply_selected_fields_records_history_and_preserves_other_settings(db_session, tmp_path):
    import json
    from app.database.models import EmailAddress, MemberHistory
    from app.services.committee_service import create_committee
    from app.services.member_service import set_email_addresses
    old_position = create_position(db_session, "議員", 1)
    new_position = create_position(db_session, "常議員", 2)
    committee = create_committee(db_session, "総務委員会", 1)
    first = create_member(db_session, "1", "旧会社", "旧氏名", title="社長",
                          position_id=old_position.id, committee_id=committee.id,
                          committee_role="委員長", notes="備考")
    second = create_member(db_session, "2", "別会社", "別氏名", title="社長")
    set_email_addresses(db_session, first.id, [{"address": "test@example.com"}])
    db_session.commit()
    path = _csv(tmp_path, [["1", "新会社", "会長", "新氏名", "常議員"],
                           ["2", "別会社", "会長", "別氏名", ""]])
    original = path.read_bytes()
    result = compare_members(load_comparison_csv(str(path)), get_members(db_session))
    count = apply_comparison_updates(db_session, result, [0], "担当者", "TOASの変更を反映")
    assert count == 1
    db_session.refresh(first)
    db_session.refresh(second)
    assert (first.organization_name, first.title, first.name) == ("新会社", "会長", "新氏名")
    assert first.position_id == new_position.id
    assert first.committee_id == committee.id and first.committee_role == "委員長"
    assert first.notes == "備考" and first.member_number == "1" and first.is_active
    assert db_session.query(EmailAddress).one().address == "test@example.com"
    assert second.title == "社長"
    history = db_session.query(MemberHistory).one()
    assert history.changed_by == "担当者" and history.change_reason == "TOASの変更を反映"
    assert json.loads(history.snapshot)["organization_name"] == "旧会社"
    assert path.read_bytes() == original


def test_stale_comparison_aborts_whole_batch(db_sessionmaker, tmp_path):
    from app.database.models import Member, MemberHistory
    from app.services.member_service import update_member
    with db_sessionmaker() as session:
        first = create_member(session, "1", "会社1", "名前1", title="社長")
        second = create_member(session, "2", "会社2", "名前2", title="社長")
        first_id, second_id = first.id, second.id
        path = _csv(tmp_path, [["1", "会社1", "会長", "名前1", ""],
                               ["2", "会社2", "会長", "名前2", ""]])
        result = compare_members(load_comparison_csv(str(path)), get_members(session))
    with db_sessionmaker() as other:
        update_member(other, second_id, "他の職員", "同時編集", name="変更済み氏名")
    with db_sessionmaker() as session:
        with pytest.raises(ValueError, match="照合後に変更"):
            apply_comparison_updates(session, result, [0, 1], "担当者", "反映")
        assert session.get(Member, first_id).title == "社長"
        assert session.get(Member, second_id).name == "変更済み氏名"
        assert session.query(MemberHistory).count() == 1


def test_failure_during_second_write_rolls_back_members_and_history(db_session, tmp_path, monkeypatch):
    from app.database.models import MemberHistory
    import app.services.member_service as service
    members = [create_member(db_session, str(i), f"会社{i}", f"名前{i}", title="社長") for i in (1, 2)]
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, [
        [str(i), f"会社{i}", "会長", f"名前{i}", ""] for i in (1, 2)]))), get_members(db_session))
    original_update = service.update_member
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args[1])
        if len(calls) == 2:
            raise RuntimeError("書込みエラー")
        return original_update(*args, **kwargs)

    monkeypatch.setattr(service, "update_member", fail_second)
    with pytest.raises(RuntimeError, match="書込みエラー"):
        apply_comparison_updates(db_session, result, [0, 1], "担当者", "反映")
    assert [member.title for member in members] == ["社長", "社長"]
    assert db_session.query(MemberHistory).count() == 0


def test_unknown_position_rejects_batch_without_creating_master(db_session, tmp_path):
    from app.database.models import MemberHistory, Position
    member = create_member(db_session, "1", "会社", "名前", title="社長")
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, [
        ["1", "会社", "会長", "名前", "未登録役職"]]))), get_members(db_session))
    with pytest.raises(ValueError, match="設定の役職"):
        apply_comparison_updates(db_session, result, [0], "担当者", "反映")
    assert member.title == "社長"
    assert db_session.query(MemberHistory).count() == 0
    assert db_session.query(Position).count() == 0


@pytest.mark.parametrize("rows", [
    [["1", "会社", "社長", "名前", ""]],  # 一致
    [["2", "会社", "会長", "名前", ""]],  # TOASのみ
    [["1", "会社", "会長", "名前", ""], ["1", "会社", "社長", "名前", ""]],  # 重複
])
def test_only_unique_differing_members_can_be_applied(db_session, tmp_path, rows):
    member = create_member(db_session, "1", "会社", "名前", title="社長")
    result = compare_members(load_comparison_csv(str(_csv(tmp_path, rows))), get_members(db_session))
    with pytest.raises(ValueError, match="相違あり"):
        apply_comparison_updates(db_session, result, [0], "担当者", "反映")
    assert member.title == "社長"


def test_export_cannot_overwrite_toas_source_or_link(db_session, tmp_path):
    create_member(db_session, "1", "会社", "名前", title="社長")
    source = _csv(tmp_path, [["1", "会社", "会長", "名前", ""]])
    result = compare_members(load_comparison_csv(str(source)), get_members(db_session))
    original = source.read_bytes()
    with pytest.raises(ValueError, match="元CSVには上書きできません"):
        export_comparison_csv(result, str(source))
    link = tmp_path / "別名.csv"
    link.hardlink_to(source)
    with pytest.raises(ValueError, match="元CSVには上書きできません"):
        export_comparison_csv(result, str(link))
    assert source.read_bytes() == original


def test_dialog_apply_cancel_then_apply_all_and_refresh(qtbot, monkeypatch, db_sessionmaker, tmp_path):
    from app.database.models import MemberHistory
    from app.ui.dialogs.member_comparison_dialog import MemberComparisonDialog
    monkeypatch.setattr("app.ui.dialogs.member_comparison_dialog.get_session", db_sessionmaker)
    with db_sessionmaker() as session:
        for i in (1, 2):
            create_member(session, str(i), f"会社{i}", f"名前{i}", title="社長")
    path = _csv(tmp_path, [[str(i), f"会社{i}", "会長", f"名前{i}", ""] for i in (1, 2)])
    dialog = MemberComparisonDialog(staff_name="担当者")
    qtbot.addWidget(dialog)
    dialog._compare_file(str(path))
    dialog._select_all.click()
    assert len(dialog._selected_update_indexes()) == 2
    monkeypatch.setattr(dialog, "_confirm_updates", lambda indexes: False)
    dialog._apply.click()
    with db_sessionmaker() as session:
        assert session.query(MemberHistory).count() == 0
    monkeypatch.setattr(dialog, "_confirm_updates", lambda indexes: True)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    with qtbot.waitSignal(dialog.data_changed):
        dialog._apply.click()
    assert dialog._result.is_match and dialog._table.rowCount() == 0
    assert not dialog._apply.isEnabled()
    with db_sessionmaker() as session:
        assert session.query(MemberHistory).count() == 2
