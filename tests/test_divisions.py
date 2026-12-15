import pytest
from sqlalchemy import text
from PyQt6.QtWidgets import QMessageBox

from app.database.models import Division
from app.services.division_service import get_divisions, save_division
from app.services.member_service import create_member


def test_ten_divisions_keep_existing_positions_and_committees(db_session):
    from app.services.position_service import create_position
    from app.services.committee_service import create_committee
    position = create_position(db_session, "常議員", 1)
    committee = create_committee(db_session, "総務委員会", 1)
    chair = create_member(db_session, "1", "商事", "部会長", position_id=position.id,
                          committee_id=committee.id, committee_role="委員長")
    for index in range(10):
        save_division(db_session, f"部会{index + 1}", chair.id)
    assert len(get_divisions(db_session)) == 10
    assert chair.position_id == position.id
    assert chair.committee_id == committee.id
    assert chair.committee_role == "委員長"
    with pytest.raises(ValueError, match="同じ名前"):
        save_division(db_session, "部会1", chair.id)
    chair.is_active = False
    db_session.commit()
    with pytest.raises(ValueError, match="在任中"):
        save_division(db_session, "その他", chair.id)


def test_deleting_member_unsets_chair(db_session):
    chair = create_member(db_session, "1", "商事", "部会長")
    division = save_division(db_session, "商業部会", chair.id)
    db_session.delete(chair)
    db_session.commit()
    db_session.expire_all()
    assert db_session.get(Division, division.id).chair_member_id is None


def test_existing_database_creates_divisions(tmp_path):
    from sqlalchemy import create_engine
    from app.database.models import Base
    engine = create_engine(f"sqlite:///{tmp_path / 'existing.db'}")
    Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables
                                            if t.name != "divisions"])
    Base.metadata.create_all(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM divisions")).scalar() == 0
    engine.dispose()


def test_settings_assign_update_and_delete_chair(qtbot, monkeypatch, db_sessionmaker):
    monkeypatch.setattr("app.ui.settings_tab.get_session", db_sessionmaker)
    with db_sessionmaker() as session:
        chair = create_member(session, "1", "商事", "山田")
        chair_id = chair.id
    from app.ui.settings_tab import _DivisionWidget
    widget = _DivisionWidget()
    qtbot.addWidget(widget)
    widget._name.setText("商業部会")
    widget._chair.setCurrentIndex(widget._chair.findData(chair_id))
    widget._add()
    assert widget._table.item(0, 1).text() == "山田"
    widget._table.selectRow(0)
    widget._name.setText("小売商業部会")
    widget._chair.setCurrentIndex(0)
    widget._update()
    assert widget._table.item(0, 0).text() == "小売商業部会"
    assert widget._table.item(0, 1).text() == "（未設定）"
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    widget._delete()
    assert widget._table.rowCount() == 0


def test_send_chairs_filters_deduplicates_and_refreshes(qtbot, monkeypatch, db_sessionmaker):
    monkeypatch.setattr("app.ui.send_tab.get_session", db_sessionmaker)
    with db_sessionmaker() as session:
        chairs = [create_member(session, str(i), f"商事{i}", f"氏名{i}") for i in range(4)]
        ids = [m.id for m in chairs]
        chairs[-1].is_active = False
        session.commit()
        divisions = [save_division(session, f"部会{i}", ids[i % 2]) for i in range(10)]
        division_ids = [d.id for d in divisions]
        # 退任した部会長と未設定部会も送信対象にならない。
        division = save_division(session, "退任部会", ids[2])
        division.chair_member_id = ids[-1]
        session.commit()
        save_division(session, "未設定部会", None)
    from app.ui.send_tab import SendTab
    tab = SendTab()
    qtbot.addWidget(tab)
    tab._rb_by_division.setChecked(True)
    assert tab._recipient.get_selected_members() == []
    tab._division_checks[division_ids[0]].setChecked(True)
    assert {m.id for m in tab._recipient.get_selected_members()} == {ids[0]}
    tab._all_division_chairs.setChecked(True)
    assert {m.id for m in tab._recipient.get_selected_members()} == set(ids[:2])
    assert sum(not tab._recipient._table.isRowHidden(r)
               for r in range(tab._recipient._table.rowCount())) == 2
    # 全部会の部会長を交代。再読込で非表示の旧部会長にチェックが残らない。
    with db_sessionmaker() as session:
        for did in division_ids:
            division = session.get(Division, did)
            division.chair_member_id = ids[2]
        session.commit()
    tab.refresh()
    assert not ({m.id for m in tab._recipient.get_selected_members()} & set(ids[:2]))
    tab._all_division_chairs.setChecked(False)
    tab._all_division_chairs.setChecked(True)
    assert {m.id for m in tab._recipient.get_selected_members()} == {ids[2]}
    tab._clear_all()
    assert tab._recipient.get_selected_members() == []
