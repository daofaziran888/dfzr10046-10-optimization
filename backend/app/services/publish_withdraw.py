"""发布撤回的跨模块资格判定：发布页与快照页共用同一份规则。

核心约束（交班场景）：
- 撤回确认是「受理 → 复核 → 生效」两段式，任何阶段都只在批次行上落状态，
  不直接改发布版本，避免两个人各撤各的版本。
- 快照补发待办必须由复核人（接班人）复核完成后才允许跨模块产生。
- 每一份撤回确认绑定当时的发布版本与门禁令牌（publish_token），
  发布版本一旦被另一位合法人员先撤走，令牌失效，后来者不得误撤另一版本。
- 旧版本已进入撤回确认时，同一维度的其它发布申请一律阻塞受理，直到本次确认结案。

所有状态流转只在这里发生，路由层和服务层只读取判定结果。
"""
from __future__ import annotations

from typing import Any

from app.store import store

CONFIRM_TABLE = "publish_withdraw_confirm"
SNAPSHOT_TODO_TABLE = "dim_publish_snapshot_todo"

# 撤回确认的受理状态；生效后不可再改，历史记录保持可回查。
STATE_PENDING_REVIEW = "待复核"
STATE_CONFIRMED = "已复核"
STATE_REJECTED = "复核驳回"
STATE_WITHDRAWN = "已撤回"

# 撤回确认允许绑定的发布状态：只有已发布/发布中的版本才谈得上撤回。
WITHDRAWABLE_PUBLISH_STATUSES = {"已发布", "发布中"}


class WithdrawDecision:
    """一次撤回资格判定的结果，供发布页和快照页共用。"""

    def __init__(
        self,
        *,
        allowed: bool,
        code: str,
        message: str,
        publish: dict[str, Any] | None = None,
        confirm: dict[str, Any] | None = None,
        blocking: dict[str, Any] | None = None,
    ) -> None:
        self.allowed = allowed
        self.code = code
        self.message = message
        self.publish = publish
        self.confirm = confirm
        self.blocking = blocking

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "message": self.message,
            "publish": self.publish,
            "confirm": self.confirm,
            "blocking": self.blocking,
            "revision": store.revision,
        }


def _find_publish(publish_no: str) -> dict[str, Any] | None:
    for row in store.rows("dim_publish"):
        if str(row.get("发布编号")) == publish_no:
            return row
    return None


def _confirms_for_publish(publish_no: str) -> list[dict[str, Any]]:
    return [
        row for row in store.rows(CONFIRM_TABLE)
        if str(row.get("发布编号")) == publish_no
    ]


def _active_confirm(publish_no: str) -> dict[str, Any] | None:
    for row in _confirms_for_publish(publish_no):
        if row.get("status") in (STATE_PENDING_REVIEW, STATE_CONFIRMED):
            return row
    return None


def open_confirms_for_dim(dim_name: str, *, exclude_publish: str | None = None) -> dict[str, Any] | None:
    """同一维度下尚未结案的撤回确认（跨版本），用于阻塞其它发布申请。"""
    for row in store.rows(CONFIRM_TABLE):
        if row.get("所属维度") != dim_name:
            continue
        if exclude_publish is not None and str(row.get("发布编号")) == exclude_publish:
            continue
        if row.get("status") == STATE_PENDING_REVIEW:
            return row
    return None


def publish_token(publish: dict[str, Any]) -> str:
    """发布版本的当前门禁令牌：版本一旦被撤回/被确认，令牌就不再匹配。

    历史撤回记录（没有确认批次的老数据）仍按发布行自身的 status 判定，
    保证原发布记录始终可回查、不会因为缺字段被当成可撤回。
    """
    publish_no = str(publish.get("发布编号"))
    status = str(publish.get("status"))
    confirm = _active_confirm(publish_no)
    seal = "sealed" if status in ("已发布", "发布中") else f"closed:{status}"
    return f"{publish_no}|{status}|{seal}|{confirm.get('确认编号') if confirm else '-'}"


