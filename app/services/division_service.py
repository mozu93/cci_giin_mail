"""部会名と部会長を管理する。会議所役職・委員会役職と兼任可能。"""
from sqlalchemy.orm import Session, joinedload
from app.database.models import Division, Member


def get_divisions(session: Session) -> list[Division]:
    return (session.query(Division).options(joinedload(Division.chair))
            .order_by(Division.sort_order, Division.id).all())


def save_division(session: Session, name: str, chair_member_id: int | None,
                  division_id: int | None = None) -> Division:
    name = name.strip()
    if not name:
        raise ValueError("部会名を入力してください。")
    duplicate = session.query(Division).filter_by(name=name).first()
    if duplicate and duplicate.id != division_id:
        raise ValueError("同じ名前の部会がすでに登録されています。")
    if chair_member_id is not None:
        member = session.get(Member, chair_member_id)
        if member is None or not member.is_active:
            raise ValueError("部会長には在任中の会員を選択してください。")
    division = session.get(Division, division_id) if division_id else None
    if division_id and division is None:
        raise ValueError("部会が見つかりません。")
    if division is None:
        division = Division(sort_order=session.query(Division).count() + 1)
        session.add(division)
    division.name = name
    division.chair_member_id = chair_member_id
    session.commit()
    return division


def delete_division(session: Session, division_id: int) -> None:
    division = session.get(Division, division_id)
    if division:
        session.delete(division)
        session.commit()
