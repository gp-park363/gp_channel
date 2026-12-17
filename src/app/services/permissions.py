"""권한 판정은 이 파일 한 곳에만 둔다.

순서: 승인자 자동 부여 > 사용자 설정(채널, 그룹) > 소속 설정(상위 소속까지) > 기본 차단.
워크플로우 채널에 등록된 담당자도 승인자 자리에서 판정하되 쓰기는 주지 않는다.
메일 채널은 이 순서를 쓰지 않는다. 채널 권한은 아무에게도 없고, 메일마다 참여자만 읽는다.
건의 채널도 같다. 건의마다 참여자와 건의 관리자만 읽는다(suggest_channel.md).
결재(edoc) 문서는 참여자만 읽는다. 결재 관리자와 시스템 관리자도 참여자가 아니면 못 읽는다.
시스템 관리자는 이 판정 위에 모든 채널의 글과 답글 읽기를 더 받는다. 보기만 하는 읽기라서
쓰기, 답글, 투표, 반응은 늘지 않는다(observer). 원래 받은 권한으로는 평소대로 한다.
개인·소속 권한에서 읽기나 답글 읽기를 거부해도 관리자의 읽기가 앞선다.
보관한 그룹, 사용을 중지한 채널, 메일, 남의 임시저장은 관리자에게도 열리지 않는다.
알림 대상을 고르는 access_for_users에는 넣지 않는다. 관리자가 모든 채널의 알림을 받게 되기 때문이다.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    CHANNEL_TYPES,
    SYSTEM_CHANNEL_TYPES,
    Approval,
    ApprovalLineTemplate,
    ApprovalReference,
    ApprovalReview,
    ApprovalStep,
    Channel,
    Department,
    Edoc,
    EdocHandoff,
    EdocHandoffTarget,
    EdocManager,
    EdocPastStep,
    EdocReference,
    EdocStep,
    EventAttendee,
    FlowAssignee,
    FlowItem,
    FlowPick,
    FlowTask,
    GroupManager,
    Mail,
    MailBox,
    MailReplyTarget,
    PermissionGrant,
    Post,
    Suggestion,
    SuggestionMember,
    SuggestManager,
    User,
    UserDepartment,
)
from app.services.admin import is_admin_email
from app.services.org import HeadFinder

PERMISSIONS = ("read", "write", "reply_read", "reply_write")
Layer = Mapping[str, str | None]


@dataclass(frozen=True)
class ChannelAccess:
    read: bool = False
    write: bool = False
    reply_read: bool = False
    reply_write: bool = False
    # 시스템 관리자가 권한 없이 보기만 하는 채널. 읽기로 열리는 투표와 반응을 막는다.
    observer: bool = False

    @property
    def can_enter(self) -> bool:
        return self.read or self.write

    @property
    def can_participate(self) -> bool:
        """투표와 반응처럼 읽기 권한으로 하는 참여."""
        return self.read and not self.observer


NO_ACCESS = ChannelAccess()


def is_disabled(channel: Channel) -> bool:
    """사용을 중지한 유형의 채널."""
    return channel.type in get_settings().disabled_channel_types


def is_closed(channel: Channel) -> bool:
    """보관한 그룹이나 사용을 중지한 유형의 채널. 누구에게도 열리지 않는다."""
    return channel.group.archived_at is not None or is_disabled(channel)


def is_mail(channel: Channel) -> bool:
    return channel.type == "mail"


def is_suggest(channel: Channel) -> bool:
    return channel.type == "suggest"


def is_edoc(channel: Channel) -> bool:
    return channel.type == "edoc"


def is_schedule(channel: Channel) -> bool:
    return channel.type == "schedule"


def is_system_channel(channel: Channel) -> bool:
    """메일, 건의처럼 채널 권한을 쓰지 않고 글마다 볼 사람을 정하는 채널."""
    return channel.type in SYSTEM_CHANNEL_TYPES


def available_types() -> dict[str, str]:
    """새로 만들 수 있는 채널 유형."""
    disabled = get_settings().disabled_channel_types
    return {key: label for key, label in CHANNEL_TYPES.items() if key not in disabled}


def _first_value(layers: Iterable[Layer], permission: str) -> str | None:
    for layer in layers:
        value = layer.get(permission)
        if value is not None:
            return value
    return None


def _decide_one(
    permission: str, user_layers: Sequence[Layer], department_chains: Sequence[Sequence[Layer]]
) -> bool:
    user_value = _first_value(user_layers, permission)
    if user_value is not None:
        return user_value == "allow"
    # 겸직은 소속별로 따로 판정하고 하나라도 허용이면 허용한다.
    return any(_first_value(chain, permission) == "allow" for chain in department_chains)


def decide_access(
    *,
    is_approver: bool,
    user_layers: Sequence[Layer],
    department_chains: Sequence[Sequence[Layer]],
    is_assignee: bool = False,
) -> ChannelAccess:
    """user_layers는 [채널, 그룹], chain은 [소속 채널, 소속 그룹, 상위 채널, 상위 그룹, ...]이다."""
    if is_approver:
        return ChannelAccess(True, True, True, True)
    read, write, reply_read, reply_write = (
        _decide_one(permission, user_layers, department_chains) for permission in PERMISSIONS
    )
    if is_assignee:
        return ChannelAccess(True, write, True, True)
    reply_read = reply_read and (read or write)
    reply_write = reply_write and reply_read
    return ChannelAccess(read, write, reply_read, reply_write)


def normalize_grant(values: dict[str, str | None]) -> dict[str, str | None]:
    """화면의 선행 조건을 서버에서도 맞춘다. 요청을 조작해도 저장값은 같은 규칙을 따른다."""
    result = dict(values)
    if result.get("reply_write") == "allow":
        result["reply_read"] = "allow"
    if result.get("reply_read") == "deny":
        result["reply_write"] = "deny"
    if result.get("read") == "deny" and result.get("write") == "deny":
        result["reply_read"] = "deny"
        result["reply_write"] = "deny"
    return result


def can_view_post(access: ChannelAccess, post: Post, user_id: int) -> bool:
    if post.is_draft:
        return post.author_id == user_id
    return access.read or (access.write and post.author_id == user_id)


def can_view_replies(access: ChannelAccess, parent: Post, user_id: int) -> bool:
    return can_view_post(access, parent, user_id) and access.reply_read


def can_write_reply(access: ChannelAccess, parent: Post, user_id: int) -> bool:
    return can_view_replies(access, parent, user_id) and access.reply_write


def _layer(grant: PermissionGrant | None) -> Layer:
    if grant is None:
        return {}
    return {
        "read": grant.can_read,
        "write": grant.can_write,
        "reply_read": grant.can_reply_read,
        "reply_write": grant.can_reply_write,
    }


def _approvers_query(*conditions):
    """F-54: 등록된 승인자와 진행 중인 결재의 승인자. 기안자 자신의 단계는 권한을 주지 않는다."""
    registered = select(
        ApprovalLineTemplate.channel_id.label("channel_id"),
        ApprovalLineTemplate.approver_id.label("user_id"),
    )
    running = (
        select(Post.channel_id.label("channel_id"), ApprovalStep.approver_id.label("user_id"))
        .join(Approval, Approval.id == ApprovalStep.approval_id)
        .join(Post, Post.id == Approval.post_id)
        .where(
            Approval.status == "in_progress",
            ApprovalStep.step_type == "approve",
            ApprovalStep.approver_id != Approval.drafter_id,
        )
    )
    both = registered.union(running).subquery()
    return select(both.c.channel_id, both.c.user_id).where(*[item(both) for item in conditions])


def _document_posts_query(*conditions):
    """(글, 사람). 검토자, 참조자, 지나간 승인자는 채널이 아니라 그 문서에만 권한이 있다.

    워크플로우는 등록자와 지정되거나 맡은 담당자다. 임시저장은 can_view_post가 작성자 말고는 막는다.
    """
    parts = [
        select(Approval.post_id.label("post_id"), ApprovalReview.reviewer_id.label("user_id")).join(
            ApprovalReview, ApprovalReview.approval_id == Approval.id
        ),
        select(Approval.post_id, ApprovalStep.approver_id).join(
            ApprovalStep, ApprovalStep.approval_id == Approval.id
        ),
        select(Approval.post_id, ApprovalReference.user_id).join(
            ApprovalReference, ApprovalReference.approval_id == Approval.id
        ),
        select(FlowItem.post_id, FlowItem.registrant_id),
        select(FlowItem.post_id, FlowPick.user_id).join(FlowPick, FlowPick.item_id == FlowItem.id),
        select(FlowItem.post_id, FlowTask.assignee_id).join(
            FlowTask, FlowTask.item_id == FlowItem.id
        ),
    ]
    people = parts[0].union(*parts[1:]).subquery()
    return select(people.c.post_id, people.c.user_id).where(*[item(people) for item in conditions])


async def document_users(session: AsyncSession, channel: Channel, root_post_id: int) -> set[int]:
    """글 단위로 읽고 답할 수 있는 사람."""
    if is_closed(channel):
        return set()
    if is_mail(channel):
        return await mail_participants(session, root_post_id)
    if is_suggest(channel):
        return await suggest_viewers(session, root_post_id)
    if is_edoc(channel):
        return await edoc_participants(session, root_post_id)
    if is_schedule(channel):
        return await event_people(session, root_post_id)
    rows = await session.execute(
        _document_posts_query(lambda people: people.c.post_id == root_post_id)
    )
    return {user_id for _, user_id in rows}


async def access_for_users(
    session: AsyncSession, channel: Channel, user_ids: Iterable[int]
) -> dict[int, ChannelAccess]:
    """여러 사람을 한 번에 판정한다. @소속이 수백 명으로 펼쳐져도 쿼리 수가 늘지 않는다."""
    ids = set(user_ids)
    if not ids or is_closed(channel) or is_system_channel(channel):
        return dict.fromkeys(ids, NO_ACCESS)
    parents = dict((await session.execute(select(Department.id, Department.parent_id))).all())
    memberships = await session.execute(
        select(UserDepartment.user_id, UserDepartment.department_id).where(
            UserDepartment.user_id.in_(ids)
        )
    )
    chains: dict[int, list[list[int]]] = {user_id: [] for user_id in ids}
    for user_id, department_id in memberships:
        chains[user_id].append(Authorizer._ancestors(department_id, parents))
    grants = await session.scalars(
        select(PermissionGrant).where(
            or_(
                and_(
                    PermissionGrant.scope_type == "channel", PermissionGrant.scope_id == channel.id
                ),
                and_(
                    PermissionGrant.scope_type == "group",
                    PermissionGrant.scope_id == channel.group_id,
                ),
            )
        )
    )
    found = {(grant.scope_type, grant.subject_type, grant.subject_id): grant for grant in grants}

    def layers(subject_type: str, subject_id: int) -> list[Layer]:
        return [
            _layer(found.get(("channel", subject_type, subject_id))),
            _layer(found.get(("group", subject_type, subject_id))),
        ]

    approvers = set(
        (await session.execute(_approvers_query(lambda both: both.c.channel_id == channel.id)))
        .scalars(1)
        .all()
    )
    assignees = set(
        await session.scalars(
            select(FlowAssignee.user_id).where(
                FlowAssignee.channel_id == channel.id, FlowAssignee.user_id.in_(ids)
            )
        )
    )
    return {
        user_id: decide_access(
            is_approver=user_id in approvers,
            is_assignee=user_id in assignees,
            user_layers=layers("user", user_id),
            department_chains=[
                [layer for department_id in chain for layer in layers("department", department_id)]
                for chain in chains[user_id]
            ],
        )
        for user_id in ids
    }


def _mail_readers():
    """(메일, 사람, 역할). 보낸 메일의 참여자다. 발송 취소한 메일은 보낸 사람만 남는다."""
    return (
        select(MailBox.post_id, MailBox.user_id, MailBox.role)
        .join(Mail, Mail.post_id == MailBox.post_id)
        .where(
            Mail.sent_at.is_not(None),
            or_(Mail.recalled_at.is_(None), MailBox.role == "from"),
        )
    )


async def mail_participants(session: AsyncSession, root_post_id: int) -> set[int]:
    rows = await session.execute(_mail_readers().where(MailBox.post_id == root_post_id))
    return {user_id for _, user_id, _ in rows}


async def reply_targets(session: AsyncSession, reply_ids: Iterable[int]) -> dict[int, set[int]]:
    """특정인 회신의 대상. 결과에 없는 회신은 전체 회신이다."""
    ids = set(reply_ids)
    if not ids:
        return {}
    targets: dict[int, set[int]] = {}
    for post_id, user_id in await session.execute(
        select(MailReplyTarget.post_id, MailReplyTarget.user_id).where(
            MailReplyTarget.post_id.in_(ids)
        )
    ):
        targets.setdefault(post_id, set()).add(user_id)
    return targets


def can_see_mail_reply(targets: set[int] | None, reply: Post, user_id: int) -> bool:
    """특정인 회신은 쓴 사람과 대상만 본다."""
    return not targets or reply.author_id == user_id or user_id in targets


async def event_people(session: AsyncSession, root_post_id: int) -> set[int]:
    """개인 일정을 보는 사람: 올린 사람과 참석자."""
    author = await session.scalar(select(Post.author_id).where(Post.id == root_post_id))
    attendees = await session.scalars(
        select(EventAttendee.user_id).where(EventAttendee.post_id == root_post_id)
    )
    return {*attendees, *([author] if author is not None else [])}


async def suggest_managers(session: AsyncSession) -> set[int]:
    """지정된 건의 관리자와 시스템 관리자. 활성 사용자만이다."""
    admin_email = get_settings().admin_email
    rows = await session.scalars(
        select(User.id).where(
            User.status == "active",
            or_(
                User.id.in_(select(SuggestManager.user_id)),
                func.lower(User.email) == admin_email if admin_email else false(),
            ),
        )
    )
    return set(rows)


async def suggest_viewers(session: AsyncSession, root_post_id: int) -> set[int]:
    """건의를 볼 수 있는 사람: 참여자와 건의 관리자."""
    members = await session.scalars(
        select(SuggestionMember.user_id).where(SuggestionMember.post_id == root_post_id)
    )
    return set(members) | await suggest_managers(session)


async def edoc_participants(session: AsyncSession, post_id: int) -> set[int]:
    """결재 문서의 참여자: 기안자와, 상신한 뒤의 결재자·합의자·참조자·접수자."""
    edoc = await session.get(Edoc, post_id)
    if edoc is None:
        return set()
    people = {edoc.drafter_id}
    if edoc.status != "draft":
        people |= set(
            await session.scalars(
                select(EdocStep.user_id)
                .where(EdocStep.post_id == post_id)
                .union(
                    # 지난 차수에서 승인·반려한 사람은 이번 결재선에 없어도 계속 본다.
                    select(EdocPastStep.user_id).where(
                        EdocPastStep.post_id == post_id, EdocPastStep.status != "waiting"
                    ),
                    select(EdocReference.user_id).where(EdocReference.post_id == post_id),
                    select(EdocHandoffTarget.user_id)
                    .join(EdocHandoff, EdocHandoff.id == EdocHandoffTarget.handoff_id)
                    .where(EdocHandoff.post_id == post_id),
                    select(EdocHandoff.assignee_id).where(
                        EdocHandoff.post_id == post_id, EdocHandoff.assignee_id.is_not(None)
                    ),
                )
            )
        )
    if edoc.status == "approved":
        people |= await edoc_successors(session, post_id)
        # 전달받은 부서의 부서장도 본다.
        places = set(
            await session.scalars(
                select(EdocHandoff.department_id).where(
                    EdocHandoff.post_id == post_id, EdocHandoff.department_id.is_not(None)
                )
            )
        )
        if places:
            finder = await HeadFinder.load(session)
            people |= {head for one in places if (head := finder.find(one, 0)[0]) is not None}
    return people


async def edoc_successors(session: AsyncSession, post_id: int) -> set[int]:
    """연계 결재로 이어진 뒤 문서의 기안자·결재자·합의자. 앞 문서 전체를 볼 수 있다."""
    people: set[int] = set()
    seen = {post_id}
    while True:
        rows = (
            await session.execute(
                select(Edoc.post_id, Edoc.drafter_id)
                .join(Post, Post.id == Edoc.post_id)
                .where(
                    Edoc.previous_post_id.in_(seen),
                    Edoc.post_id.not_in(seen),
                    Edoc.status != "draft",
                    Post.deleted_at.is_(None),
                )
            )
        ).all()
        if not rows:
            return people
        found = {row.post_id for row in rows}
        people |= {row.drafter_id for row in rows}
        people |= set(
            await session.scalars(
                select(EdocStep.user_id)
                .where(EdocStep.post_id.in_(found))
                .union(
                    select(EdocPastStep.user_id).where(
                        EdocPastStep.post_id.in_(found), EdocPastStep.status != "waiting"
                    )
                )
            )
        )
        seen |= found


async def edoc_is_open(session: AsyncSession, edoc: Edoc) -> bool:
    """대화를 쓸 수 있는가. 결재 중이거나, 승인된 뒤 전달이 아직 남아 있을 때다."""
    if edoc.status != "approved":
        return edoc.status == "in_progress"
    last = await session.scalar(
        select(EdocHandoff.status)
        .where(EdocHandoff.post_id == edoc.post_id)
        .order_by(EdocHandoff.id.desc())
        .limit(1)
    )
    return last in ("waiting", "processing", "returned")


MAIL_PARTICIPANT = ChannelAccess(read=True, write=False, reply_read=True, reply_write=True)


class Authorizer:
    """한 요청 안에서 판정 재료를 한 번만 읽어 재사용한다."""

    def __init__(self, session: AsyncSession, user: User) -> None:
        self.session = session
        self.user = user
        self._loaded = False
        self._grants: dict[tuple[str, int, str, int], PermissionGrant] = {}
        self._chains: list[list[int]] = []
        self._managed: set[int] = set()
        self._approver_channels: set[int] = set()
        self._assignee_channels: set[int] = set()
        self._document_posts: set[int] = set()
        # 메일 번호 → 내 역할. 메일은 많을 수 있어 처음부터 다 읽지 않고 볼 때마다 찾는다.
        self._mail_roles: dict[int, str | None] = {}
        self._suggest_manager: bool | None = None
        self._suggest_roles: dict[int, str | None] = {}
        self._edoc_manager: bool | None = None

    async def _load(self) -> None:
        if self._loaded:
            return
        parents = dict(
            (await self.session.execute(select(Department.id, Department.parent_id))).all()
        )
        department_ids = await self.session.scalars(
            select(UserDepartment.department_id).where(UserDepartment.user_id == self.user.id)
        )
        self._chains = [self._ancestors(department_id, parents) for department_id in department_ids]
        related = {department_id for chain in self._chains for department_id in chain}
        grants = await self.session.scalars(
            select(PermissionGrant).where(
                or_(
                    and_(
                        PermissionGrant.subject_type == "user",
                        PermissionGrant.subject_id == self.user.id,
                    ),
                    and_(
                        PermissionGrant.subject_type == "department",
                        PermissionGrant.subject_id.in_(related),
                    ),
                )
            )
        )
        self._grants = {
            (grant.scope_type, grant.scope_id, grant.subject_type, grant.subject_id): grant
            for grant in grants
        }
        self._managed = set(
            await self.session.scalars(
                select(GroupManager.group_id).where(GroupManager.user_id == self.user.id)
            )
        )
        rows = await self.session.execute(
            _approvers_query(lambda both: both.c.user_id == self.user.id)
        )
        self._approver_channels = {channel_id for channel_id, _ in rows}
        self._assignee_channels = set(
            await self.session.scalars(
                select(FlowAssignee.channel_id).where(FlowAssignee.user_id == self.user.id)
            )
        )
        rows = await self.session.execute(
            _document_posts_query(lambda people: people.c.user_id == self.user.id)
        )
        self._document_posts = {post_id for post_id, _ in rows}
        self._loaded = True

    @staticmethod
    def _ancestors(department_id: int, parents: Mapping[int, int | None]) -> list[int]:
        chain: list[int] = []
        current: int | None = department_id
        while current is not None and current not in chain:
            chain.append(current)
            current = parents.get(current)
        return chain

    def _subject_layers(self, channel: Channel, subject_type: str, subject_id: int) -> list[Layer]:
        return [
            _layer(self._grants.get(("channel", channel.id, subject_type, subject_id))),
            _layer(self._grants.get(("group", channel.group_id, subject_type, subject_id))),
        ]

    def _is_approver(self, channel: Channel) -> bool:
        return channel.id in self._approver_channels

    async def access(self, channel: Channel) -> ChannelAccess:
        if is_closed(channel) or is_system_channel(channel):
            return NO_ACCESS
        await self._load()
        access = decide_access(
            is_approver=self._is_approver(channel),
            is_assignee=channel.id in self._assignee_channels,
            user_layers=self._subject_layers(channel, "user", self.user.id),
            department_chains=[
                [
                    layer
                    for department_id in chain
                    for layer in self._subject_layers(channel, "department", department_id)
                ]
                for chain in self._chains
            ],
        )
        if self.is_system_admin and not (access.read and access.reply_read):
            # 개인 권한이 읽기나 답글 읽기를 막아도 관리자는 읽는다. 받은 읽기가 없으면 보기만 한다.
            return ChannelAccess(
                True,
                access.write,
                True,
                access.reply_write and (access.read or access.write),
                observer=not access.read,
            )
        return access

    @property
    def is_system_admin(self) -> bool:
        return self.user.status == "active" and is_admin_email(self.user.email)

    async def post_access(self, channel: Channel, post: Post, parent: Post | None) -> ChannelAccess:
        """글 하나에 대한 권한. 맡은 결재 문서는 채널 권한이 없어도 읽고 답글을 쓴다.

        참조자도 여기에 든다. 승인·검토 버튼은 결재 규칙이 따로 판정하므로 읽기와 의견만 생긴다.
        """
        if is_mail(channel):
            return await self._mail_access(post, parent)
        if is_suggest(channel):
            return await self._suggest_access(channel, parent or post)
        if is_edoc(channel):
            return await self.edoc_access((parent or post).id)
        if is_schedule(channel):
            root = parent or post
            if is_closed(channel) or self.user.id not in await event_people(self.session, root.id):
                return NO_ACCESS
            # 올린 사람은 일정 글을 지울 수 있다. 고치기는 일정 화면이 따로 판정한다.
            return ChannelAccess(True, root.author_id == self.user.id, True, True)
        access = await self.access(channel)
        root = parent.id if parent else post.id
        if root in self._document_posts and not is_closed(channel):
            return ChannelAccess(True, access.write, True, True)
        return access

    async def mail_role(self, root_post_id: int) -> str | None:
        """보낸 메일에서 내 역할(from, to, cc). 참여자가 아니거나 취소된 메일이면 None이다."""
        if root_post_id not in self._mail_roles:
            self._mail_roles[root_post_id] = await self.session.scalar(
                _mail_readers()
                .where(MailBox.post_id == root_post_id, MailBox.user_id == self.user.id)
                .with_only_columns(MailBox.role)
            )
        return self._mail_roles[root_post_id]

    async def _mail_access(self, post: Post, parent: Post | None) -> ChannelAccess:
        """임시저장은 can_view_post가 작성자에게만 연다. 특정인 회신은 대상만 본다."""
        if await self.mail_role(parent.id if parent else post.id) is None:
            return NO_ACCESS
        if parent is not None:
            targets = (await reply_targets(self.session, [post.id])).get(post.id)
            if not can_see_mail_reply(targets, post, self.user.id):
                return NO_ACCESS
        return MAIL_PARTICIPANT

    async def is_suggest_manager(self) -> bool:
        """건의 관리자. 시스템 관리자이거나 지정된 사람이다."""
        if self._suggest_manager is None:
            self._suggest_manager = self.is_system_admin or (
                self.user.status == "active"
                and await self.session.get(SuggestManager, self.user.id) is not None
            )
        return self._suggest_manager

    async def suggest_role(self, root_post_id: int) -> str | None:
        """건의에서 내 역할(author, added). 참여자가 아니면 None이다."""
        if root_post_id not in self._suggest_roles:
            self._suggest_roles[root_post_id] = await self.session.scalar(
                select(SuggestionMember.role).where(
                    SuggestionMember.post_id == root_post_id,
                    SuggestionMember.user_id == self.user.id,
                )
            )
        return self._suggest_roles[root_post_id]

    async def can_view_suggestion(self, root_post_id: int) -> bool:
        return await self.is_suggest_manager() or await self.suggest_role(root_post_id) is not None

    async def _suggest_access(self, channel: Channel, root: Post) -> ChannelAccess:
        """쓰레드는 완료 전까지 쓴다. 본문 수정·삭제는 건의 화면이 상태를 보고 따로 판정한다."""
        if is_closed(channel) or not await self.can_view_suggestion(root.id):
            return NO_ACCESS
        status = await self.session.scalar(
            select(Suggestion.status).where(Suggestion.post_id == root.id)
        )
        return ChannelAccess(read=True, write=False, reply_read=True, reply_write=status != "done")

    async def is_edoc_manager(self) -> bool:
        """결재 관리자. 양식을 관리할 뿐 문서를 볼 권한은 생기지 않는다."""
        if self._edoc_manager is None:
            self._edoc_manager = self.is_system_admin or (
                self.user.status == "active"
                and await self.session.get(EdocManager, self.user.id) is not None
            )
        return self._edoc_manager

    async def edoc_access(self, root_post_id: int) -> ChannelAccess:
        """참여자만 본다. 양식이 열람 범위를 넓혔으면 승인된 뒤 그 범위의 사람도 읽는다."""
        edoc = await self.session.get(Edoc, root_post_id)
        if edoc is None or self.user.status != "active":
            return NO_ACCESS
        if self.user.id in await edoc_participants(self.session, root_post_id):
            return ChannelAccess(
                read=True,
                reply_read=True,
                reply_write=await edoc_is_open(self.session, edoc),
            )
        if edoc.status != "approved" or edoc.visibility == "participants":
            return NO_ACCESS
        if edoc.visibility == "department":
            member = await self.session.get(UserDepartment, (self.user.id, edoc.department_id or 0))
            if member is None:
                return NO_ACCESS
        # observer로 두어 반응 같은 참여는 막고 읽기만 준다.
        return ChannelAccess(read=True, reply_read=True, observer=True)

    async def managed_group_ids(self) -> set[int]:
        await self._load()
        return self._managed

    async def is_manager(self, channel: Channel) -> bool:
        """채널은 그룹 관리자만 관리한다. 시스템 관리자의 권한은 그룹 단위에서 끝난다."""
        return channel.group_id in await self.managed_group_ids()
