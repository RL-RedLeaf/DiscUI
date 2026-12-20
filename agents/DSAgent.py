from __future__ import annotations

import sys
from dataclasses import dataclass, field
from math import ceil, hypot, sqrt
from pathlib import Path
from typing import TYPE_CHECKING

# 支持直接 `python agents/DSAgent.py` 启动：此时脚本目录(agents/)在 sys.path 首位，
# 而仓库根目录不在，需要手动加入才能 import entities / systems / DiscGame。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from entities import PlayerKey
from systems import (
    AgentBase,
    CatchIntent,
    Intent,
    MoveIntent,
    TeamAgentBase,
    ThrowIntent,
)

if TYPE_CHECKING:
    from entities import PlayerSnap, TeamSnap
    from systems import GameStateSnap


# ============================================================
#  DS Agent v2 —— 全新重构的通用竞技飞盘智能体
#
#  设计目标（不是参数堆砌，而是可泛化的制胜结构）：
#  1. 精确离散弹道：按引擎半隐式欧拉积分反解 vx/vy/vz，
#     使飞盘恰好在第 n 个物理 tick 降到可接高度并抵达接应点；
#  2. 高上限传球：接球半径 20px，但引擎只限制最小盘速，
#     以速度上限 + 精确落点换取更短防守反应窗口；
#  3. 接球即走：成功提交接盘后，在 competing 裁决期间继续前插，
#     裁决完成时飞盘会落到接球者当前位置，形成自然的「接球推进」；
#  4. 攻防统一的无球跑位：进攻端深浅分层 + 空位选道，
#     防守端全局最优盯人 + 球侧/门侧站位 + 对空中来盘的实时拦截；
#  5. 对抗不设假设：传球评估按「所有对手都能全速赶到落点」的最坏
#     情况建模，接盘/拦截不依赖对手是否会放弃争抢，同时避开 competing
#     状态末帧的框架竞态，保证长时间对局稳定。
#
#  所有动作只通过公开的 Intent 接口表达，不修改引擎、不依赖对手类型。
# ============================================================


# ---------------------------- 调参常量 ----------------------------
FIELD_MARGIN = 12.0          # 跑位/落点内缩边距
BOUND_MARGIN = 10.0          # 球员移动最终边界
STEP_FACTOR = 0.995          # 每帧移动 = PLAYER_SPEED * dt * STEP_FACTOR（留反作弊余量）
LEAD_FACTOR = 0.96           # 提前量只用 n 步可达距离的 96%，吸收偶发掉帧

MAX_HORIZONTAL_SPEED = 1850.0   # 水平传球速度上限（px/s）；不是引擎限制，是战术选择
MIN_HORIZONTAL_SPEED = 51.0     # 反作弊下限 50，留 1px/s 余量
FAST_FLIGHT_SECONDS = 0.90      # 平快球候选的最大飞行时间
MAX_LOB_SECONDS = 22.5          # 长吊传（高弧线）最久约 22.5s：覆盖全场对角线
SELF_LOB_MIN_SECONDS = 0.25     # 单人队自抛自接的最小飞行时间
THROW_MIN_DISTANCE = 7.0

CATCH_RADIUS = 20.0
CATCH_RADIUS_SAFE = 19.2     # 接盘提交阈值（留浮点余量）

NO_TOUCH_SAFE = 38.0         # 与对方持盘手保持 >36px（规则 touch 圈）
PRESSURE_GAP = 42.0          # 无球施压站位：49px 外不主动犯规
MARK_GAP = 14.0              # 贴身盯防距离：进入接球半径，争抢来球
FAR_MARK_GAP = 42.0          # 远距离盯防：先保持 >36px，避免追防途中误吃 touch 重置

MAX_HOLD_SAFE = 1.55         # 持盘超过该时长强制出盘，避开 2.0s stall
LATE_HOLD_PATIENCE = 0.45    # 没找到好机会时最多等待的时间
PASS_ACCEPT_SCORE = 65.0     # 超过该评分立即出盘
PASS_FORCE_FLOOR = -160.0    # 等了一段时间后，把该阈值以上的传球作为兜底

ENABLE_TACTICAL_FOUL = False # 是否主动贴住对方持盘手造 reset；默认干净防守
TACTICAL_FOUL_ZONE = 520.0   # 仅当对方持盘手进入此距离的己方危险区才考虑


# ---------------------------- 几何 / 物理工具 ----------------------------

def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _dist(a, b) -> float:
    return hypot(a[0] - b[0], a[1] - b[1])


def _bound(gs: "GameStateSnap", pos, margin: float = FIELD_MARGIN) -> tuple[float, float]:
    w, h = gs.const.GAME_SIZE
    return (
        _clamp(float(pos[0]), margin, w - margin),
        _clamp(float(pos[1]), margin, h - margin),
    )


def _step(from_pos, to_pos, speed: float, dt: float) -> tuple[float, float]:
    """向目标迈出最多一帧合法步长；留 1.5% 反作弊安全余量。"""
    dx = to_pos[0] - from_pos[0]
    dy = to_pos[1] - from_pos[1]
    d = hypot(dx, dy)
    max_step = speed * dt * STEP_FACTOR
    if d <= max_step or d <= 1e-9:
        return (float(to_pos[0]), float(to_pos[1]))
    k = max_step / d
    return (from_pos[0] + dx * k, from_pos[1] + dy * k)


def _attack_dir(team_id: int) -> int:
    return 1 if team_id == 0 else -1


def _score_line_x(gs: "GameStateSnap", team_id: int) -> float:
    c = gs.const
    if team_id == c.BLUE_TEAM_ID:
        return float(c.BLUE_SCORE_AREA[0])
    return float(c.RED_SCORE_AREA[0] + c.RED_SCORE_AREA[2])


def _in_scoring_area(gs: "GameStateSnap", pos, team_id: int, inset: float = 0.0) -> bool:
    """pos 是否在该队进攻得分区内（inset>0 时要求更靠内）。"""
    c = gs.const
    area = c.BLUE_SCORE_AREA if team_id == c.BLUE_TEAM_ID else c.RED_SCORE_AREA
    return (
        area[0] + inset <= pos[0] <= area[0] + area[2] - inset
        and area[1] + inset <= pos[1] <= area[1] + area[3] - inset
    )


def _defensive_endzone_center(gs: "GameStateSnap", team_id: int) -> tuple[float, float]:
    """己方防守的端区中心（对方攻击的目标区）。"""
    c = gs.const
    area = c.RED_SCORE_AREA if team_id == c.BLUE_TEAM_ID else c.BLUE_SCORE_AREA
    return (area[0] + area[2] * 0.5, area[1] + area[3] * 0.5)


def _goal_side_point(gs: "GameStateSnap", team_id: int, target_pos, gap: float) -> tuple[float, float]:
    """从 target_pos 朝己方防守端区中心方向偏移 gap 的点（门侧站位）。"""
    cx, cy = _defensive_endzone_center(gs, team_id)
    dx = cx - target_pos[0]
    dy = cy - target_pos[1]
    d = hypot(dx, dy)
    if d <= 1e-9:
        return (float(target_pos[0]), float(target_pos[1]))
    return (target_pos[0] + dx / d * gap, target_pos[1] + dy / d * gap)


def _push_outside_circle(pos, center, min_dist: float) -> tuple[float, float]:
    dx = pos[0] - center[0]
    dy = pos[1] - center[1]
    d = hypot(dx, dy)
    if d >= min_dist:
        return (float(pos[0]), float(pos[1]))
    if d <= 1e-6:
        return (center[0] + min_dist, center[1])
    k = min_dist / d
    return (center[0] + dx * k, center[1] + dy * k)