def judge_withdraw(
    publish_no: str,
    *,
    operator: str,
    role: str,
    revision: int | None,
    token: str | None,
) -> WithdrawDecision:
    """撤回资格判定：发布页与快照页共用的唯一入口。"""
    publish = _find_publish(publish_no)
    if publish is None:
        return WithdrawDecision(
            allowed=False, code="PUBLISH_NOT_FOUND",
            message=f"发布 {publish_no} 不存在或已归档",
        )

    status = str(publish.get("status"))
    if status not in WITHDRAWABLE_PUBLISH_STATUSES:
        return WithdrawDecision(
            allowed=False, code="PUBLISH_NOT_WITHDRAWABLE",
            message=(
                f"发布 {publish_no} 当前状态为 {status}，"
                f"只有已发布/发布中的版本可以撤回"
            ),
            publish=dict(publish),
        )

    confirm = _active_confirm(publish_no)
    if confirm is not None and confirm.get("status") == STATE_CONFIRMED:
        return WithdrawDecision(
            allowed=False, code="ALREADY_CONFIRMED",
            message=(
                f"发布 {publish_no} 的撤回确认 {confirm.get('确认编号')} 已复核，"
                f"只能在致谢生效前保持只读"
            ),
            publish=dict(publish), confirm=dict(confirm),
        )

    blocking = open_confirms_for_dim(
        str(publish.get("所属维度")), exclude_publish=publish_no,
    )
    if blocking is not None:
        return WithdrawDecision(
            allowed=False, code="BLOCKED_BY_DIM_WITHdraw",
            message=(
                f"维度 {publish.get('所属维度')} 的 {blocking.get('发布版本')} 已进入撤回确认 "
                f"{blocking.get('确认编号')}（{blocking.get('status')}），"
                f"本次发布申请需等该撤回结案或改走同一确认"
            ),
            publish=dict(publish), blocking=dict(blocking),
        )

    if operator != confirm.get("受理人") if confirm else False:
        return WithdrawDecision(
            allowed=False, code="OWNER_MISMATCH",
            message=(
                f"撤回确认 {confirm.get('确认编号')} 由 {confirm.get('受理人')} 受理，"
                f"{operator} 只能复核或只读查看"
            ),
            publish=dict(publish), confirm=dict(confirm),
        )

    if revision is not None and int(revision) != store.revision:
        return WithdrawDecision(
            allowed=False, code="STALE_REVISION",
            message=(
                f"页面起草时版本 r{revision} 已过期，当前有效处分 r{store.revision}，"
                f"请刷新后按最新版本重新预填"
            ),
            publish=dict(publish), confirm=dict(confirm) if confirm else None,
        )

    if token is not None and token != publish_token(publish):
        return WithdrawDecision(
            allowed=False, code="VERSION_MISMATCH",
            message=(
                f"发布 {publish_no} 的门禁令牌已变化（版本可能已被他人撤回或替换），"
                f"不得按旧预填误撤这一版本"
            ),
            publish=dict(publish), confirm=dict(confirm) if confirm else None,
        )

    if confirm is not None and confirm.get("status") == STATE_PENDING_REVIEW \
            and role != "publisher":
        return WithdrawDecision(
            allowed=False, code="NEED_HANDOVER",
            message=(
                f"撤回确认 {confirm.get('确认编号')} 已由 {confirm.get('受理人')} 预填提交，"
                f"待接班复核人复核后跨模块补发快照待办；{operator} 只能只读查看"
            ),
            publish=dict(publish), confirm=dict(confirm),
        )

    return WithdrawDecision(
        allowed=True, code="OK",
        message=f"发布 {publish_no} 具备撤回资格",
        publish=dict(publish), confirm=dict(confirm) if confirm else None,
    )


