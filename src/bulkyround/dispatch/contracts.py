"""批量收运调度（M8）。

街区调度员通过既有批量查询接口（``POST /api/find-pickup/batch``）拿到每户在同一份
生效车表上的稀疏召回与排位，本模块在其之上做整批联合派车：

* 每户只在业务裁决允许的候选车次（``allowed``，已按到达/完工先后排位）中选择；
* 同一车次多户的重量、容积合计不得超过车表公布的剩余运力；
* 同一车次按站点顺序顺接作业，末单完工不得晚于该车次收工时刻（半开窗口）；
* 已有预约占用的时段只能顺移避开，封车（block）车次根本不进入候选；
* 目标优先级：先最大化可承诺户数，再优先保住只有一个可选车次的邻户，
  随后尽量沿用每户排名最靠前的车次、减少换车等待，最后用确定的键序消歧。

车表发布切换或回滚后，整批的召回、排位与派车都只使用 ``QuerySession`` 启动时
锁定的那一份 ``Edition``，因此一批之内不会混用两个版号。
"""

# 派车结论（单户视角）
OUTCOME_PROMISED = 'DISPATCH_PROMISED'        # 沿用排名第 1 的车次
OUTCOME_REASSIGNED = 'DISPATCH_REASSIGNED'  # 改派到排名更靠后的备选车次
OUTCOME_UNASSIGNED = 'DISPATCH_UNASSIGNED'   # 本批无法承诺，留空

# 留空/受阻原因码。底层规则码与 lift_constraints 保持同一套词汇，
# 调度层新增的联合约束使用 DISPATCH_* 码。
REASON_NO_RANKED_TRUCK = 'NO_RANKED_TRUCK'
REASON_CAPACITY = 'VEHICLE_CAPACITY_EXCEEDED'
REASON_DEADLINE = 'LOADING_EXCEEDS_PICKUP_WINDOW'
REASON_SLOT = 'OCCUPIED_SLOT'
REASON_NO_FEASIBLE = 'DISPATCH_NO_FEASIBLE_TRUCK'

ENGINE = 'bulkyround.dispatch/1'

# 批量上限与 SPEC 中批量查询上限保持一致。
MAX_BATCH = 24

# 浮点容量比较容差：车表数值来自 JSON，求和可能产生二进制尾差。
CAPACITY_EPS = 1e-6


def handling_minutes(floor, volume_l):
    """与 ``lift_constraints.constraints_rules.evaluate`` 完全一致的作业时长公式。

    ``floor`` 必须是已扣除电梯/路边交付情形后的有效楼层。
    """
    return 6 + max(0, int(floor)) * 2 + (int(volume_l) + 130 - 1) // 130


def overlaps(start, end, slot_start, slot_end):
    """左闭右开区间相交判定；端点相接不算占用。"""
    return start < slot_end and end > slot_start
