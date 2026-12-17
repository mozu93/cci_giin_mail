import json
from datetime import date, timedelta

from PyQt6.QtWidgets import QCheckBox, QMessageBox

from app.database.models import Division, Meeting
from app.services.division_service import save_division
from app.services.member_service import create_member
from app.services.position_service import create_position
from app.services.meeting_service import (
    KIND_EVENT, create_meeting, get_attendance_data, get_member_ids_by_status,
    get_reception_summary, meeting_target_label, set_event_attendance,
)


def _setup(session):
    position = create_position(session, "常議員", 1)
    ordinary = create_member(session, "1", "対象会社", "常議員", position_id=position.id)
    chair = create_member(session, "2", "部会長会社", "部会長")
    other = create_member(session, "3", "対象外会社", "その他")
    divisions = [save_division(session, f"部会{i}", chair.id) for i in range(10)]
    return position.id, ordinary.id, chair.id, other.id, [d.id for d in divisions]


def test_event_chairs_deduplicate_and_feed_attendance_and_email(db_session):
    _, _, chair, _, divisions = _setup(db_session)
    event = create_meeting(db_session, "部会長イベント", date.today(), kind=KIND_EVENT,
                           target_division_ids=divisions)
    assert json.loads(event.target_division_ids) == divisions
    assert meeting_target_label(event) == "部会長指定"
    assert [d["member_id"] for d in get_attendance_data(db_session, event.id)] == [chair]
    assert get_member_ids_by_status(db_session, event.id, ["未回答"]) == {chair}
    set_event_attendance(db_session, event.id, chair, True)
    assert get_member_ids_by_status(db_session, event.id, ["出席"]) == {chair}
    assert get_reception_summary(db_session, event.id)["出席"] == 1


def test_position_plus_chairs_is_union_and_does_not_repeat_members(db_session):
    position, ordinary, chair, _, divisions = _setup(db_session)
    event = create_meeting(db_session, "合同イベント", date.today(), kind=KIND_EVENT,
                           target_position_ids=[position], target_division_ids=divisions)
    # 常議員も部会長を兼ねている場合。
    save_division(db_session, "兼任部会", ordinary, divisions[0])
    assert {d["member_id"] for d in get_attendance_data(db_session, event.id)} == {ordinary, chair}
    assert meeting_target_label(event) == "役職指定・部会長指定"


def test_committee_plus_selected_division_chair(db_session):
    from app.services.committee_service import create_committee
    _, ordinary, chair, other, divisions = _setup(db_session)
    committee = create_committee(db_session, "総務委員会", 1)
    from app.database.models import Member
    db_session.get(Member, ordinary).committee_id = committee.id
    save_division(db_session, "対象外部会", other, divisions[1])
    event = create_meeting(db_session, "合同イベント", date.today(), kind=KIND_EVENT,
                           target_committee_ids=[committee.id], target_division_ids=divisions[:1])
    assert {d["member_id"] for d in get_attendance_data(db_session, event.id)} == {ordinary, chair}


def test_retired_unassigned_and_deleted_divisions_do_not_expand_to_all(db_session):
    from app.database.models import Member
    _, _, chair, _, divisions = _setup(db_session)
    event = create_meeting(db_session, "部会長イベント", date.today(), kind=KIND_EVENT,
                           target_division_ids=divisions[:2])
    db_session.get(Member, chair).is_active = False
    db_session.commit()
    assert get_attendance_data(db_session, event.id) == []
    db_session.get(Division, divisions[0]).chair_member_id = None
    db_session.delete(db_session.get(Division, divisions[1]))
    db_session.commit()
    assert get_member_ids_by_status(db_session, event.id, ["未回答"]) == set()
    assert get_attendance_data(db_session, event.id) == []


