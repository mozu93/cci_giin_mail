from importlib import import_module
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QFileDialog, QMessageBox, QPushButton


EXPORTS = [
    ("preentry_widget", "PreentryWidget", "_export_csv", "export_csv"),
    ("preentry_widget", "PreentryWidget", "_export_xlsx", "export_xlsx"),
    ("reception_widget", "ReceptionWidget", "_export_reception_xlsx", "export_reception_xlsx"),
]


class FakeSession:
    def __init__(self):
        self.closed = False

    def get(self, *args):
        return SimpleNamespace(name="定例会議")

    def close(self):
        self.closed = True


@pytest.mark.parametrize("module_name,class_name,method,exporter", EXPORTS)
def test_locked_export_is_reported_without_escaping_slot(
        qtbot, monkeypatch, tmp_path, module_name, class_name, method, exporter):
    module = import_module(f"app.ui.meeting_widgets.{module_name}")
    widget = getattr(module, class_name)()
    qtbot.addWidget(widget)
    widget._meeting_id = 1
    sessions, warnings, successes = [], [], []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    def fail(*args):
        raise PermissionError("ファイルがExcelで使用中です")

    monkeypatch.setattr(module, "get_session", session_factory)
    monkeypatch.setattr(module, exporter, fail)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "output.xlsx"), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: successes.append(args[-1]))
    getattr(widget, method)()
    assert len(warnings) == 1 and "Excel" in warnings[0]
    assert successes == []
    assert all(session.closed for session in sessions)
    log = Path(os.environ["APPDATA"]) / "cci-mail" / "export_errors.log"
    assert "PermissionError" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("module_name,class_name,method,exporter", EXPORTS)
def test_export_connection_failure_is_reported(
        qtbot, monkeypatch, tmp_path, module_name, class_name, method, exporter):
    from sqlalchemy.exc import OperationalError
    module = import_module(f"app.ui.meeting_widgets.{module_name}")
    widget = getattr(module, class_name)()
    qtbot.addWidget(widget)
    widget._meeting_id = 1
    warnings = []

    def fail():
        raise OperationalError("接続失敗", {}, Exception("DBへ接続できません"))

    monkeypatch.setattr(module, "get_session", fail)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "output.xlsx"), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    getattr(widget, method)()
    assert len(warnings) == 1


@pytest.mark.parametrize("outcome", ["success", "cancel", "error"])
@pytest.mark.parametrize("timer_active", [True, False])
def test_reception_refresh_is_paused_through_save_dialog_and_restored(
        qtbot, monkeypatch, tmp_path, outcome, timer_active):
    from app.ui.meeting_widgets import reception_widget as module
    widget = module.ReceptionWidget()
    qtbot.addWidget(widget)
    widget._meeting_id = 1
    if timer_active:
        widget.start_timer()
    monkeypatch.setattr(module, "get_session", FakeSession)

    def file_dialog(*args):
        assert not widget._timer.isActive()
        return ("", "") if outcome == "cancel" else (str(tmp_path / "output.xlsx"), "")

    def export(*args):
        assert not widget._timer.isActive()
        if outcome == "error":
            raise PermissionError("使用中")

    monkeypatch.setattr(QFileDialog, "getSaveFileName", file_dialog)
    monkeypatch.setattr(module, "export_reception_xlsx", export)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    widget._export_reception_xlsx()
    assert widget._timer.isActive() == timer_active
    widget.stop_timer()


@pytest.mark.parametrize("module_name,class_name,method,exporter", EXPORTS)
def test_clicked_signal_also_handles_export_failure(
        qtbot, monkeypatch, tmp_path, module_name, class_name, method, exporter):
    module = import_module(f"app.ui.meeting_widgets.{module_name}")
    widget = getattr(module, class_name)()
    qtbot.addWidget(widget)
    widget._meeting_id = 1
    warnings = []

    def fail(*args):
        raise PermissionError("保存先が使用中です")

    monkeypatch.setattr(module, "get_session", FakeSession)
    monkeypatch.setattr(module, exporter, fail)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "test.xlsx"), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    label = {"_export_csv": "CSV出力", "_export_xlsx": "Excel出力",
             "_export_reception_xlsx": "当日受付をExcel出力"}[method]
    button = next(button for button in widget.findChildren(QPushButton) if button.text() == label)
    button.click()
    assert len(warnings) == 1 and "使用中" in warnings[0]