def draft_confirm(
    publish_no: str,
    *,
    note: str,
    operator: str,
    shift: str,
    revision: int | None,
    token: str | None,
) -> tuple[WithdrawDecision, dict[str, Any] | None]:
    """发布人本班起草撤回说明：只登记确认批次，不动发布版本。"""
    decision = judge_withdraw(
        publish_no, operator=operator, role="publisher",
        revision=revision, token=token,
    )
    if not decision.allowed:
        return decision, None

    rows = store.rows(CONFIRM_TABLE)
    existing = _active_confirm(publish_no)
    if existing is not None:
        return (
            WithdrawDecision(
                allowed=False, code="CONFIRM_DUPLICATED",
                message=(
                    f"发布 {publish_no} 已在撤回确认 {existing.get('确认编号')} 中，"
                    f"不得重复核对"
                ),
                publish=dict(decision.publish or {}), confirm=dict(existing),
            ),
            None,
        )

    confirm_no = f"WCF-{publish_no.replace('PUB-', '')}-{len(rows) + 1:02d}"
    entry = {
        "确认编号": confirm_no,
        "发布编号": publish_no,
        "所属维度": (decision.publish or {}).get("所属维度", ""),
        "发布版本": (decision.publish or {}).get("发布版本", ""),
        "撤回说明": note.strip() or "本班预填撤回说明",
        "受理人": operator,
        "受理班次": shift,
        "复核人": "",
        "复核时间": "",
        "复核结论": "",
        "创建于": "2026-11-26",
        "门禁令牌": publish_token(decision.publish or {}),
        "有效处分": store.revision,
        "status": STATE_PENDING_REVIEW,
        "pending": True,
        "abnormal": False,
    }
    entry["id"] = max((int(r.get("id", 0)) for r in rows), default=0) + 1
    rows.append(entry)
    store.bump_revision()
    return (
        WithdrawDecision(
            allowed=True, code="DRAFTED",
            message=f"撤回说明已预填到确认 {confirm_no}，待复核人复核",
            publish=dict(decision.publish or {}), confirm=dict(entry),
        ),
        entry,
    )


