from datetime import date

import pytest

from app.database.models import Member
from app.services.meeting_service import (
    create_meeting, upsert_attendance, update_actual_status, set_event_attendance,
)


@pytest.fixture
def attendance_tab(qtbot, monkeypatch, db_sessionmaker):
    session = db_sessionmaker()
    members = [Member(member_number=f"A-{i}", organization_name=f"会社{i}", name=f"会員{i}")
               for i in range(3)]
    session.add_all(members)
    session.commit()
    meeting = create_meeting(session, "会議", date.today())
    upsert_attendance(session, meeting.id, members[0].id, "出席")
    upsert_attendance(session, meeting.id, members[1].id, "代理")
    update_actual_status(session, meeting.id, members[1].id, "出席")
    event = create_meeting(session, "イベント", date.today(), kind="イベント")
    set_event_attendance(session, event.id, members[2].id, True)
    ids = [m.id for m in members]
    meeting_id, event_id = meeting.id, event.id
    session.close()

    monkeypatch.setattr("app.ui.send_tab.get_session", db_sessionmaker)
    from app.ui.send_tab import SendTab
    tab = SendTab(staff_name="担当者")
    qtbot.addWidget(tab)
    tab._rb_by_attend.setChecked(True)
    tab._meeting_combo.setCurrentIndex(tab._meeting_combo.findData(meeting_id))
    return tab, ids, event_id


def _selected(tab):
    return {m.id for m in tab._recipient.get_selected_members()}


def test_source_switch_updates_selection_and_visible_rows(attendance_tab):
    tab, ids, _ = attendance_tab
    tab._status_checks["出席"].setChecked(True)
    assert _selected(tab) == {ids[0]}
    tab._attend_source_combo.setCurrentIndex(1)
    assert _selected(tab) == {ids[1]}
    assert sum(not tab._recipient._table.isRowHidden(r)
               for r in range(3)) == 1
    assert tab._status_checks["未回答"].text() == "未受付"
    tab._status_checks["出席"].setChecked(False)
    tab._status_checks["未回答"].setChecked(True)
    assert _selected(tab) == {ids[0], ids[2]}
    tab._attend_source_combo.setCurrentIndex(0)
    assert _selected(tab) == {ids[2]}
    assert tab._status_checks["未回答"].text() == "未回答"


def test_event_uses_shared_attendance_and_disables_source(attendance_tab):
    tab, ids, event_id = attendance_tab
    tab._attend_source_combo.setCurrentIndex(1)
    tab._status_checks["代理"].setChecked(True)
    meeting_index = tab._meeting_combo.currentIndex()
    tab._meeting_combo.setCurrentIndex(tab._meeting_combo.findData(event_id))
    assert not tab._attend_source_combo.isEnabled()
    assert not tab._status_checks["代理"].isChecked()
    tab._status_checks["出席"].setChecked(True)
    assert _selected(tab) == {ids[2]}
    tab._meeting_combo.setCurrentIndex(meeting_index)
    assert tab._attend_source_combo.isEnabled()
    assert _selected(tab) == {ids[1]}
