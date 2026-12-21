"""出力ボタンの例外を表示し、Qtのイベント処理の外へ流出させない。"""
import os
import tempfile
import traceback
from datetime import datetime
from functools import wraps
from pathlib import Path

from PyQt6.QtWidgets import QMessageBox
from sqlalchemy.exc import SQLAlchemyError


def _show_export_error(parent, error):
    directory = Path(os.environ.get("APPDATA") or tempfile.gettempdir()) / "cci-mail"
    log_path = directory / "export_errors.log"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] 会議管理の出力エラー\n")
            stream.write("".join(traceback.format_exception(type(error), error, error.__traceback__)))
        log_message = f"エラーログ：{log_path}"
    except OSError:
        log_message = "エラーログを保存できませんでした。"
    if isinstance(error, PermissionError):
        message = (
            "保存先のファイルがExcelなどで開かれているか、書き込み権限がありません。\n"
            "ファイルを閉じるか、別のファイル名・フォルダーで保存してください。")
    elif isinstance(error, SQLAlchemyError):
        message = "出力に必要なデータを取得できませんでした。データベースの接続状態を確認してください。"
    else:
        message = "ファイルを出力できませんでした。保存先や空き容量を確認して、もう一度お試しください。"
    QMessageBox.warning(parent, "出力エラー", f"{message}\n\n詳細：{error}\n\n{log_message}")


def guard_export(*, pause_refresh=False):
    def decorate(function):
        @wraps(function)
        def guarded(self):
            timer = self._timer if pause_refresh else None
            resume_refresh = timer is not None and timer.isActive()
            if resume_refresh:
                timer.stop()
            try:
                return function(self)
            except Exception as error:
                _show_export_error(self, error)
            finally:
                if resume_refresh:
                    timer.start()
        return guarded
    return decorate