def review_confirm(
    confirm_no: str,
    *,
    operator: str,
    verdict: str,
    note: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    """接班复核：复核人确认后才把撤回落到发布版本，并跨模块补发快照待办。"""
    rows = store.rows(CONFIRM_TABLE)
    confirm = next((r for r in rows if str(r.get("确认编号")) == confirm_no), None)
    if confirm is None:
        return False, f"撤回确认 {confirm_no} 不存在", None

    if operator == confirm.get("受理人"):
        return False, (
            f"撤回确认 {confirm_no} 由 {operator} 本人受理，"
            f"接班复核须由另一位合法人员完成"
        ), None

    if confirm.get("status") != STATE_PENDING_REVIEW:
        return False, (
            f"撤回确认 {confirm_no} 当前状态 {confirm.get('status')}，不可重复复核"
        ), None

    if verdict not in ("确认撤回", "驳回撤回"):
        return False, f"复核结论 {verdict} 无效", None

    publish = _find_publish(str(confirm.get("发布编号")))
    if publish is None:
        return False, f"发布 {confirm.get('发布编号')} 不存在，无法复核", None

    if publish_token(publish) != confirm.get("门禁令牌"):
        return False, (
            f"发布 {publish.get('发布编号')} 的门禁令牌已变化，"
            f"版本已被他人撤回或替换，确认 {confirm_no} 不得误撤另一版本"
        ), None

    if verdict == "驳回撤回":
        confirm["status"] = STATE_REJECTED
        confirm["复核人"] = operator
        confirm["复核时间"] = "2026-11-26"
        confirm["复核结论"] = "驳回撤回"
        confirm["复核意见"] = note.strip()
        confirm["pending"] = False
        store.bump_revision()
        return True, f"撤回确认 {confirm_no} 已驳回，发布保持原状态", confirm

    # 确认撤回：发布行落状态，撤回确认结案。
    publish["status"] = "已撤回"
    publish["pending"] = False
    if confirm.get("下游引用数") is not None:
        publish["下游引用数"] = "0"
    confirm["status"] = STATE_CONFIRMED
    confirm["复核人"] = operator
    confirm["复核时间"] = "2026-11-26"
    confirm["复核结论"] = "确认撤回"
    confirm["复核意见"] = note.strip()
    confirm["pending"] = False

    # 复核完成后才跨模块补发快照待办：同一维度的快照操作者据此判断旧版撤回已结案。
    todo_rows = store.rows(SNAPSHOT_TODO_TABLE)
    dim_name = str(publish.get("所属维度"))
    existing_todo = next(
        (t for t in todo_rows
         if t.get("所属维度") == dim_name
         and t.get("来源确认") == confirm_no),
        None,
    )
    if existing_todo is None:
        todo = {
            "待办编号": f"SNPT-{confirm_no}",
            "来源确认": confirm_no,
            "发布编号": str(publish.get("发布编号")),
            "所属维度": dim_name,
            "发布版本": str(publish.get("发布版本")),
            "发布状态": publish.get("status"),
            "要求": f"维度 {dim_name} 版本 {publish.get('发布版本')} 已撤回，请同步失效对应快照引用",
            "复核人": operator,
            "复核时间": "2026-11-26",
            "status": "待补发",
            "pending": True,
            "abnormal": False,
        }
        todo["id"] = max((int(t.get("id", 0)) for t in todo_rows), default=0) + 1
        todo_rows.append(todo)

    store.bump_revision()
    return True, f"撤回确认 {confirm_no} 已复核，发布 {publish.get('发布编号')} 已撤回，快照待办已补发", confirm


def snapshot_gate(dim_name: str, publish_no: str) -> dict[str, Any]:
    """快照页只读门禁：告诉快照操作者旧版撤回受理状态，以及先前发布申请能否完成。"""
    publish = _find_publish(publish_no)
    if publish is None:
        return {
            "ok": False, "state": "UNKNOWN",
            "message": f"发布 {publish_no} 不存在或已归档",
            "revision": store.revision,
        }

    blocking = open_confirms_for_dim(dim_name, exclude_publish=publish_no)
    own_confirm = _active_confirm(publish_no)
    if own_confirm is not None and own_confirm.get("status") == STATE_CONFIRMED:
        return {
            "ok": True, "state": "WITHDRAWN_SETTLED",
            "message": (
                f"维度 {dim_name} 的 {own_confirm.get('发布版本')} 撤回已复核结案，"
                f"快照待办由 {own_confirm.get('复核人')} 补发，本次快照可继续按已撤回版本处理"
            ),
            "publish": dict(publish), "confirm": dict(own_confirm),
            "revision": store.revision,
        }
    if blocking is not None:
        return {
            "ok": True, "state": "AWAIT_WITHDAWAL_CLOSE",
            "message": (
                f"维度 {dim_name} 的 {blocking.get('发布版本')} 已进入撤回确认 "
                f"{blocking.get('确认编号')}（{blocking.get('status')}），"
                f"本次发布申请需等本次撤回结案后才能完成"
            ),
            "publish": dict(publish), "blocking": dict(blocking),
            "revision": store.revision,
        }
    if own_confirm is not None and own_confirm.get("status") == STATE_PENDING_REVIEW:
        return {
            "ok": True, "state": "SAME_VERSION_PENDING",
            "message": (
                f"本次发布 {publish_no} 已在撤回确认 {own_confirm.get('确认编号')} 中，"
                f"受理人 {own_confirm.get('受理人')}，待复核人复核后补发快照待办"
            ),
            "publish": dict(publish), "confirm": dict(own_confirm),
            "revision": store.revision,
        }
    return {
        "ok": True, "state": "CLEAR",
        "message": f"维度 {dim_name} 无未结案的撤回确认，本次快照可按当前有效版本处理",
        "publish": dict(publish),
        "revision": store.revision,
    }
