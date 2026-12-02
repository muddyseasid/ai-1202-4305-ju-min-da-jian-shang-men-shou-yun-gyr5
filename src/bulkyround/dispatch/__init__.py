"""批量收运联合调度（M8）：整批稀疏召回排位之上的可承诺时窗排定。"""

from .contracts import (ENGINE, MAX_BATCH, OUTCOME_PROMISED, OUTCOME_REASSIGNED,
                        OUTCOME_UNASSIGNED, REASON_CAPACITY, REASON_DEADLINE,
                        REASON_NO_FEASIBLE, REASON_NO_RANKED_TRUCK,
                        handling_minutes)
from .planner import Plan, solve
from .service import plan_dispatch, plan_from_bundles, render_plan

__all__ = [
    'ENGINE', 'MAX_BATCH',
    'OUTCOME_PROMISED', 'OUTCOME_REASSIGNED', 'OUTCOME_UNASSIGNED',
    'REASON_CAPACITY', 'REASON_DEADLINE', 'REASON_NO_FEASIBLE', 'REASON_NO_RANKED_TRUCK',
    'handling_minutes', 'Plan', 'solve',
    'plan_dispatch', 'plan_from_bundles', 'render_plan',
]
