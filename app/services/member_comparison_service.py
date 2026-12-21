"""TOASの議員CSVとの照合と、相違があるアプリ名簿の修正。"""
import csv
import io
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.services.member_number_match_service import normalize_member_number


FIELDS = {
    "organization_name": "事業所名",
    "title": "役職名",
    "name": "氏名",
    "position_name": "会議所役職",
}
MATCHED = "一致"
DIFFERENT = "相違あり"
CSV_ONLY = "TOASのみ"
APP_ONLY = "アプリのみ"
UNCERTAIN = "要確認"
STATUSES = (MATCHED, DIFFERENT, CSV_ONLY, APP_ONLY, UNCERTAIN)
_COLUMNS = {
    "member_number": ("事業所コード", "会員番号"),
    "organization_name": ("組立事業所名", "事業所名"),
    "title": ("事業所内役職名", "役職名"),
    "name": ("個人名", "氏名"),
    "position_name": ("組織団体内役職名", "会議所役職"),
}


def normalize_comparison_text(value: str) -> str:
    """全角半角・空白だけをそろえる。法人略称や異体字は置き換えない。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or ""))


def _number_key(value: str) -> str:
    value = value.strip()
    # Excel向けCSVにある ="0000123" 表記も、式を評価せず文字列として読む。
    wrapped = re.fullmatch(r'="([^"]*)"', value)
    if wrapped:
        value = wrapped.group(1)
    key = normalize_member_number(value)
    return (key.lstrip("0") or "0") if key.isascii() and key.isdigit() else key


@dataclass
class SourceMember:
    number: str
    values: dict[str, str]
    line: int


@dataclass
class ComparisonSource:
    records: list[SourceMember]
    fields: tuple[str, ...]
    filepath: str = ""


@dataclass
class ComparisonRow:
    status: str
    number: str
    app: dict[str, str]
    source: dict[str, str]
    differences: tuple[str, ...] = ()
    note: str = ""
    lines: tuple[int, ...] = ()
    member_id: int | None = None
    updated_at: datetime | None = None


@dataclass
class ComparisonResult:
    rows: list[ComparisonRow]
    app_count: int
    source_count: int
    fields: tuple[str, ...]
    source_path: str = ""

    @property
    def counts(self) -> dict[str, int]:
        return {status: sum(row.status == status for row in self.rows) for status in STATUSES}

    @property
    def is_match(self) -> bool:
        return bool(self.rows) and all(row.status == MATCHED for row in self.rows)


def load_comparison_csv(filepath: str) -> ComparisonSource:
    raw = Path(filepath).read_bytes()
    decoded = None
    for encoding in ("utf-8-sig", "cp932"):
        try:
            decoded = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        raise ValueError("TOASのCSVの文字コードを読み取れません。UTF-8またはShift-JISで出力してください。")
    reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
    try:
        headers = next(reader, [])
        if not headers:
            raise ValueError("TOASのCSVが空です。見出し行を含む議員一覧を選択してください。")
        columns = {}
        for key, aliases in _COLUMNS.items():
            indexes = [i for i, header in enumerate(headers)
                       if normalize_comparison_text(header.lstrip('\ufeff')) in aliases]
            if len(indexes) > 1:
                raise ValueError(f"「{aliases[0]}」に対応する列が複数あります。見出しを確認してください。")
            if indexes:
                columns[key] = indexes[0]
            elif key != "position_name":
                raise ValueError(f"必要な列「{aliases[0]}」がありません。TOASから出力した議員一覧のCSVを選択してください。")
        fields = tuple(key for key in FIELDS if key in columns)
        records = []
        for values in reader:
            if not any(value.strip() for value in values):
                continue
            if len(values) != len(headers):
                raise ValueError(f"TOASのCSVの{reader.line_num}行目の列数が見出しと異なります。")
            records.append(SourceMember(
                number=values[columns["member_number"]].strip(),
                values={key: values[columns[key]].strip() for key in fields},
                line=reader.line_num,
            ))
    except csv.Error as error:
        raise ValueError(f"TOASのCSVの{reader.line_num}行目付近の形式が不正です。{error}") from error
    if not records:
        raise ValueError("TOASのCSVに議員データがありません。")
    return ComparisonSource(records, fields, str(Path(filepath).resolve()))


def compare_members(source: ComparisonSource, members: list) -> ComparisonResult:
    """会員番号が一意に対応した行のみ比較し、あいまいな番号は要確認にする。"""
    members = [member for member in members if member.is_active]
    app_groups = defaultdict(list)
    csv_groups = defaultdict(list)
    rows = []
    for member in members:
        app_groups[_number_key(member.member_number)].append(member)
    for record in source.records:
        key = _number_key(record.number)
        if key:
            csv_groups[key].append(record)
        else:
            rows.append(ComparisonRow(UNCERTAIN, record.number, {}, record.values,
                                      note="TOASの事業所コードが空欄です。", lines=(record.line,)))

    def app_values(group):
        return {key: "\n".join(
            (member.position.name if member.position else "") if key == "position_name"
            else (getattr(member, key) or "") for member in group) for key in source.fields}

    for key in dict.fromkeys([*csv_groups, *app_groups]):
        csv_group, app_group = csv_groups[key], app_groups[key]
        app = app_values(app_group) if app_group else {}
        external = {field: "\n".join(r.values[field] for r in csv_group)
                    for field in source.fields} if csv_group else {}
        number = csv_group[0].number if csv_group else app_group[0].member_number
        lines = tuple(record.line for record in csv_group)
        if not key or len(app_group) > 1 or len(csv_group) > 1:
            note = ("会員番号が空欄です。" if not key else
                    f"番号が重複しています（アプリ{len(app_group)}件・TOAS{len(csv_group)}件）。個別確認が必要です。")
            rows.append(ComparisonRow(UNCERTAIN, number, app, external, note=note, lines=lines))
        elif not app_group:
            rows.append(ComparisonRow(CSV_ONLY, number, app, external,
                                      note="在任中のアプリ名簿に該当する番号がありません。", lines=lines))
        elif not csv_group:
            rows.append(ComparisonRow(APP_ONLY, number, app, external,
                                      note="TOASのCSVに該当する事業所コードがありません。"))
        else:
            differences = tuple(field for field in source.fields
                                if normalize_comparison_text(app[field]) !=
                                normalize_comparison_text(external[field]))
            empty_fields = [FIELDS[field] for field in ("organization_name", "name")
                            if not normalize_comparison_text(external[field])
                            or not normalize_comparison_text(app[field])]
            status = UNCERTAIN if empty_fields else DIFFERENT if differences else MATCHED
            note = f"必須項目が空欄です：{'・'.join(empty_fields)}" if empty_fields else ""
            rows.append(ComparisonRow(status, number, app, external, differences, note, lines,
                                      app_group[0].id, app_group[0].updated_at))
    return ComparisonResult(rows, len(members), len(source.records), source.fields, source.filepath)


def apply_comparison_updates(session, result: ComparisonResult, indexes: list[int],
                             changed_by: str, change_reason: str) -> int:
    """選択した相違を一括反映し、競合やエラー時は全件ロールバックする。"""
    from app.database.models import Member, Position
    from app.services.member_service import update_member

    try:
        if not change_reason.strip():
            raise ValueError("変更理由を入力してください。")
        indexes = list(dict.fromkeys(indexes))
        if not indexes or any(i < 0 or i >= len(result.rows) for i in indexes):
            raise ValueError("反映する相違を選択してください。")
        selected = [result.rows[i] for i in indexes]
        if any(row.status != DIFFERENT or row.member_id is None for row in selected):
            raise ValueError("番号が一意に対応する「相違あり」の会員だけ反映できます。")
        ids = [row.member_id for row in selected]
        if len(ids) != len(set(ids)):
            raise ValueError("反映対象の会員が重複しています。もう一度照合してください。")
        members = {member.id: member for member in session.query(Member)
                   .filter(Member.id.in_(ids)).order_by(Member.id)
                   .with_for_update().populate_existing().all()}
        active_numbers = defaultdict(list)
        for member_id, number in session.query(Member.id, Member.member_number).filter(
                Member.is_active == True).all():
            active_numbers[_number_key(number)].append(member_id)
        positions = defaultdict(list)
        for position in session.query(Position).order_by(Position.id).with_for_update().populate_existing().all():
            positions[normalize_comparison_text(position.name)].append(position)
        updates = []
        for row in selected:
            member = members.get(row.member_id)
            if (member is None or not member.is_active
                    or active_numbers[_number_key(row.number)] != [row.member_id]
                    or _number_key(member.member_number) != _number_key(row.number)
                    or member.updated_at != row.updated_at):
                raise ValueError(f"会員番号 {row.number} は照合後に変更されています。もう一度照合してください。")
            session.expire(member, ["position"])
            current = {field: (member.position.name if member.position else "")
                       if field == "position_name" else (getattr(member, field) or "")
                       for field in result.fields}
            if current != row.app:
                raise ValueError(f"会員番号 {row.number} は照合後に変更されています。もう一度照合してください。")
            if any(not normalize_comparison_text(row.source.get(field, ""))
                   for field in ("organization_name", "name")):
                raise ValueError("TOASの事業所名・氏名が空欄のデータは反映できません。")
            kwargs = {}
            for field in row.differences:
                if field not in result.fields or field not in FIELDS:
                    raise ValueError("反映対象の項目が不正です。もう一度照合してください。")
                value = row.source[field]
                if field == "position_name":
                    key = normalize_comparison_text(value)
                    if key and len(positions[key]) != 1:
                        raise ValueError(
                            f"会議所役職「{value}」を一意に特定できません。設定の役職を確認してください。")
                    kwargs["position_id"] = positions[key][0].id if key else None
                else:
                    kwargs[field] = value
            if not kwargs:
                raise ValueError("反映する相違がありません。もう一度照合してください。")
            updates.append((member.id, member.updated_at, kwargs))
        for member_id, updated_at, kwargs in updates:
            # SQLiteでも、確認と書込みの間に発生した更新を日時条件で検出する。
            reserved = session.query(Member).filter(
                Member.id == member_id, Member.updated_at == updated_at,
                Member.is_active == True,
            ).update({"updated_at": datetime.now()}, synchronize_session=False)
            if reserved != 1:
                raise ValueError("照合後に名簿が変更されています。もう一度照合してください。")
            update_member(session, member_id, changed_by=changed_by.strip() or "システム",
                          change_reason=change_reason.strip(), commit=False, **kwargs)
        session.commit()
        return len(updates)
    except Exception:
        session.rollback()
        raise


def export_comparison_csv(result: ComparisonResult, filepath: str) -> None:
    if result.source_path:
        destination, original = Path(filepath), Path(result.source_path)
        if (destination.resolve() == original.resolve()
                or (destination.exists() and original.exists() and destination.samefile(original))):
            raise ValueError("TOASの元CSVには上書きできません。別のファイル名で保存してください。")
    def safe(value):
        value = str(value)
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

    with open(filepath, "w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["状態", "会員番号", "相違項目", "確認事項", "CSV行"] +
                        [f"{label}（{side}）" for field, label in FIELDS.items()
                         if field in result.fields for side in ("アプリ", "TOAS")])
        for row in result.rows:
            writer.writerow([safe(value) for value in [
                row.status, row.number, "・".join(FIELDS[k] for k in row.differences),
                row.note, ", ".join(map(str, row.lines)),
                *[values.get(field, "") for field in result.fields for values in (row.app, row.source)],
            ]])