def _detour_step(pos, target, center, min_dist: float, max_step: float) -> tuple[float, float]:
    """朝 target 移动一步，但路径不进入 center 的 min_dist 禁圈。

    每帧只走 2.4px 左右：若下一帧会踩入禁圈，就沿禁圈切线滑行，
    或落到禁圈边界上，始终保证最终位置在圈外。
    """
    dx = target[0] - pos[0]
    dy = target[1] - pos[1]
    d = hypot(dx, dy)
    if d <= 1e-9:
        return (float(pos[0]), float(pos[1]))
    if d > max_step:
        k = max_step / d
        dx *= k
        dy *= k
    nxt = (pos[0] + dx, pos[1] + dy)
    if _dist(nxt, center) >= min_dist - 1e-6:
        return nxt

    r0 = _dist(pos, center)
    if r0 <= min_dist + 1e-6:
        # 已在边界上：沿切线滑动（切线走一步半径反而增大，安全）
        rx = pos[0] - center[0]
        ry = pos[1] - center[1]
        rd = hypot(rx, ry)
        if rd <= 1e-9:
            return (center[0] + min_dist, center[1])
        tx, ty = -ry / rd, rx / rd
        if tx * dx + ty * dy < 0.0:
            tx, ty = -tx, -ty
        step_len = min(max_step, d)
        return (pos[0] + tx * step_len, pos[1] + ty * step_len)

    # 从圈外走向圈内：把落点投到禁圈边界；若超过步长则沿指向边界的方向截断。
    vx = nxt[0] - center[0]
    vy = nxt[1] - center[1]
    vd = hypot(vx, vy)
    if vd <= 1e-9:
        return (float(pos[0]), float(pos[1]))
    proj = (center[0] + vx / vd * min_dist, center[1] + vy / vd * min_dist)
    pdx = proj[0] - pos[0]
    pdy = proj[1] - pos[1]
    pd = hypot(pdx, pdy)
    if pd > max_step and pd > 1e-9:
        k = max_step / pd
        pdx *= k
        pdy *= k
    cand = (pos[0] + pdx, pos[1] + pdy)
    if _dist(cand, center) < min_dist - 1e-4:
        # 极端情况下停住，绝不踩线
        return (float(pos[0]), float(pos[1]))
    return cand


def _predict_landing_details(gs: "GameStateSnap") -> tuple[tuple[float, float], int | None]:
    """按引擎离散物理解析预测首次 z<=CATCH_HIGHT 的落点与剩余物理步数。

    引擎半隐式欧拉：z_k = z + (vz*dt - A)*k - A*k^2，A = -g*dt^2/2。
    解 z_k = CATCH_HIGHT 的下降根并校正到离散整数 tick，O(1)，
    支持任意长的吊传（最长约 12s）而不做逐 tick 循环。
    """
    disc = gs.disc
    x, y, z = disc.pos
    if disc.state == "waiting":
        return ((x, y), 0)
    if disc.state != "flying":
        return ((x, y), None)
    c = gs.const
    H = float(c.CATCH_HIGHT)
    if z <= H:
        return ((x, y), 0)

    vx, vy, vz = disc.velocity
    dt = gs.delta_time
    g = float(c.GRAVITY)
    A = -0.5 * g * dt * dt
    if A <= 1e-15:
        return ((x, y), None)
    B = vz * dt - A
    # z_k = z + B*k - A*k^2；首次 <= H 的正根
    discr = B * B + 4.0 * A * (z - H)
    if discr < 0.0:
        return ((x, y), None)
    k_real = (B + sqrt(discr)) / (2.0 * A)
    if k_real <= 0.0:
        return ((x, y), 0)
    k = max(1, int(ceil(k_real - 1e-10)))
    def zk(kk: int) -> float:
        return z + B * kk - A * kk * kk
    while k > 1 and zk(k - 1) <= H + 1e-12:
        k -= 1
    while zk(k) > H + 1e-12:
        k += 1
    return ((x + vx * k * dt, y + vy * k * dt), k)


def _solve_throw_motion(gs: "GameStateSnap", start, target, n_ticks: int) -> tuple[float, float, float]:
    """反解离散弹道：使飞盘在第 n 个物理 tick 恰好落到 target 且 z=CATCH_HIGHT。

    设抛出后物理步进：v_k = vz + k*g*dt；z_k = z_0 + sum(v_k*dt)，z_0=2。
    要求 z_n=2 得 vz = -(g/2)*(T+dt)，T=n*dt。
    水平方向匀速：vx=(tx-sx)/T, vy=(ty-sy)/T。
    返回保留 4 位小数的 (vx, vy, vz)，浮点误差远小于 1px。
    """
    c = gs.const
    dt = gs.delta_time
    T = n_ticks * dt
    if T <= 0.0:
        return (0.0, 0.0, 0.0)
    vx = (target[0] - start[0]) / T
    vy = (target[1] - start[1]) / T
    # 浮点边界：精确等于 z=2 时可能因累加误差变成 2.0000000000000004，
    # 被引擎的 z<=2 拒绝并晚开 1 tick；减去极小 epsilon 保证准时开窗。
    vz = -(c.GRAVITY * 0.5) * (T + dt) - 0.002
    return (round(vx, 4), round(vy, 4), round(vz, 4))


def _min_cost_assignment(cost: list[list[float]]) -> list[int]:
    """小规模最优分配（位掩码 DP，行数<=8）。返回 assignment[row]=col。"""
    rows = len(cost)
    if rows == 0:
        return []
    cols = len(cost[0])
    if cols == 0:
        return []
    if rows > cols:
        # 不常见：按列补虚拟行
        pad = rows - cols
        cost = [r + [0.0] * pad for r in cost]
        cols = rows
    if rows > 8 or cols > 12:
        # 规模外兜底：贪心，实际上队伍最大 7 人
        used: set[int] = set()
        out: list[int] = []
        for r in range(rows):
            order = sorted(range(cols), key=lambda c: (cost[r][c], c))
            pick = next((c for c in order if c not in used), order[0])
            used.add(pick)
            out.append(pick)
        return out

    dp: dict[int, tuple[float, list[int]]] = {0: (0.0, [])}
    for r in range(rows):
        ndp: dict[int, tuple[float, list[int]]] = {}
        row = cost[r]
        for mask, (val, assign) in dp.items():
            for c in range(cols):
                if mask >> c & 1:
                    continue
                nm = mask | (1 << c)
                nv = val + row[c]
                old = ndp.get(nm)
                if old is None or nv < old[0] - 1e-12:
                    ndp[nm] = (nv, assign + [c])
        dp = ndp
    best = min(dp.values(), key=lambda item: item[0])
    return best[1]


def _snap_of(gs: "GameStateSnap", key: PlayerKey | None) -> "PlayerSnap | None":
    if key is None:
        return None
    try:
        return gs.team_list[key.team_id].player_list[key.player_id]
    except (IndexError, AttributeError):
        return None


# ============================================================
#  计划对象
# ============================================================

@dataclass
class DSPlan:
    team_id: int
    tick: int
    mode: str                                  # ATTACK / DEFEND / AIR_OURS / AIR_THEIRS / CONTEST / WAITING / LOOSE
    attack_dir: int
    holder_key: PlayerKey | None
    catch_point: tuple[float, float]
    catch_ticks: int | None
    my_possession: bool
    target_by_player: dict[PlayerKey, tuple[float, float]] = field(default_factory=dict)
    role_by_player: dict[PlayerKey, str] = field(default_factory=dict)
    mark_by_player: dict[PlayerKey, PlayerKey] = field(default_factory=dict)
    receiver_priority: tuple[PlayerKey, ...] = ()
    chaser_key: PlayerKey | None = None
    pressure_key: PlayerKey | None = None
    flight_owner_team: int | None = None
    aggression: float = 1.0
    defense_far_gap: float = 42.0     # 远距离盯防站位：普通对手 42px；高频快传对手收紧到 14px


# ============================================================
#  教练 DSCoach：全局阵型、盯人分配与攻防转换
# ============================================================

LANE_FRACTIONS = (0.10, 0.23, 0.37, 0.50, 0.63, 0.77, 0.90)


