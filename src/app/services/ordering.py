"""그룹과 채널의 표시 순서.

그룹은 시스템 관리자가 정한 순서로 보인다. 그룹 안에서는 채널을 유형별로 묶어 보여 주며,
유형 순서는 그룹 관리자가 그룹마다 정하고 채널 순서는 같은 유형 안에서 정한다.
"""

from collections.abc import Callable, Sequence
from typing import Literal, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CHANNEL_TYPES, Channel, WorkspaceGroup

Direction = Literal["up", "down"]


class Ordered(Protocol):
    id: int
    sort_order: int


def move(items: Sequence[Ordered], item_id: int, direction: Direction) -> bool:
    """보이는 순서대로 받은 목록에서 한 칸 옮기고 1부터 다시 번호를 매긴다. 옮겼으면 True."""
    ordered = list(items)
    index = next(i for i, item in enumerate(ordered) if item.id == item_id)
    other = index - 1 if direction == "up" else index + 1
    if not 0 <= other < len(ordered):
        return False
    ordered[index], ordered[other] = ordered[other], ordered[index]
    for position, item in enumerate(ordered, start=1):
        item.sort_order = position
    return True


async def next_group_order(session: AsyncSession) -> int:
    """새 그룹은 맨 끝에 둔다."""
    last = await session.scalar(select(func.max(WorkspaceGroup.sort_order)))
    return (last or 0) + 1


def type_order(group: WorkspaceGroup) -> list[str]:
    """그룹이 정한 유형 순서. 모르는 유형은 버리고 빠진 유형은 기본 순서대로 뒤에 붙인다."""
    saved = [key for key in dict.fromkeys(group.type_order or []) if key in CHANNEL_TYPES]
    return saved + [key for key in CHANNEL_TYPES if key not in saved]


def channel_key(group: WorkspaceGroup) -> Callable[[Channel], tuple[int, int, int]]:
    """그룹 안의 채널 정렬 기준: 유형 순서, 유형 안의 순서, 번호."""
    rank = {key: index for index, key in enumerate(type_order(group))}
    return lambda channel: (rank.get(channel.type, len(rank)), channel.sort_order, channel.id)


def move_type(
    group: WorkspaceGroup, shown: set[str], channel_type: str, direction: Direction
) -> bool:
    """보이는 유형끼리 한 칸 옮긴다. 채널이 없어 숨은 유형은 제자리에 둔다. 옮겼으면 True."""
    full = type_order(group)
    visible = [key for key in full if key in shown]
    if channel_type not in visible:
        return False
    index = visible.index(channel_type)
    other = index - 1 if direction == "up" else index + 1
    if not 0 <= other < len(visible):
        return False
    visible[index], visible[other] = visible[other], visible[index]
    slots = iter(visible)
    group.type_order = [next(slots) if key in shown else key for key in full]
    return True