def test_chair_change_keeps_recorded_past_attendance(db_session):
    from app.database.models import Member
    _, _, chair, replacement, divisions = _setup(db_session)
    db_session.get(Member, chair).created_at -= timedelta(days=5)
    db_session.get(Member, replacement).created_at -= timedelta(days=5)
    event = create_meeting(db_session, "開催済みイベント", date.today() - timedelta(days=1),
                           kind=KIND_EVENT, target_division_ids=divisions[:1])
    set_event_attendance(db_session, event.id, chair, True)
    save_division(db_session, "部会0", replacement, divisions[0])
    data = get_attendance_data(db_session, event.id)
    assert next(d for d in data if d["member_id"] == chair)["status"] == "出席"


def test_dialog_selects_all_or_specific_chairs_and_adds_to_positions(qtbot, db_session):
    from app.services.division_service import get_divisions
    from app.services.position_service import get_positions
    from app.ui.dialogs.new_meeting_dialog import NewMeetingDialog
    position, _, _, _, divisions = _setup(db_session)
    dialog = NewMeetingDialog(get_positions(db_session), divisions=get_divisions(db_session))
    qtbot.addWidget(dialog)
    dialog._rb_kind_event.setChecked(True)
    dialog._rb_division.setChecked(True)
    assert dialog.get_target_division_ids() == divisions
    assert dialog.get_values()[2:] == (None, None)
    dialog._all_division_chairs.setChecked(False)
    dialog._division_checks[divisions[0]].setChecked(True)
    assert dialog.get_target_division_ids() == divisions[:1]
    dialog._rb_pos.setChecked(True)
    dialog._pos_checks[position].setChecked(True)
    assert dialog.get_target_division_ids() is None
    dialog._include_division_chairs.setChecked(True)
    assert dialog.get_values()[2] == [position]
    assert dialog.get_target_division_ids() == divisions[:1]
    dialog._rb_all.setChecked(True)
    assert dialog.get_target_division_ids() is None


def test_dialog_does_not_create_all_member_event_without_divisions(qtbot, monkeypatch):
    from app.ui.dialogs.new_meeting_dialog import NewMeetingDialog
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    dialog = NewMeetingDialog([])
    qtbot.addWidget(dialog)
    dialog._name.setText("部会長イベント")
    dialog._rb_division.setChecked(True)
    dialog._ok()
    assert warnings == ["部会を1つ以上選択してください。"]
    assert dialog.result() == 0


def test_create_event_wires_divisions_and_checkbox_attendance(qtbot, monkeypatch, db_sessionmaker):
    import app.ui.meeting_tab as module
    from app.ui.dialogs.new_meeting_dialog import NewMeetingDialog
    from app.ui.meeting_widgets.preentry_widget import _STATUS_COL
    from app.ui.meeting_widgets.reception_widget import _REC_ACTUAL_COL
    with db_sessionmaker() as session:
        _, _, chair, _, divisions = _setup(session)
    monkeypatch.setattr(module, "get_session", db_sessionmaker)
    monkeypatch.setattr("app.ui.meeting_widgets.preentry_widget.get_session", db_sessionmaker)
    monkeypatch.setattr("app.ui.meeting_widgets.reception_widget.get_session", db_sessionmaker)

    def accept_event(dialog):
        dialog._name.setText("部会長イベント")
        dialog._rb_kind_event.setChecked(True)
        dialog._rb_division.setChecked(True)
        return 1

    monkeypatch.setattr(NewMeetingDialog, "exec", accept_event)
    tab = module.MeetingTab()
    qtbot.addWidget(tab)
    tab._create_meeting()
    assert "イベント／部会長指定" in tab._meeting_combo.currentText()
    assert tab._preentry._pre_table.rowCount() == 1
    checkbox = tab._preentry._pre_table.cellWidget(0, _STATUS_COL).findChild(QCheckBox)
    checkbox.setChecked(True)
    tab._inner.setCurrentIndex(1)
    assert tab._reception._rec_table.rowCount() == 1
    assert tab._reception._rec_table.cellWidget(0, _REC_ACTUAL_COL).findChild(QCheckBox).isChecked()
    with db_sessionmaker() as session:
        event = session.query(Meeting).one()
        assert get_member_ids_by_status(session, event.id, ["出席"]) == {chair}
    tab._reception.stop_timer()