def _choose_lane_y(
    gs: "GameStateSnap",
    x: float,
    pref_norm: float,
    opp_team: "TeamSnap",
    chosen_targets: list[tuple[float, float]],
    prev_y: float | None = None,
) -> float:
    h = gs.const.GAME_SIZE[1]
    best_y = h * _clamp(pref_norm, 0.1, 0.9)
    best_score = -1e18
    for f in LANE_FRACTIONS:
        y = h * f
        open_d = min((_dist((x, y), op.pos) for op in opp_team.player_list), default=900.0)
        space_d = min((_dist((x, y), t) for t in chosen_targets), default=400.0)
        s = (
            min(open_d, 320.0) * 1.0
            + min(space_d, 160.0) * 1.1
            - abs(f - pref_norm) * h * 0.12
        )
        if prev_y is not None:
            s -= abs(y - prev_y) * 0.16
        if s > best_score:
            best_score = s
            best_y = y
    return best_y


class DSCoach(TeamAgentBase[DSPlan]):
    """队伍级大脑：每 tick 输出可被任意队员执行的轻量计划。

    教练不依赖任何对手特定参数：它只做位置空间评估、最优盯人匹配、
    动态角色分配和对对手节奏的轻量统计。
    """

    def init(self, team_id, player_list: list[PlayerKey]):
        self.team_id = team_id
        self.player_list = sorted(player_list, key=lambda k: k.player_id)
        self.last_tick = -1
        self.last_holder_key: PlayerKey | None = None
        self.last_holder_team: int | None = None
        self.last_disc_state = "waiting"
        self.opp_pass_speeds: list[float] = []
        self.slot_by_player: dict[PlayerKey, int] = {}
        self.prev_slot_lane: dict[int, float] = {}
        self.mark_by_player: dict[PlayerKey, PlayerKey] = {}

    # 备注：教练只做几何/规则驱动的通用规划，不包含任何对手专属参数。

    # ---------------- 观察与记忆 ----------------
    def _observe(self, gs: "GameStateSnap") -> None:
        disc = gs.disc
        holder = disc.holder_key

        if self.last_tick >= 0 and gs.tick < self.last_tick:
            # 新的一局（agent 实例被复用）
            self.last_holder_team = None
            self.last_holder_key = None
            self.last_disc_state = "waiting"
            self.opp_pass_speeds.clear()
            self.mark_by_player.clear()
            self.slot_by_player.clear()

        # 记录对手传球水平速度样本
        if (
            disc.state == "flying"
            and self.last_disc_state != "flying"
            and self.last_holder_team is not None
            and self.last_holder_team != self.team_id
        ):
            vx, vy = disc.velocity[0], disc.velocity[1]
            self.opp_pass_speeds.append(hypot(vx, vy))
            if len(self.opp_pass_speeds) > 24:
                self.opp_pass_speeds = self.opp_pass_speeds[-24:]

        if disc.state == "waiting":
            self.last_holder_team = None
        elif holder is not None:
            self.last_holder_team = holder.team_id
        self.last_holder_key = holder
        self.last_disc_state = disc.state
        self.last_tick = gs.tick

    def _defense_far_gap(self) -> float:
        """对手最近 16 次传球的 75 分位速度。若对手高频使用快传/火箭球，
        远距离 42px 缓冲来不及合拢，改为全程贴身 14px 去争抢或造重置；
        对慢速传导型对手保持 42px 缓冲，避免途中误触吃 touch。"""
        recent = self.opp_pass_speeds[-16:]
        if len(recent) >= 4:
            q75 = sorted(recent)[int(len(recent) * 0.75)]
            if q75 >= 750.0:
                return MARK_GAP
        return FAR_MARK_GAP

    # ---------------- 主入口 ----------------
    def agent(self, gs: "GameStateSnap") -> DSPlan | None:
        try:
            self._observe(gs)
            disc = gs.disc
            holder_key = disc.holder_key
            if disc.state == "competing":
                holder_key = None
            ad = _attack_dir(self.team_id)
            cp, catch_ticks = _predict_landing_details(gs)

            if disc.state == "competing":
                mode = "CONTEST"
            elif holder_key is not None:
                mode = "ATTACK" if holder_key.team_id == self.team_id else "DEFEND"
            elif disc.state == "flying":
                if self.last_holder_team == self.team_id:
                    mode = "AIR_OURS"
                elif self.last_holder_team is not None:
                    mode = "AIR_THEIRS"
                else:
                    mode = "LOOSE"
            elif disc.state == "waiting":
                mode = "WAITING"
            else:
                mode = "LOOSE"

            my_team = gs.team_list[self.team_id]
            op_team = gs.team_list[1 - self.team_id]
            my_min = min((_dist(p.pos, cp) for p in my_team.player_list), default=1e9)
            op_min = min((_dist(p.pos, cp) for p in op_team.player_list), default=1e9)

            if mode == "ATTACK":
                my_possession = True
            elif mode == "DEFEND":
                my_possession = False
            elif mode == "AIR_OURS":
                my_possession = True
            elif mode == "AIR_THEIRS":
                my_possession = False
            elif mode == "CONTEST":
                my_possession = (self.last_holder_team == self.team_id)
            else:
                my_possession = my_min <= op_min + 25.0

            my_score = gs.score[self.team_id]
            opp_score = gs.score[1 - self.team_id]
            time_left = max(0.0, gs.const.MAX_TIME - gs.tick * gs.delta_time)
            urgency = _clamp(1.0 - time_left / max(gs.const.MAX_TIME, 1.0), 0.0, 1.0)
            if my_score < opp_score:
                aggression = 1.0 + 0.3 * urgency
            elif my_score > opp_score:
                aggression = 1.0 - 0.12 * urgency
            else:
                aggression = 1.0

            plan = DSPlan(
                team_id=self.team_id,
                tick=gs.tick,
                mode=mode,
                attack_dir=ad,
                holder_key=holder_key if (holder_key is not None and holder_key.team_id == self.team_id) else None,
                catch_point=cp,
                catch_ticks=catch_ticks,
                my_possession=my_possession,
                flight_owner_team=self.last_holder_team,
                aggression=aggression,
                defense_far_gap=self._defense_far_gap(),
            )

            if mode == "ATTACK":
                holder = _snap_of(gs, holder_key)
                if holder is not None:
                    self._plan_offense(gs, plan, holder.pos, holder_key)
            elif mode == "AIR_OURS":
                self._plan_offense(gs, plan, cp, None)
            elif mode == "DEFEND":
                holder = _snap_of(gs, holder_key)
                if holder is not None:
                    self._plan_defense(gs, plan, holder)
            elif mode == "AIR_THEIRS":
                self._plan_defense(gs, plan, None)
            elif mode == "CONTEST":
                if my_possession:
                    self._plan_offense(gs, plan, cp, None)
                else:
                    self._plan_defense(gs, plan, None)
            elif mode == "WAITING":
                if my_possession:
                    chaser = min(my_team.player_list, key=lambda p: (_dist(p.pos, cp), p.player_key.player_id), default=None)
                    if chaser is not None:
                        plan.chaser_key = chaser.player_key
                    self._plan_offense(gs, plan, cp, chaser.player_key if chaser is not None else None)
                    if chaser is not None:
                        plan.target_by_player[chaser.player_key] = _bound(gs, cp)
                        plan.role_by_player[chaser.player_key] = "chaser"
                else:
                    self._plan_defense(gs, plan, None)
            else:  # LOOSE
                if my_possession:
                    self._plan_offense(gs, plan, cp, None)
                else:
                    self._plan_defense(gs, plan, None)

            self._fill_missing_targets(gs, plan, cp, my_possession)
            return plan
        except Exception:
            # 教练绝不能因为单帧异常中断；让队员依靠本地决策继续比赛。
            return None

    # ---------------- 进攻计划 ----------------
    def _plan_offense(
        self,
        gs: "GameStateSnap",
        plan: DSPlan,
        anchor: tuple[float, float],
        holder_key: PlayerKey | None,
    ) -> None:
        my_team = gs.team_list[self.team_id]
        op_team = gs.team_list[1 - self.team_id]
        ad = plan.attack_dir
        score_x = _score_line_x(gs, self.team_id)
        c = gs.const
        w, h = c.GAME_SIZE

        skaters = [p for p in my_team.player_list if p.player_key != holder_key]
        m = len(skaters)
        if m == 0:
            return

        # 角色数量：深区威胁占大头，另配中路接应与身后安全阀
        if m == 1:
            d_count, mid_count, sup_count = 1, 0, 0
        elif m == 2:
            d_count, mid_count, sup_count = 1, 1, 0
        else:
            sup_count = 1
            d_count = max(1, min(3, (m - sup_count + 1) // 2))
            mid_count = m - d_count - sup_count
            if mid_count < 0:
                mid_count = 0
                d_count = max(1, m - sup_count)

        slots: list[dict] = []
        # 深区 slot：压入对方端区内的固定纵深，y 选当前最空档
        for j in range(d_count):
            pref = (j + 1.0) / (d_count + 1.0)
            x = score_x + ad * (20.0 + 8.0 * (j % 2))
            x = _clamp(x, FIELD_MARGIN, w - FIELD_MARGIN)
            prev = self.prev_slot_lane.get(j)
            y = _choose_lane_y(gs, x, pref, op_team, [s["target"] for s in slots], prev)
            slots.append({"role": "deep", "target": (x, y), "lane": y, "sid": j})

        # 中路 slot：持盘手前方的推进接应
        remaining = max(0.0, (score_x - anchor[0]) * ad)
        for j in range(mid_count):
            sid = d_count + j
            advance = _clamp(remaining * 0.48, 90.0, 360.0)
            x = anchor[0] + ad * advance
            limit_x = score_x - ad * 85.0
            if (x - limit_x) * ad > 0.0:
                x = limit_x
            x = _clamp(x, FIELD_MARGIN, w - FIELD_MARGIN)
            pref = 0.42 if j % 2 == 0 else 0.58
            prev = self.prev_slot_lane.get(sid)
            y = _choose_lane_y(gs, x, pref, op_team, [s["target"] for s in slots], prev)
            slots.append({"role": "mid", "target": (x, y), "lane": y, "sid": sid})

        # 兜底 support slot：持盘手身后/侧后的安全出球点
        for j in range(sup_count):
            sid = d_count + mid_count + j
            x = anchor[0] - ad * 95.0
            x = _clamp(x, FIELD_MARGIN, w - FIELD_MARGIN)
            prev = self.prev_slot_lane.get(sid)
            y = _choose_lane_y(gs, x, 0.5, op_team, [s["target"] for s in slots], prev)
            slots.append({"role": "support", "target": (x, y), "lane": y, "sid": sid})

        # 最优分配：最小化跑位距离 + 连续性奖励
        m_slots = len(slots)       # 不把 holder 算进 slot
        cost: list[list[float]] = []
        for slot in slots:
            row: list[float] = []
            for p in skaters:
                d = _dist(p.pos, slot["target"])
                if self.slot_by_player.get(p.player_key) == slot["sid"]:
                    d -= 38.0
                row.append(d)
            cost.append(row)
        assign = _min_cost_assignment(cost)
        for sidx, pidx in enumerate(assign):
            if pidx < 0 or pidx >= m_slots:
                continue
            p = skaters[pidx]
            slot = slots[sidx]
            target = _bound(gs, slot["target"])
            plan.target_by_player[p.player_key] = target
            plan.role_by_player[p.player_key] = slot["role"]
            self.slot_by_player[p.player_key] = slot["sid"]

        for idx, slot in enumerate(slots):
            self.prev_slot_lane[slot["sid"]] = slot["lane"]

        if holder_key is not None and holder_key in plan.target_by_player:
            # 保险：holder 自己不应出现在 skaters 里
            plan.target_by_player.pop(holder_key, None)
            plan.role_by_player[holder_key] = "holder"
        if holder_key is not None:
            h_snap = _snap_of(gs, holder_key)
            if h_snap is not None:
                plan.target_by_player[holder_key] = (float(h_snap.pos[0]), float(h_snap.pos[1]))
                plan.role_by_player[holder_key] = "holder"

        # 接应排序：给没有时间做完整搜索时的旧逻辑/兜底使用
        ranked: list[tuple[float, PlayerKey]] = []
        for p in skaters:
            t = plan.target_by_player.get(p.player_key, p.pos)
            open_d = min((_dist(t, op.pos) for op in op_team.player_list), default=900.0)
            forward = (t[0] - anchor[0]) * ad
            in_zone = _in_scoring_area(gs, t, self.team_id, inset=1.0)
            s = (
                open_d * 1.3
                + forward * 0.8
                + (1300.0 if in_zone else 0.0)
                - _dist(anchor, t) * 0.15
            )
            ranked.append((s, p.player_key))
        ranked.sort(key=lambda item: (-item[0], item[1].player_id))
        plan.receiver_priority = tuple(k for _s, k in ranked)

    # ---------------- 防守计划 ----------------
    def _plan_defense(
        self,
        gs: "GameStateSnap",
        plan: DSPlan,
        opp_holder: "PlayerSnap | None",
    ) -> None:
        my_team = gs.team_list[self.team_id]
        op_team = gs.team_list[1 - self.team_id]
        goal_c = _defensive_endzone_center(gs, self.team_id)
        defenders = list(my_team.player_list)
        opponents = list(op_team.player_list)
        if not defenders or not opponents:
            return

        # 最优盯人：距离 + 威胁权重 + 连贯性
        cost: list[list[float]] = []
        for d in defenders:
            row: list[float] = []
            for opp in opponents:
                dist = _dist(d.pos, opp.pos)
                d_goal = _dist(opp.pos, goal_c)
                threat_bonus = 0.14 * max(0.0, 1400.0 - d_goal)
                c = dist - threat_bonus
                if self.mark_by_player.get(d.player_key) == opp.player_key:
                    c -= 30.0
                row.append(c)
            cost.append(row)
        assign = _min_cost_assignment(cost)

        new_marks: dict[PlayerKey, PlayerKey] = {}
        holder_pos = opp_holder.pos if opp_holder is not None else None
        for di, oi in enumerate(assign):
            if oi < 0 or oi >= len(opponents):
                continue
            d = defenders[di]
            opp = opponents[oi]
            new_marks[d.player_key] = opp.player_key

            if opp_holder is not None and opp.player_key == opp_holder.player_key:
                # 对方持盘手不能移动：干净防守保持 42px 门侧站位并切断回传；
                # 仅在危险区才启用战术犯规选项（默认关闭）。
                d_goal = _dist(opp.pos, goal_c)
                if ENABLE_TACTICAL_FOUL and d_goal <= TACTICAL_FOUL_ZONE:
                    target = opp.pos
                    role = "hunter"
                    plan.pressure_key = d.player_key
                    plan.target_by_player[d.player_key] = _bound(gs, target)
                    plan.role_by_player[d.player_key] = role
                    plan.mark_by_player[d.player_key] = opp.player_key
                    continue
                target = _goal_side_point(gs, self.team_id, opp.pos, PRESSURE_GAP)
                target = _bound(gs, target)
                plan.target_by_player[d.player_key] = target
                plan.role_by_player[d.player_key] = "pressure"
                plan.mark_by_player[d.player_key] = opp.player_key
                plan.pressure_key = d.player_key
            else:
                # 远距离先保持在 42px 外，接近后再贴身；
                # 否则从后场赶来的防守者会在对手接盘瞬间落入 20-36px 区间，
                # 既抢不到盘又吃 touch，被反复重置回后场。
                if opp_holder is None:
                    gap = plan.defense_far_gap
                else:
                    gap = MARK_GAP if _dist(d.pos, opp.pos) <= 58.0 else plan.defense_far_gap
                target = _goal_side_point(gs, self.team_id, opp.pos, gap)
                if holder_pos is not None:
                    target = _push_outside_circle(target, holder_pos, NO_TOUCH_SAFE)
                target = _bound(gs, target)
                plan.target_by_player[d.player_key] = target
                plan.role_by_player[d.player_key] = "mark"
                plan.mark_by_player[d.player_key] = opp.player_key

        self.mark_by_player = new_marks

    # ---------------- 保底 ----------------
    def _fill_missing_targets(self, gs, plan: DSPlan, cp, my_possession: bool) -> None:
        for key in self.player_list:
            if key not in plan.target_by_player:
                p = _snap_of(gs, key)
                if p is not None:
                    plan.target_by_player[key] = (float(p.pos[0]), float(p.pos[1]))
                plan.role_by_player.setdefault(key, "idle")


# ============================================================
#  队员 DSAgent：执行 + 本地实时修正
# ============================================================

class DSAgent(AgentBase[DSPlan]):
    """单兵执行器。

    教练计划提供阵型/盯人目标；队员在每个快照上做本地实时修正：
    - 持盘：直接评估所有队友的弹道传球，不被过期计划卡死；
    - 接盘：flying / waiting 立即提交；competing 只在确认的前两帧安全补票，
      绝不碰结算帧，规避框架 re-arm 竞态；
    - 无球：能在飞盘到达前赶到落点时自动抢落点，否则执行计划；
    - 接盘成功后 competing 期间继续前插，吃到「接球即走」的推进红利；
    - 移动：任何时刻不主动踏入持盘手 36px 犯规圈（除非战术犯规开启）。
    """

    def init(self, player_key: PlayerKey) -> None:
        self.player_key = player_key
        self.last_tick = -1
        self.hold_start_tick = -1
        self.throw_tick = -1000
        self.catch_submit_tick = -1000
        self.last_holder_team: int | None = None
        self.last_disc_state = "waiting"
        self.competing_since_tick = -1000
        self.waiting_since_tick = -1000

    # ---------------- 快照查询 / 记忆 ----------------
    def _observe(self, gs: "GameStateSnap") -> None:
        if self.last_tick >= 0 and gs.tick < self.last_tick:
            self.hold_start_tick = -1
            self.throw_tick = -1000
            self.catch_submit_tick = -1000
            self.last_holder_team = None
            self.last_disc_state = "waiting"
            self.competing_since_tick = -1000
            self.waiting_since_tick = -1000
            self.last_tick = -1
        prev_tick = self.last_tick
        prev_state = self.last_disc_state
        disc = gs.disc
        # 安全加注 competing 的相位依据：只有亲眼看到 flying/waiting -> competing
        # 的连续两帧，才能确定当前处于争盘第 1/2 帧（不会触发末帧 re-arm）。
        if disc.state == "competing":
            if prev_tick == gs.tick - 1 and prev_state in ("flying", "waiting"):
                self.competing_since_tick = gs.tick
            elif not (prev_tick == gs.tick - 1 and prev_state == "competing"):
                self.competing_since_tick = -1000
        else:
            self.competing_since_tick = -1000
        if disc.state == "waiting":
            if not (prev_tick == gs.tick - 1 and prev_state == "waiting"):
                self.waiting_since_tick = gs.tick
        else:
            self.waiting_since_tick = -1000
        if disc.state == "waiting":
            self.last_holder_team = None
        elif disc.holder_key is not None:
            self.last_holder_team = disc.holder_key.team_id
        self.last_disc_state = disc.state
        self.last_tick = gs.tick

    def _me(self, gs: "GameStateSnap") -> "PlayerSnap":
        return gs.team_list[self.player_key.team_id].player_list[self.player_key.player_id]

    @staticmethod
    def _plan_usable(gs: "GameStateSnap", plan: DSPlan | None, team_id: int) -> bool:
        if plan is None:
            return False
        if plan.team_id != team_id:
            return False
        age = gs.tick - plan.tick
        return 0 <= age <= 24

    # ---------------- 主入口 ----------------
    def agent(self, gs: "GameStateSnap", plan: DSPlan | None = None) -> list[Intent]:
        try:
            self._observe(gs)
            me = self._me(gs)
            disc = gs.disc
            dt = gs.delta_time
            my_team = gs.team_list[self.player_key.team_id]
            op_team = gs.team_list[1 - self.player_key.team_id]

            # 1) 持盘：每帧重新评估，绝不依赖过期计划的 receiver_priority
            if me.hold_disc and disc.holder_key == self.player_key and disc.state == "catched":
                if self.hold_start_tick < 0:
                    self.hold_start_tick = gs.tick
                # 若对手已进入 touch 圈，本 tick 规则会先 reset；不提交会落在 reset 状态上的 ThrowIntent
                if any(_dist(op.pos, me.pos) < 36.8 for op in op_team.player_list):
                    return []
                return self._throw_action(gs, me, plan)
            else:
                self.hold_start_tick = -1

            # 若引擎竞态留下了「hold_disc=True 但盘不在我手」的幽灵标记，
            # 任何 MoveIntent 都会被反作弊拒绝并刷屏；直接放弃该帧。
            if me.hold_disc and disc.holder_key != self.player_key:
                return []

            # 2) 接盘：只在 flying / waiting 提交，规避 competing 竞态
            catch = self._try_catch(gs, me)
            if catch is None:
                catch = self._try_competing_join(gs, me)
            if catch is not None:
                self.catch_submit_tick = gs.tick
                return [catch]

            # 3) 跑位
            target = self._choose_move_target(gs, me, plan)
            return self._move_toward(gs, me, target, plan, op_team)
        except Exception:
            # 单帧异常不能让队员永久卡死；下一帧会基于新快照恢复。
            return []

    # ---------------- 接盘 ----------------
    def _try_catch(self, gs: "GameStateSnap", me: "PlayerSnap") -> CatchIntent | None:
        disc = gs.disc
        if disc.holder_key is not None or me.hold_disc:
            return None
        if disc.state not in ("flying", "waiting"):
            return None
        # 出界盘本 tick 规则已判 out，接盘无意义；也避免对边界外盘提交。
        w, h = gs.const.GAME_SIZE
        if not (0.0 <= disc.pos[0] <= w and 0.0 <= disc.pos[1] <= h):
            return None
        # 严格与引擎一致：z>2 时提交会被反作弊拒绝并触发主线程 print。
        if disc.pos[2] > gs.const.CATCH_HIGHT:
            return None
        d = _dist(me.pos, (disc.pos[0], disc.pos[1]))
        if d > CATCH_RADIUS_SAFE:
            return None
        # 自己刚扔出的球不接回（队友接应由队友完成）
        if disc.state == "flying" and 0 <= gs.tick - self.throw_tick <= 8:
            return None
        return CatchIntent(disc_id=0)

    def _try_competing_join(self, gs: "GameStateSnap", me: "PlayerSnap") -> CatchIntent | None:
        """在争盘前两帧安全补票（不碰末帧/结算帧，避免 re-arm 竞态）。

        T_c 提交接盘 -> T_c+1 是第一个 competing 快照（隐藏 ticks=3，规则先减到2），
        T_c+2 是第二个（规则后 ticks=1），两者提交都不会重置 competing_ticks。
        只有连续观察到 flying/waiting -> competing 才认为相位已知；漏帧则完全放弃。
        """
        disc = gs.disc
        if disc.state != "competing" or disc.holder_key is not None or me.hold_disc:
            return None
        if self.competing_since_tick < 0:
            return None
        delta = gs.tick - self.competing_since_tick
        if delta < 0 or delta > 1:
            return None
        # 本次争盘已经在 flying / 前一 competing 帧投过票：一人一票，避免反作弊 print
        if self.catch_submit_tick >= self.competing_since_tick - 1:
            return None
        if disc.pos[2] > gs.const.CATCH_HIGHT:
            return None
        d = _dist(me.pos, (disc.pos[0], disc.pos[1]))
        if d > CATCH_RADIUS_SAFE:
            return None
        return CatchIntent(disc_id=0)

    # ---------------- 传球 ----------------
    def _throw_action(self, gs: "GameStateSnap", me: "PlayerSnap", plan: DSPlan | None) -> list[Intent]:
        dt = gs.delta_time
        elapsed = max(0.0, (gs.tick - self.hold_start_tick) * dt)
        usable = self._plan_usable(gs, plan, self.player_key.team_id)
        # 1 人队（无队友）：直接给自己吊一记端区高球，然后自己追落点；
        # 否则没有 receiver 会永远持到 timeout。
        my_team = gs.team_list[self.player_key.team_id]
        if len(my_team.player_list) <= 1:
            motion = self._self_lob_motion(gs, me)
            if motion is not None:
                self.throw_tick = gs.tick
                self.hold_start_tick = -1
                self.catch_submit_tick = -1000
                return [ThrowIntent(disc_id=0, motion=motion)]
            return []
        best = self._best_pass(gs, me, plan if usable else None)

        if best is None:
            if elapsed >= MAX_HOLD_SAFE:
                return self._desperation_throw(gs, me, plan if usable else None)
            return []

        score, motion, _recv_key, _in_zone, _n, _lead = best
        should_throw = (
            score >= PASS_ACCEPT_SCORE
            or elapsed >= MAX_HOLD_SAFE
            or (elapsed >= LATE_HOLD_PATIENCE and score >= PASS_FORCE_FLOOR)
        )
        if not should_throw:
            return []

        self.throw_tick = gs.tick
        self.hold_start_tick = -1
        self.catch_submit_tick = -1000
        return [ThrowIntent(disc_id=0, motion=motion)]

    def _receiver_target(
        self,
        gs: "GameStateSnap",
        key: PlayerKey,
        plan: DSPlan | None,
    ) -> tuple[float, float]:
        if plan is not None:
            t = plan.target_by_player.get(key)
            if t is not None:
                return t
        return _fallback_offense_target(gs, key, self.player_key.team_id)

    def _best_pass(self, gs: "GameStateSnap", me: "PlayerSnap", plan: DSPlan | None):
        """枚举「接应者 × 飞行 tick 数」，以最坏情况防守回追模型评分。"""
        my_team = gs.team_list[self.player_key.team_id]
        op_team = gs.team_list[1 - self.player_key.team_id]
        team_id = self.player_key.team_id
        ad = _attack_dir(team_id)
        score_x = _score_line_x(gs, team_id)
        dt = gs.delta_time
        c = gs.const
        max_step = c.PLAYER_SPEED * dt * STEP_FACTOR
        fast_ticks = max(1, int(round(FAST_FLIGHT_SECONDS / dt)))
        max_lob_ticks = max(fast_ticks + 1, int(round(MAX_LOB_SECONDS / dt)))
        w, h = c.GAME_SIZE

        opp_pos = [tuple(op.pos) for op in op_team.player_list]
        opp_n = len(opp_pos)
        teammates = [p for p in my_team.player_list if p.player_key != self.player_key]
        if not teammates:
            return None

        best = None
        best_score = -1e18

        for recv in teammates:
            tx, ty = self._receiver_target(gs, recv.player_key, plan)
            tx, ty = _bound(gs, (tx, ty))
            rx, ry = recv.pos
            dx = tx - rx
            dy = ty - ry
            run_d = hypot(dx, dy)
            if run_d > 1e-6:
                ux, uy = dx / run_d, dy / run_d
            else:
                ux = uy = 0.0

            candidate_ns = list(range(1, fast_ticks + 1))
            # 端区长吊：给接应者足够时间跑到端区 target，同时满足水平速度上限；
            # 盘在整个飞行段 z>2 不可被中途拦截，到点才开窗。
            # 即使接应者已站定在端区目标点（run_d=0），远距离也允许长吊。
            if _in_scoring_area(gs, (tx, ty), team_id, inset=1.5):
                if run_d > 1e-6:
                    n_reach = int(ceil(run_d / max(max_step * LEAD_FACTOR, 1e-9))) + 4
                else:
                    n_reach = 1
                dist_ht = hypot(tx - me.pos[0], ty - me.pos[1])
                n_speed = int(ceil(dist_ht / max(MAX_HORIZONTAL_SPEED * dt, 1e-9))) + 1
                n_lob = max(n_reach, n_speed, 1)
                if fast_ticks < n_lob <= max_lob_ticks:
                    candidate_ns.append(n_lob)
                    if n_lob + 12 <= max_lob_ticks:
                        candidate_ns.append(n_lob + 12)

            for n in candidate_ns:
                adv = min(run_d, n * max_step * LEAD_FACTOR)
                lead_x = rx + ux * adv
                lead_y = ry + uy * adv
                lead_x = _clamp(lead_x, FIELD_MARGIN, w - FIELD_MARGIN)
                lead_y = _clamp(lead_y, FIELD_MARGIN, h - FIELD_MARGIN)
                dist = hypot(lead_x - me.pos[0], lead_y - me.pos[1])
                if dist < THROW_MIN_DISTANCE:
                    continue
                T = n * dt
                speed = dist / T
                if speed > MAX_HORIZONTAL_SPEED:
                    continue
                if speed < MIN_HORIZONTAL_SPEED:
                    continue
                motion = _solve_throw_motion(gs, me.pos, (lead_x, lead_y), n)
                if hypot(motion[0], motion[1]) < 50.5:
                    continue

                lead = (lead_x, lead_y)
                in_zone = _in_scoring_area(gs, lead, team_id, inset=1.5)
                opp_d = [_dist(op, lead) for op in opp_pos]
                open_now = min(opp_d) if opp_d else 900.0

                own_moves = max(0, n - 1)
                # 我方能在到达 tick 一同提交接盘的人头（接球队员自己算 1 个）
                own_support = 1
                for mate in my_team.player_list:
                    if mate.player_key == self.player_key or mate.player_key == recv.player_key:
                        continue
                    dm = _dist(mate.pos, lead)
                    if dm <= own_moves * max_step + CATCH_RADIUS_SAFE * 0.9:
                        own_support += 1
                # 持盘者出手后也能参与抢落点（少一个 tick 的移动机会）
                if n >= 2:
                    dm_self = _dist(me.pos, lead)
                    if dm_self <= max(0, n - 2) * max_step + CATCH_RADIUS_SAFE * 0.9:
                        own_support += 1

                # 对手最坏情况：看见飞盘后全速追落点，并在 competing 3 帧内继续靠近
                opp_pressure_moves = max(0, n + 2)
                opp_support = 0
                if opp_n:
                    reach = opp_pressure_moves * max_step + CATCH_RADIUS_SAFE
                    for dd in opp_d:
                        if dd <= reach:
                            opp_support += 1
                p_win = own_support / float(own_support + opp_support) if opp_support else 1.0

                # 非得分区接球后若被贴到 36px 内，会被吹 touch 并回到己方发盘点
                touch_moves = max(0, n + 3)
                nearest_after = open_now - touch_moves * max_step
                touch_safe = nearest_after >= 37.8

                forward_gain = (lead_x - me.pos[0]) * ad
                remaining = (lead_x - score_x) * ad

                value = 0.0
                if in_zone:
                    zone_bonus = 1600.0 * plan.aggression if plan is not None else 1600.0
                    value += zone_bonus * p_win - 350.0 * (1.0 - p_win) + 100.0
                else:
                    value += forward_gain * 1.0
                    value += remaining * 0.30
                    if touch_safe:
                        value += 55.0
                    else:
                        deficit = 37.8 - nearest_after
                        value -= 430.0 + min(360.0, deficit * 14.0)
                    if opp_support > 0:
                        value -= 650.0 * (1.0 - p_win)
                # 长吊传的“当前空位”会在飞行中被追平；只有快传才奖励瞬时空位。
                if n <= fast_ticks:
                    eff_open = max(0.0, open_now - max(0, n - 1) * max_step)
                    value += min(eff_open, 220.0) * 1.6 + min(open_now, 300.0) * 0.25
                value += min(own_support, 5) * 24.0 - opp_support * 32.0
                value -= min(n * 2.2, 260.0)
                value -= dist * 0.05

                if value > best_score:
                    best_score = value
                    best = (value, motion, recv.player_key, in_zone, n, lead)

        return best

    def _self_lob_motion(self, gs: "GameStateSnap", me: "PlayerSnap"):
        """无队友时的自抛自接：高吊己方进攻端区，飞行期间自己跑过去接。"""
        team_id = self.player_key.team_id
        c = gs.const
        w, h = c.GAME_SIZE
        ad = _attack_dir(team_id)
        score_x = _score_line_x(gs, team_id)
        max_step = c.PLAYER_SPEED * gs.delta_time * STEP_FACTOR
        dt = gs.delta_time
        max_lob_ticks = max(1, int(round(MAX_LOB_SECONDS / dt)))
        min_ticks = max(10, int(round(SELF_LOB_MIN_SECONDS / dt)))
        x = _clamp(score_x + ad * 24.0, FIELD_MARGIN, w - FIELD_MARGIN)
        y = _clamp(float(me.pos[1]), h * 0.28, h * 0.72)
        dist = _dist(me.pos, (x, y))
        if dist < 1.0:
            return None
        n = int(ceil(dist / max(max_step * LEAD_FACTOR, 1e-9))) + 4
        # 至少一小段飞行时间，绕开「刚扔出的球 8 tick 内不接回」的保护窗
        n = max(min_ticks, min(max_lob_ticks, n))
        motion = _solve_throw_motion(gs, me.pos, (x, y), n)
        sp = hypot(motion[0], motion[1])
        if MIN_HORIZONTAL_SPEED <= sp <= MAX_HORIZONTAL_SPEED:
            return motion
        # 距离太短导致速度过小：缩短飞行时间提高速度（仍保持可分辨的弧线）
        for nn in (n - 8, n - 16, 12, 10):
            if nn < 1:
                continue
            m2 = _solve_throw_motion(gs, me.pos, (x, y), nn)
            sp2 = hypot(m2[0], m2[1])
            if MIN_HORIZONTAL_SPEED <= sp2 <= MAX_HORIZONTAL_SPEED:
                return m2
        return None

    def _desperation_throw(self, gs: "GameStateSnap", me: "PlayerSnap", plan: DSPlan | None) -> list[Intent]:
        """持盘将满仍无合法候选时的保底：向最靠前的队友前方扔一记合法球。"""
        my_team = gs.team_list[self.player_key.team_id]
        ad = _attack_dir(self.player_key.team_id)
        c = gs.const
        dt = gs.delta_time
        w, h = c.GAME_SIZE
        mates = [p for p in my_team.player_list if p.player_key != self.player_key]
        if not mates:
            motion = self._self_lob_motion(gs, me)
            if motion is not None:
                self.throw_tick = gs.tick
                self.hold_start_tick = -1
                return [ThrowIntent(disc_id=0, motion=motion)]
            return []
        mates.sort(key=lambda p: (-(p.pos[0] - me.pos[0]) * ad, p.player_key.player_id))
        for recv in mates:
            for push in (28.0, 70.0, 140.0, 240.0):
                tx = _clamp(recv.pos[0] + ad * push, FIELD_MARGIN, w - FIELD_MARGIN)
                ty = _clamp(recv.pos[1], FIELD_MARGIN, h - FIELD_MARGIN)
                dist = _dist(me.pos, (tx, ty))
                if dist < 1.0:
                    continue
                fast_ticks = max(1, int(round(FAST_FLIGHT_SECONDS / dt)))
                n = max(1, int(ceil(dist / (MAX_HORIZONTAL_SPEED * dt))))
                n = min(fast_ticks, n)
                motion = _solve_throw_motion(gs, me.pos, (tx, ty), n)
                if hypot(motion[0], motion[1]) < 50.5:
                    n = 1
                    motion = _solve_throw_motion(gs, me.pos, (tx, ty), n)
                if 50.5 <= hypot(motion[0], motion[1]) <= max(MAX_HORIZONTAL_SPEED + 50.0, 4000.0):
                    self.throw_tick = gs.tick
                    self.hold_start_tick = -1
                    self.catch_submit_tick = -1000
                    return [ThrowIntent(disc_id=0, motion=motion)]
        return []

    # ---------------- 无球跑位 / 拦截 ----------------
    def _choose_move_target(self, gs: "GameStateSnap", me: "PlayerSnap", plan: DSPlan | None):
        disc = gs.disc
        team_id = self.player_key.team_id
        my_team = gs.team_list[team_id]
        op_team = gs.team_list[1 - team_id]
        usable = self._plan_usable(gs, plan, team_id)
        plan_ok = usable and plan is not None

        # 接球即走：在提交接盘后的 competing 帧继续前插。
        if disc.state == "competing":
            delta = gs.tick - self.catch_submit_tick
            if 0 < delta <= 5:
                if plan_ok and self.player_key in plan.target_by_player:
                    return plan.target_by_player[self.player_key]
                return _fallback_offense_target(gs, self.player_key, team_id)
            # 未提交接盘时绝不在 competing 抢点，避免触发框架末帧竞态。
            if plan_ok and self.player_key in plan.target_by_player:
                return plan.target_by_player[self.player_key]
            return _fallback_target(gs, self.player_key, team_id, self.last_holder_team)

        # 空盘：等待 / 飞行
        if disc.holder_key is None and disc.state in ("flying", "waiting"):
            cp, rem = _predict_landing_details(gs)
            w, h = gs.const.GAME_SIZE
            cp_in_field = 4.0 <= cp[0] <= w - 4.0 and 4.0 <= cp[1] <= h - 4.0
            if disc.state == "waiting":
                my_d = _dist(me.pos, cp)
                opp_d = min((_dist(op.pos, cp) for op in op_team.player_list), default=1e9)
                mate_d = min((_dist(m.pos, cp) for m in my_team.player_list if m.player_key != self.player_key), default=1e9)
                stalled_disc = (gs.tick - self.waiting_since_tick >= 2 and my_d <= mate_d + 1e-6)
                if (my_d <= mate_d + 1e-6 and my_d <= opp_d + 28.0) \
                        or (plan_ok and plan.chaser_key == self.player_key) \
                        or stalled_disc:
                    if cp_in_field:
                        return (float(cp[0]), float(cp[1]))
            elif rem is not None and cp_in_field:
                # 先判断是否已在可接高度窗口内
                if disc.pos[2] <= gs.const.CATCH_HIGHT:
                    cur = (disc.pos[0], disc.pos[1])
                    dd = _dist(me.pos, cur)
                    if dd <= 46.0:
                        return (float(cur[0]), float(cur[1]))
                else:
                    dd = _dist(me.pos, cp)
                    need_dist = max(0.0, dd - CATCH_RADIUS_SAFE * 0.88)
                    max_step = gs.const.PLAYER_SPEED * gs.delta_time * STEP_FACTOR
                    need_ticks = int(ceil(need_dist / max_step)) if need_dist > 1e-9 else 0
                    if need_ticks <= rem:
                        return (float(cp[0]), float(cp[1]))
                    # 追不到落点就不要冲向落点：对手接盘瞬间若站在 36px 内，
                    # 会吃 touch 判罚并把对手送回发盘点。保持在禁圈外或先退出去。
                    opponent_flight = (self.last_holder_team is not None and self.last_holder_team != team_id)
                    if opponent_flight and disc.state == "flying":
                        if _dist(me.pos, cp) < FAR_MARK_GAP:
                            dx = me.pos[0] - cp[0]
                            dy = me.pos[1] - cp[1]
                            dn = hypot(dx, dy)
                            if dn <= 1e-6:
                                # 站在落点上但来不及接：向己方球门方向退开
                                gx, gy = _defensive_endzone_center(gs, team_id)
                                vx, vy = gx - cp[0], gy - cp[1]
                                vn = hypot(vx, vy)
                                dx, dy, dn = (vx, vy, vn) if vn > 1e-6 else (1.0, 0.0, 1.0)
                            k = FAR_MARK_GAP / dn
                            return _bound(gs, (cp[0] + dx * k, cp[1] + dy * k))
                        return (float(me.pos[0]), float(me.pos[1]))

        # 防守实时纠偏：盯人/施压目标基于【当前快照】的被盯者位置重算，
        # 不依赖可能晚 1-2 帧的教练计划坐标，贴身防守不会被急停变向甩开。
        if plan_ok and plan is not None and disc.state == "catched" and disc.holder_key is not None \
                and disc.holder_key.team_id != team_id:
            role = plan.role_by_player.get(self.player_key, "")
            opp_key = plan.mark_by_player.get(self.player_key)
            opp = _snap_of(gs, opp_key)
            holder_snap = _snap_of(gs, disc.holder_key)
            if opp is not None and holder_snap is not None:
                if opp.player_key == holder_snap.player_key:
                    if role == "hunter":
                        return _bound(gs, holder_snap.pos)
                    target = _goal_side_point(gs, team_id, holder_snap.pos, PRESSURE_GAP)
                else:
                    far_gap = plan.defense_far_gap if plan is not None else FAR_MARK_GAP
                    gap = MARK_GAP if _dist(me.pos, opp.pos) <= 58.0 else far_gap
                    target = _goal_side_point(gs, team_id, opp.pos, gap)
                    target = _push_outside_circle(target, holder_snap.pos, NO_TOUCH_SAFE)
                return _bound(gs, target)

        if plan_ok and self.player_key in plan.target_by_player:
            return plan.target_by_player[self.player_key]
        return _fallback_target(gs, self.player_key, team_id, self.last_holder_team)

    # ---------------- 移动与避让 ----------------
    def _move_toward(
        self,
        gs: "GameStateSnap",
        me: "PlayerSnap",
        target: tuple[float, float],
        plan: DSPlan | None,
        op_team: "TeamSnap",
    ) -> list[Intent]:
        c = gs.const
        max_step = c.PLAYER_SPEED * gs.delta_time * STEP_FACTOR
        target = _bound(gs, target, BOUND_MARGIN)

        # 对方持盘时的路径避圈：除战术犯规手外，任何人的下一帧都不能踩入 36px touch 圈。
        hold_key = gs.disc.holder_key
        if gs.disc.state == "catched" and hold_key is not None and hold_key.team_id != self.player_key.team_id:
            holder = _snap_of(gs, hold_key)
            if holder is not None:
                usable = self._plan_usable(gs, plan, self.player_key.team_id)
                hunter = bool(usable and plan is not None and plan.pressure_key == self.player_key
                              and plan.role_by_player.get(self.player_key) == "hunter")
                if not hunter:
                    target = _push_outside_circle(target, holder.pos, NO_TOUCH_SAFE)
                    nxt = _detour_step(me.pos, target, holder.pos, NO_TOUCH_SAFE, max_step)
                    return [MoveIntent(target_pos=(round(nxt[0], 4), round(nxt[1], 4)))]

        nxt = _step(me.pos, target, c.PLAYER_SPEED, gs.delta_time)
        return [MoveIntent(target_pos=(round(nxt[0], 4), round(nxt[1], 4)))]


# ============================================================
#  无计划 / 旧计划不可用时的本地纯函数兜底
# ============================================================

def _fallback_offense_target(gs: "GameStateSnap", key: PlayerKey, team_id: int) -> tuple[float, float]:
    """与教练计划无关的确定性进攻目标；持盘手用它评估队友目标时与队友本地一致。"""
    c = gs.const
    w, h = c.GAME_SIZE
    ad = _attack_dir(team_id)
    score_x = _score_line_x(gs, team_id)
    team = gs.team_list[team_id]
    n = max(1, len(team.player_list))
    p = _snap_of(gs, key)
    if p is None:
        return (w * 0.5, h * 0.5)
    disc = gs.disc
    if disc.holder_key is not None and disc.holder_key.team_id == team_id:
        anchor = _snap_of(gs, disc.holder_key)
        anchor_pos = anchor.pos if anchor is not None else p.pos
        holder_key = disc.holder_key
    else:
        anchor_pos, _ = _predict_landing_details(gs)
        holder_key = None
    if key == holder_key:
        return (float(p.pos[0]), float(p.pos[1]))
    if holder_key is not None:
        mates = [q for q in team.player_list if q.player_key != holder_key]
    else:
        mates = list(team.player_list)
    mates.sort(key=lambda q: q.player_key.player_id)
    ids = [q.player_key for q in mates]
    try:
        idx = ids.index(key)
    except ValueError:
        idx = 0
    m = len(mates)
    sup = 1 if m >= 3 else 0
    d_count = max(1, min(3, (m - sup + 1) // 2)) if m > 0 else 0
    mid_count = max(0, m - d_count - sup)
    lane_frac = (key.player_id + 1.0) / (n + 1.0)
    y = h * _clamp(lane_frac, 0.12, 0.88)
    if idx < d_count:
        x = score_x + ad * 24.0
    elif idx < d_count + mid_count:
        x = anchor_pos[0] + ad * 220.0
        limit_x = score_x - ad * 90.0
        if (x - limit_x) * ad > 0.0:
            x = limit_x
    else:
        x = anchor_pos[0] - ad * 95.0
    return _bound(gs, (x, y))


def _fallback_target(gs: "GameStateSnap", key: PlayerKey, team_id: int, last_holder_team: int | None) -> tuple[float, float]:
    """无计划时的本地兜底：判断当前应进攻还是防守，再给目标。"""
    disc = gs.disc
    holder = disc.holder_key
    if holder is not None:
        ours = holder.team_id == team_id
    elif disc.state in ("flying", "competing"):
        ours = (last_holder_team == team_id)
    else:
        my_team = gs.team_list[team_id]
        op_team = gs.team_list[1 - team_id]
        cp, _ = _predict_landing_details(gs)
        my_min = min((_dist(p.pos, cp) for p in my_team.player_list), default=1e9)
        op_min = min((_dist(p.pos, cp) for p in op_team.player_list), default=1e9)
        ours = my_min <= op_min + 25.0
    if ours:
        return _fallback_offense_target(gs, key, team_id)
    # 防守兜底：贴住离自己最近的对手，门侧 14px；若最近的是持盘手则站 42px 门侧
    p = _snap_of(gs, key)
    if p is None:
        return (gs.const.GAME_SIZE[0] * 0.5, gs.const.GAME_SIZE[1] * 0.5)
    op_team = gs.team_list[1 - team_id]
    if not op_team.player_list:
        return (float(p.pos[0]), float(p.pos[1]))
    opp = min(op_team.player_list, key=lambda q: (_dist(p.pos, q.pos), q.player_key.player_id))
    holder_pos = holder.pos if holder is not None and holder.team_id != team_id else None
    if holder_pos is not None and opp.player_key == holder:
        target = _goal_side_point(gs, team_id, opp.pos, PRESSURE_GAP)
    else:
        gap = MARK_GAP if _dist(p.pos, opp.pos) <= 58.0 else FAR_MARK_GAP
        target = _goal_side_point(gs, team_id, opp.pos, gap)
    if holder_pos is not None:
        target = _push_outside_circle(target, holder_pos, NO_TOUCH_SAFE)
    return _bound(gs, target)


__all__ = ["DSPlan", "DSCoach", "DSAgent"]


# ============================================================
#  启动脚本
# ============================================================

def run(player_num: int = 5, opponent: str = "tger", fps: int = 60, record: bool = False):
    """启动一局对局（调用 DiscGame.main）。"""
    from DiscGame import main as discui_main

    if opponent == "tger":
        from agents.tger_agent import TgerAgent, TgerCoach
        player_agent_list = [
            [DSAgent() for _ in range(player_num)],
            [TgerAgent() for _ in range(player_num)],
        ]
        team_agent_list = [DSCoach(), TgerCoach()]
    elif opponent == "glm":
        from agents.glm_agent import GLMAgent, GLMTeamAgent
        player_agent_list = [
            [DSAgent() for _ in range(player_num)],
            [GLMAgent() for _ in range(player_num)],
        ]
        team_agent_list = [DSCoach(), GLMTeamAgent()]
    else:
        player_agent_list = [
            [DSAgent() for _ in range(player_num)],
            [DSAgent() for _ in range(player_num)],
        ]
        team_agent_list = [DSCoach(), DSCoach()]

    discui_main(player_num, player_agent_list, team_agent_list, fps=fps, record=record)


if __name__ == "__main__":
    run(opponent="tger")
