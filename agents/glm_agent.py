from __future__ import annotations

import sys
from pathlib import Path

# 支持直接 `python agents/glm_agent.py` 启动：此时脚本目录(agents/)在 sys.path 首位，
# 而仓库根目录不在，需要手动加入才能 import entities / systems / DiscGame。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dataclasses import dataclass, field
from math import hypot, sqrt
from typing import TYPE_CHECKING, Any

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
#  GLM Agent —— 按《Docs/RLAgent_strategy.md》的
#  "TeamAgent 规划 Player <--> Task, PlayerAgent 执行" 模式实现,
#  并在原思路基础上做了以下强化(要更优):
#
#  1. Summary -> Situation: 显式局势摘要(球权/模式/紧迫度), 支撑动态决策
#  2. 打分公式: 每个模式维护候选任务池, 对 玩家x任务 计算
#     多因子适配度(距离/落点空间/车道纪律/向前推进/威胁度)
#  3. 全局最优分配: 不再逐任务贪心, 而是用位掩码 DP 在
#     "总适配度最大" 意义下求全局最优 task2player 匹配
#  4. 动态 task_p: 比分差 & 剩余时间实时调整任务权重
#     (落后且时间不多 -> 压深路博得分; 领先 -> 控节奏打短传)
#  5. 解析解传球: 抛体运动 z(t) 与水平航程解耦求解,
#     让盘恰好在回到可接高度(=CATCH_HIGHT)那一刻抵达接应点
#  6. 犯规规避 + 博弈: touch/timeout/stall/out 全覆盖,
#     同时保留抢断(竞速赢拦截)与争盘(明显占优才加入)的空间
# ============================================================


# ============================================================
#  几何 / 物理 工具（教练与队员共用）
# ============================================================

FIELD_MARGIN = 14.0          # 场地内缩边距
THROW_SPEED_REF = 320.0      # 传球参考水平航速 px/s
T_MIN, T_MAX = 0.45, 1.30    # 传球飞行时间上下限 s(限制航程, 偏好短传接力)
RUN_FACTOR = 0.97            # 接应者跑动速度系数(=STEP_FACTOR, 保证人盘在同一点相遇)
CATCH_MARGIN_FLYING = 12.0   # 空中盘竞速抓捕需领先对手的距离
CATCH_MARGIN_WAITING = 4.0   # 静止盘(发盘点)竞速容差
STEAL_MARGIN = 18.0          # 抢断窗口内允许的竞速劣势(拼抢 50/50 的 EV 为正)
STEAL_JUMP_T = 1.10          # 对方持盘超过该秒数进入抢断窗口(2s 内必传)
STEAL_GAP = 42.0             # 抢断卡位距离: 站在犯规圈(36px)外, 出盘瞬间冲刺抢点
ORBIT_RADIUS = 65.0          # 不占优时绕落点观察半径(>36px 触碰线)
MARK_GAP = 58.0              # 盯人防守时与被盯人的目标距离
PRESSURE_GAP = 60.0          # 施压持盘手时的保持距离
NO_TOUCH = 55.0              # 与对方持盘手的最小安全距离(>PLAYER_SIZE*2)
STEP_FACTOR = 0.97           # 每帧移动步长安全系数(反作弊上限内)
FORCE_THROW_LEFT = 0.55      # 持盘剩余时间小于该值立即出盘
MIN_HOLD_BEFORE_THROW = 0.35  # 赢得球权后至少持盘时长(等接应者转入进攻跑位)
STEAL_RISK_T = 1.05          # 持盘超过该秒数进入对方抢断风险区, 用次优传球提前出球


def _dist2d(a, b) -> float:
    return hypot(a[0] - b[0], a[1] - b[1])


def _clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _bound(gs, pos) -> tuple[float, float]:
    w, h = gs.const.GAME_SIZE
    return (_clamp(pos[0], FIELD_MARGIN, w - FIELD_MARGIN),
            _clamp(pos[1], FIELD_MARGIN, h - FIELD_MARGIN))


def _toward(frm, to, max_len) -> tuple[float, float]:
    """从 frm 指向 to 的向量, 长度不超过 max_len。"""
    dx = to[0] - frm[0]
    dy = to[1] - frm[1]
    d = hypot(dx, dy)
    if d <= max_len or d <= 1e-6:
        return (to[0], to[1])
    k = max_len / d
    return (frm[0] + dx * k, frm[1] + dy * k)


def _keep_away(target, holder_pos, min_dist, my_pos=None) -> tuple[float, float]:
    d = _dist2d(target, holder_pos)
    if d < 1e-3:
        # 目标与持盘手重合(如卡位目标=接应者=持盘手): 沿自身方位退开,
        # 否则会原样返回持盘手位置导致冲进犯规圈吃 touch
        if my_pos is not None:
            fx, fy = my_pos[0] - holder_pos[0], my_pos[1] - holder_pos[1]
            fd = hypot(fx, fy)
            if fd > 1e-3:
                return (holder_pos[0] + fx / fd * min_dist,
                        holder_pos[1] + fy / fd * min_dist)
        return (holder_pos[0] + min_dist, holder_pos[1])
    if d >= min_dist or d <= 1e-6:
        return (target[0], target[1])
    return (holder_pos[0] + (target[0] - holder_pos[0]) / d * min_dist,
            holder_pos[1] + (target[1] - holder_pos[1]) / d * min_dist)


def _detour_target(target, holder_pos, min_dist, my_pos) -> tuple[float, float]:
    '''路径避圈: 若 my_pos→target 直线穿过持盘手 min_dist 禁圈,
    返回禁圈上"我方位"的绕行点(每帧重判, 沿切线方向自然绕开)。'''
    ax, ay = my_pos
    bx, by = target
    abx, aby = bx - ax, by - ay
    den = abx * abx + aby * aby
    if den <= 1e-6:
        return (bx, by)
    t = ((holder_pos[0] - ax) * abx + (holder_pos[1] - ay) * aby) / den
    t = _clamp(t, 0.0, 1.0)
    px, py = ax + abx * t, ay + aby * t     # 线段上离圈心最近点
    if _dist2d((px, py), holder_pos) >= min_dist:
        return (bx, by)                      # 路径不入圈, 无需绕行
    dx, dy = ax - holder_pos[0], ay - holder_pos[1]
    dd = hypot(dx, dy)
    if dd <= 1e-6:
        return (holder_pos[0] - min_dist, holder_pos[1])
    k = min_dist / dd
    return (holder_pos[0] + dx * k, holder_pos[1] + dy * k)


def _step(from_pos, to_pos, speed, dt) -> tuple[float, float]:
    dx = to_pos[0] - from_pos[0]
    dy = to_pos[1] - from_pos[1]
    dist = hypot(dx, dy)
    max_step = speed * dt * STEP_FACTOR
    if dist <= max_step or dist <= 1e-6:
        return (float(to_pos[0]), float(to_pos[1]))
    ratio = max_step / dist
    return (from_pos[0] + dx * ratio, from_pos[1] + dy * ratio)


def _predict_catch_point(gs) -> tuple[float, float]:
    """预测飞盘回到可接高度(CATCH_HIGHT)并开始下落时的水平位置。

    纵向: z(t) = z0 + vz*t - g/2*t^2 (g 取正值 9.8)
    解 z(t) = CATCH_HIGHT 的下落支, 得 t, 再外推水平位置。
    """
    disc = gs.disc
    x, y = disc.pos[0], disc.pos[1]
    if disc.state != "flying":
        return (x, y)
    z = disc.pos[2]
    vz = disc.velocity[2]
    vx = disc.velocity[0]
    vy = disc.velocity[1]
    g = -gs.const.GRAVITY            # GRAVITY 为 -9.8, 取正
    dz = gs.const.CATCH_HIGHT - z
    # 0.5*g*t^2 - vz*t + dz = 0 的下落支
    disc_vz2 = vz * vz - 2.0 * g * dz
    if disc_vz2 < 0.0:
        return (x, y)
    t = (vz + sqrt(disc_vz2)) / g
    if t < 0.0:
        return (x, y)
    return (x + vx * t, y + vy * t)


def _score_line(gs, team_id) -> float:
    """己方进攻得分线 x 坐标(蓝队攻右, 红队攻左)。"""
    c = gs.const
    if team_id == c.BLUE_TEAM_ID:
        return c.BLUE_SCORE_AREA[0]
    return c.RED_SCORE_AREA[0] + c.RED_SCORE_AREA[2]


def _attack_zone_center(gs, team_id) -> tuple[float, float]:
    c = gs.const
    area = c.BLUE_SCORE_AREA if team_id == c.BLUE_TEAM_ID else c.RED_SCORE_AREA
    return (area[0] + area[2] / 2.0, area[1] + area[3] / 2.0)


def _defensive_zone(gs, team_id):
    c = gs.const
    return c.RED_SCORE_AREA if team_id == c.BLUE_TEAM_ID else c.BLUE_SCORE_AREA


def _goal_side_point(gs, team_id, target_pos, gap: float = MARK_GAP) -> tuple[float, float]:
    """盯人站位: 处于被盯人与己方防守区中心连线上, 距被盯人 gap 处。"""
    cx, cy = _attack_zone_center(gs, 1 - team_id)   # 对手的进攻区 = 我方防守区中心方向
    dx = cx - target_pos[0]
    dy = cy - target_pos[1]
    d = hypot(dx, dy)
    if d <= 1e-6:
        return (target_pos[0], target_pos[1])
    return (target_pos[0] + dx / d * gap, target_pos[1] + dy / d * gap)


def _ball_side_point(subj_pos, holder_pos, gap: float = STEAL_GAP) -> tuple[float, float]:
    """抢断卡位: 从被盯人朝其持盘手方向退 gap, 落在两人传球航线上。"""
    dx = holder_pos[0] - subj_pos[0]
    dy = holder_pos[1] - subj_pos[1]
    d = hypot(dx, dy)
    if d <= 1e-6:
        return (subj_pos[0], subj_pos[1])
    return (subj_pos[0] + dx / d * gap, subj_pos[1] + dy / d * gap)


def _cover_front_x(gs, team_id) -> float:
    """己方防守区前沿(对手进攻进入方向)外侧 70px 的 x 坐标。"""
    c = gs.const
    area = _defensive_zone(gs, team_id)
    if team_id == c.BLUE_TEAM_ID:      # 防左区, 对手从右侧进入
        return area[0] + area[2] + 70.0
    return area[0] - 70.0              # 防右区, 对手从左侧进入


# ============================================================
#  计划与任务数据结构（遵循策略文档的字段设计）
# ============================================================

@dataclass
class Task:
    task_id: str                                   # 任务ID
    task_type: str                                 # 任务类型
    target: tuple[float, float] | None = None      # 任务目标点
    priority: float = 1.0                          # 任务优先级(动态权重)
    params: dict[str, Any] = field(default_factory=dict)
    subject: PlayerKey | None = None               # mark 类任务: 被盯的对手


@dataclass
class AssignmentEdge:
    player_key: PlayerKey                          # 玩家key
    task: Task                                     # 分配的任务
    score: float                                   # 分数, 用于评估分配的合理性


@dataclass
class GLMPlan:
    situation: dict = field(default_factory=dict)          # 局势摘要
    mode: str = "PULL"                                     # 当前模式
    task2player: dict[PlayerKey, Task] = field(default_factory=dict)
    edges: list[AssignmentEdge] = field(default_factory=list)
    target_by_player: dict[PlayerKey, tuple[float, float]] = field(default_factory=dict)
    role_by_player: dict[PlayerKey, str] = field(default_factory=dict)
    mark_by_player: dict[PlayerKey, PlayerKey] = field(default_factory=dict)
    holder_key: PlayerKey | None = None                    # 己方持盘手
    chaser_key: PlayerKey | None = None                    # 追盘手
    catch_point: tuple[float, float] = (0.0, 0.0)          # 预测落点
    receiver_priority: tuple[PlayerKey, ...] = ()          # 传球优先级
    my_possession: bool = False


# ============================================================
#  教练 GLMTeamAgent：summary -> 打分 -> 全局最优分配
# ============================================================

class GLMTeamAgent(TeamAgentBase[GLMPlan]):
    """各模式基础任务权重(task_p), 运行中会按比分/时间动态修正。"""

    TASK_P: dict[str, dict[str, float]] = {
        "ATTACK":     {"hold": 12.0, "cut_deep": 1.00, "cut_mid": 0.80, "dump": 0.50},
        "DEFEND":     {"pressure": 1.20, "mark": 1.00, "cover": 0.80},
        "AIR_OURS":   {"chase": 1.10, "cut_deep": 1.00, "cut_mid": 0.70, "dump": 0.40},
        "AIR_THEIRS": {"orbit": 1.30, "mark": 1.00, "cover": 0.85},
        "CONTEST":    {"chase": 1.20, "orbit": 1.00, "mark": 0.70, "cover": 0.60},
        "PULL":       {"chase": 1.40, "cut_deep": 0.75, "cut_mid": 0.60, "cover": 0.65},
    }

    DEPTH: float = 80.0         # 深区接应压入得分区的深度
    DUMP_BACK: float = 95.0     # 兜底接应位于持盘手身后的距离

    def init(self, team_id, player_list: list[PlayerKey]):
        '''此函数接受teamID和所在队伍playerKey的列表'''
        self.team_id = team_id
        self.player_list = sorted(player_list, key=lambda k: k.player_id)
        self.memory: dict[str, Any] = {}                    # 全局记忆字典
        self._opp_key: PlayerKey | None = None              # 抢断窗口追踪: 对方持盘手
        self._opp_since_tick: int = 0                       # 对方本轮持盘开始的 tick
        self.task_p: dict[str, dict[str, float]] = {
            mode: dict(w) for mode, w in self.TASK_P.items()
        }

    # ---------- 局势摘要 ----------
    def _summary(self, gamestate: GameStateSnap) -> dict:
        """总结当前场上局势, 返回 situation 字典。"""
        gs = gamestate
        c = gs.const
        disc = gs.disc
        holder = disc.holder_key

        if holder is not None:
            self.memory["last_holder_team"] = holder.team_id
        last_team = self.memory.get("last_holder_team")

        if holder is not None:
            mode = "ATTACK" if holder.team_id == self.team_id else "DEFEND"
        elif disc.state == "flying":
            mode = "AIR_OURS" if last_team == self.team_id else "AIR_THEIRS"
        elif disc.state == "competing":
            mode = "CONTEST"
        else:                       # waiting / ground: 发盘或死球, 看落点归属
            mode = "PULL"

        if holder is not None:
            possession = holder.team_id == self.team_id
        elif mode == "AIR_OURS":
            possession = True
        elif mode == "AIR_THEIRS":
            possession = False
        else:                       # PULL: 谁的发盘点近归谁
            my_pull = c.BLUE_TEAM_PULL if self.team_id == c.BLUE_TEAM_ID else c.RED_TEAM_PULL
            op_pull = c.RED_TEAM_PULL if self.team_id == c.BLUE_TEAM_ID else c.BLUE_TEAM_PULL
            possession = _dist2d(disc.pos, my_pull) <= _dist2d(disc.pos, op_pull)

        my_score = gs.score[self.team_id]
        opp_score = gs.score[1 - self.team_id]
        time_left = max(0.0, c.MAX_TIME - gs.tick * gs.delta_time)

        # 追踪对方持盘时长: 对方 2s 内必传, 接近时限即进入"抢断窗口",
        # 全队切换为卡航线/贴身拼抢(赢了=断球, 输了=对方接盘, 不亏)
        opp_hold_time = 0.0
        if holder is not None and holder.team_id != self.team_id \
                and disc.state == "catched":
            if self._opp_key != holder:
                self._opp_key = holder
                self._opp_since_tick = gs.tick
            opp_hold_time = (gs.tick - self._opp_since_tick) * gs.delta_time
        else:
            self._opp_key = None

        return {
            "mode": mode,
            "possession": bool(possession),
            "holder_key": holder if (holder is not None and holder.team_id == self.team_id) else None,
            "opp_holder": holder if (holder is not None and holder.team_id != self.team_id) else None,
            "opp_hold_time": opp_hold_time,
            "catch_point": _predict_catch_point(gs),
            "score_diff": my_score - opp_score,
            "time_left": time_left,
            "urgency": _clamp(1.0 - time_left / c.MAX_TIME, 0.0, 1.0),
        }

    # ---------- 动态权重 ----------
    def _dynamic_weights(self, sit: dict) -> dict[str, float]:
        """按比分差与比赛紧迫度实时修正当前模式的任务权重。"""
        w = dict(self.task_p[sit["mode"]])
        diff = sit["score_diff"]
        urg = sit["urgency"]
        if diff < 0:
            # 落后: 越接近终局越压深路, 减少倒脚
            w["cut_deep"] = w.get("cut_deep", 0.0) * (1.0 + 0.6 * urg)
            w["dump"] = w.get("dump", 0.0) * 0.75
            w["cover"] = w.get("cover", 0.0) * 0.9
        elif diff > 0:
            # 领先: 控节奏, 多兜底, 少冒险
            w["dump"] = w.get("dump", 0.0) * (1.0 + 0.4 * urg)
            w["cut_deep"] = w.get("cut_deep", 0.0) * 0.85
        return w

    # ---------- 任务生成 ----------
    def _gen_tasks(self, gs: GameStateSnap, sit: dict) -> list[Task]:
        mode = sit["mode"]
        w = self._dynamic_weights(sit)
        my_team = gs.team_list[self.team_id]
        holder = sit["holder_key"]

        if mode == "ATTACK":
            return self._gen_attack(gs, sit, w, holder)
        if mode == "DEFEND":
            return self._gen_defend(gs, sit, w, holder)
        if mode == "AIR_OURS":
            tasks = [Task("chase", "chase", None, w["chase"])]
            tasks += self._gen_cutters(gs, sit, w)
            return tasks
        if mode in ("AIR_THEIRS", "CONTEST"):
            tasks = [Task("orbit", "orbit", None, w["orbit"])]
            if mode == "CONTEST":
                tasks.insert(0, Task("chase", "chase", None, w["chase"]))
            tasks += self._gen_marks(gs, sit, w)
            tasks += self._gen_covers(gs, w, count=2)
            return tasks
        # PULL / GROUND
        tasks = [Task("chase", "chase", None, w["chase"])]
        tasks += self._gen_covers(gs, w, count=2)
        tasks += self._gen_cutters(gs, sit, w)
        return tasks

    def _gen_attack(self, gs, sit, w, holder) -> list[Task]:
        tasks: list[Task] = []
        if holder is None:
            return tasks
        holder_snap = self._snap_by_key(gs, holder)
        if holder_snap is None:
            return tasks
        tasks.append(Task("hold", "hold", None, w["hold"], {"holder": holder}))
        tasks += self._gen_cutters(gs, sit, w, holder_pos=holder_snap.pos)
        return tasks

    def _gen_defend(self, gs, sit, w, holder) -> list[Task]:
        """防守: 施压持盘手 + 盯人 + 纵深保护; 抢断窗口全员卡航线。"""
        tasks: list[Task] = [Task("pressure", "pressure", None, w["pressure"])]
        tasks += self._gen_marks(gs, sit, w)
        if sit.get("opp_hold_time", 0.0) >= STEAL_JUMP_T:
            # 抢断窗口: 对方马上被迫出球, 放弃静态纵深, 改为贴住最开放的
            # 两名接应者(拼抢 50/50: 赢=断球, 输=对方接盘, 期望为正)
            for i, key in enumerate(self._open_opp_rank(gs, sit)[:2]):
                tasks.append(Task(f"lane_{i}", "lane", None,
                                  w["cover"] * 1.3, subject=key))
        else:
            tasks += self._gen_covers(gs, w, count=2)
        # 对手人多于盯人任务时, 补充盯人候选防止漏防
        op_team = gs.team_list[1 - self.team_id]
        cutters = [p for p in op_team.player_list
                   if holder is None or p.player_key != holder]
        if len(cutters) > max(0, len(self.player_list) - 1):
            tasks.append(Task("cover_extra", "cover",
                              _bound(gs, (_cover_front_x(gs, self.team_id),
                                          gs.const.GAME_SIZE[1] * 0.5)),
                              w.get("cover", 0.8)))
        return tasks

    def _open_opp_rank(self, gs, sit) -> list[PlayerKey]:
        """对方无盘队员按 开放度+威胁度 排序(越开放/越靠近本方端区越靠前)。"""
        holder = sit["opp_holder"]
        my_team = gs.team_list[self.team_id]
        op_team = gs.team_list[1 - self.team_id]
        zone_c = _attack_zone_center(gs, 1 - self.team_id)   # 本方防守的端区中心
        ranked: list[tuple[float, PlayerKey]] = []
        for p in op_team.player_list:
            if holder is not None and p.player_key == holder:
                continue
            open_ = min((_dist2d(q.pos, p.pos) for q in my_team.player_list),
                        default=1e9)
            danger = -_dist2d(p.pos, zone_c)             # 越近本方端区越危险
            ranked.append((open_ * 1.0 + danger * 0.6, p.player_key))
        ranked.sort(key=lambda t: -t[0])
        return [k for _, k in ranked]

    def _gen_cutters(self, gs, sit, w, holder_pos=None) -> list[Task]:
        """为每名非持盘队员生成 深区/中路/兜底 三种跑位候选。"""
        c = gs.const
        ad = self._attack_dir()
        score_line = _score_line(gs, self.team_id)
        deep_x = score_line + ad * self.DEPTH
        anchor = holder_pos if holder_pos is not None else sit["catch_point"]
        my_team = gs.team_list[self.team_id]

        tasks: list[Task] = []
        for p in my_team.player_list:
            if sit["holder_key"] is not None and p.player_key == sit["holder_key"]:
                continue
            i = p.player_key.player_id
            lane_y = self._home_y(gs, i)
            deep_y = anchor[1] + (60.0 if i % 2 == 0 else -60.0)
            tasks.append(Task(f"cut_deep_{i}", "cut_deep",
                              _bound(gs, (deep_x, deep_y)), w.get("cut_deep", 0.8)))
            mid_x = anchor[0] + (deep_x - anchor[0]) * 0.55
            tasks.append(Task(f"cut_mid_{i}", "cut_mid",
                              _bound(gs, (mid_x, lane_y)), w.get("cut_mid", 0.7)))
            if w.get("dump", 0.0) > 0.0:
                dump_y = anchor[1] + (85.0 if i % 2 == 0 else -85.0)
                tasks.append(Task(f"dump_{i}", "dump",
                                  _bound(gs, (anchor[0] - ad * self.DUMP_BACK, dump_y)),
                                  w["dump"]))
        return tasks

    def _gen_marks(self, gs, sit, w) -> list[Task]:
        """对对手每名无盘队员生成盯人任务。"""
        tasks: list[Task] = []
        holder = gs.disc.holder_key
        op_team = gs.team_list[1 - self.team_id]
        for p in op_team.player_list:
            if holder is not None and p.player_key == holder:
                continue        # 持盘手由 pressure/orbit 负责
            tasks.append(Task(f"mark_{p.player_key.player_id}", "mark",
                              None, w["mark"], subject=p.player_key))
        return tasks

    def _gen_covers(self, gs, w, count: int = 2) -> list[Task]:
        """防守区前沿纵深保护任务。"""
        c = gs.const
        fx = _cover_front_x(gs, self.team_id)
        h = c.GAME_SIZE[1]
        ys = [h * 0.30, h * 0.70, h * 0.50][:max(1, count)]
        return [Task(f"cover_{i}", "cover", _bound(gs, (fx, y)), w["cover"])
                for i, y in enumerate(ys)]

    # ---------- 打分公式：玩家与任务的适配度 ----------
    def _score(self, gs: GameStateSnap, sit: dict, player: "PlayerSnap", task: Task) -> float:
        tt = task.task_type
        pos = player.pos
        w = task.priority

        if tt == "hold":
            # 只有持盘手能承担持盘任务, 其他人绝对不抢
            return 1e6 if task.params.get("holder") == player.player_key else -1e6

        if tt in ("cut_deep", "cut_mid", "dump"):
            t = task.target
            d = _dist2d(pos, t)
            open_ = min(self._nearest_opp_dist(gs, t), 180.0)
            lane_pen = abs(t[1] - self._home_y(gs, player.player_key.player_id))
            adv = (t[0] - pos[0]) * self._attack_dir()
            # 深跑是战略性投入, 距离惩罚轻(0.10), 让最靠前的队员优先压入端区;
            # 中路/兜底按普通代价(0.32)就近分配
            dist_cost = 0.10 if tt == "cut_deep" else 0.32
            in_zone = 400.0 if (tt == "cut_deep" and self._in_attack_zone(gs, t)) else 0.0
            return w * (520.0 + open_ * 0.55 - d * dist_cost - lane_pen * 0.45
                        + adv * 0.12 + in_zone)

        if tt == "chase":
            cp = sit["catch_point"]
            return w * (700.0 - _dist2d(pos, cp) * 0.75)

        if tt == "orbit":
            cp = sit["catch_point"]
            return w * (500.0 - abs(_dist2d(pos, cp) - ORBIT_RADIUS) * 0.6)

        if tt == "pressure":
            ph = self._snap_by_key(gs, sit["opp_holder"])
            if ph is None:
                return -1e6
            d = _dist2d(pos, ph.pos)
            # 越接近理想施压距离越好; 靠太近会 touch 犯规
            return w * (650.0 - abs(d - PRESSURE_GAP) * 1.8)

        if tt == "mark":
            subj = self._snap_by_key(gs, task.subject) if task.subject is not None else None
            if subj is None:
                return -1e6
            gt = _goal_side_point(gs, self.team_id, subj.pos)
            return w * (620.0 - _dist2d(pos, gt) * 0.6 - _dist2d(pos, subj.pos) * 0.3)

        if tt == "lane":
            # 抢断卡位: 离目标接应者越近越该由你去贴
            subj = self._snap_by_key(gs, task.subject) if task.subject is not None else None
            if subj is None:
                return -1e6
            return w * (600.0 - _dist2d(pos, subj.pos) * 0.7)

        if tt == "cover":
            t = task.target
            return w * (480.0 - _dist2d(pos, t) * 0.35
                        - abs(t[1] - self._home_y(gs, player.player_key.player_id)) * 0.3)

        return w * 100.0

    # ---------- 全局最优分配（位掩码 DP, 优于逐任务贪心） ----------
    def _plan(self, gs, sit, players: list["PlayerSnap"], tasks: list[Task],
              scores: list[list[float]]) -> dict[PlayerKey, Task]:
        n = len(players)
        m = len(tasks)
        NEG = float("-inf")
        dp: dict[int, float] = {0: 0.0}
        parent: dict[tuple[int, int], tuple[int, int]] = {}

        for j in range(m):
            ndp: dict[int, float] = {}
            for mask, val in dp.items():
                # 丢弃任务 j
                if val > ndp.get(mask, NEG):
                    ndp[mask] = val
                    parent[(j, mask)] = (mask, -1)
                # 或把任务 j 分给某个未用的队员
                for p in range(n):
                    bit = 1 << p
                    if mask & bit:
                        continue
                    nm = mask | bit
                    v = val + scores[p][j]
                    if v > ndp.get(nm, NEG):
                        ndp[nm] = v
                        parent[(j, nm)] = (mask, p)
            dp = ndp

        if not dp:
            return {}
        best_mask = max(dp, key=lambda k: dp[k])

        assign: dict[PlayerKey, Task] = {}
        mask = best_mask
        for j in range(m - 1, -1, -1):
            prev_mask, p = parent[(j, mask)]
            if p >= 0:
                assign[players[p].player_key] = tasks[j]
                mask = prev_mask
        return assign

    # ---------- 主流程 ----------
    def agent(self, gamestate: GameStateSnap) -> GLMPlan | None:
        '''此函数接受游戏快照，返还下一帧的作战计划'''
        gs = gamestate
        sit = self._summary(gs)
        mode = sit["mode"]
        tasks = self._gen_tasks(gs, sit)
        players = list(gs.team_list[self.team_id].player_list)
        scores = [[self._score(gs, sit, p, t) for t in tasks] for p in players]
        task2player = self._plan(gs, sit, players, tasks, scores)

        plan = GLMPlan(situation=sit, mode=mode, task2player=task2player,
                       holder_key=sit["holder_key"], catch_point=sit["catch_point"],
                       my_possession=sit["possession"])

        # 记录分配边(玩家-任务-适配度), 供复盘/评估分配质量
        p_index = {p.player_key: i for i, p in enumerate(players)}
        t_index = {id(t): j for j, t in enumerate(tasks)}
        for key, task in task2player.items():
            pi, ti = p_index.get(key), t_index.get(id(task))
            if pi is not None and ti is not None:
                plan.edges.append(AssignmentEdge(player_key=key, task=task,
                                                 score=scores[pi][ti]))

        cp = sit["catch_point"]
        for key, task in task2player.items():
            p = self._snap_by_key(gs, key)
            if p is None:
                continue
            tt = task.task_type
            plan.role_by_player[key] = tt
            if tt == "hold":
                plan.target_by_player[key] = _bound(gs, p.pos)
            elif tt == "mark" and task.subject is not None:
                plan.mark_by_player[key] = task.subject
                subj = self._snap_by_key(gs, task.subject)
                if subj is not None:
                    plan.target_by_player[key] = _bound(
                        gs, _goal_side_point(gs, self.team_id, subj.pos))
            elif tt == "pressure":
                # 施压持盘手: 站到持盘手与本方球门一侧之间, 压缩出球角度
                ph = self._snap_by_key(gs, sit["opp_holder"])
                if ph is not None:
                    plan.target_by_player[key] = _bound(
                        gs, _goal_side_point(gs, self.team_id, ph.pos, gap=PRESSURE_GAP))
            elif tt == "lane" and task.subject is not None:
                # 抢断卡位: 贴住对方最开放的接应者(进入其接盘半径)
                subj = self._snap_by_key(gs, task.subject)
                if subj is not None:
                    plan.target_by_player[key] = _bound(gs, subj.pos)
            elif tt == "chase":
                plan.chaser_key = key
                plan.target_by_player[key] = _bound(gs, cp)
            elif tt == "orbit":
                d = _dist2d(p.pos, cp)
                if d <= ORBIT_RADIUS or d <= 1e-6:
                    plan.target_by_player[key] = _bound(gs, p.pos)
                else:
                    k = ORBIT_RADIUS / d
                    plan.target_by_player[key] = _bound(gs, (cp[0] + (p.pos[0] - cp[0]) * k,
                                                             cp[1] + (p.pos[1] - cp[1]) * k))
            elif task.target is not None:
                plan.target_by_player[key] = _bound(gs, task.target)

        # 未分配到任务的队员回位到本位车道
        for p in players:
            if p.player_key not in plan.target_by_player:
                plan.target_by_player[p.player_key] = _bound(
                    gs, (p.pos[0], self._home_y(gs, p.player_key.player_id)))
                plan.role_by_player[p.player_key] = "idle"

        if mode in ("ATTACK", "AIR_OURS"):
            plan.receiver_priority = self._rank_receivers(gs, sit, plan)
        return plan

    # ---------- 传球接应者排序（供持盘手执行时使用） ----------
    def _rank_receivers(self, gs, sit, plan: GLMPlan) -> tuple[PlayerKey, ...]:
        holder = sit["holder_key"]
        if holder is None:
            return ()
        holder_snap = self._snap_by_key(gs, holder)
        if holder_snap is None:
            return ()
        anchor = holder_snap.pos
        op_team = gs.team_list[1 - self.team_id]
        scored: list[tuple[float, PlayerKey]] = []

        for key in plan.target_by_player:
            if key == holder:
                continue
            recv = self._snap_by_key(gs, key)
            if recv is None:
                continue
            target = plan.target_by_player.get(key, recv.pos)
            lead = self._lead_point(gs, anchor, recv.pos, target)
            open_ = min(self._nearest_opp_dist(gs, lead), 200.0)
            lane = self._lane_clearance(gs, op_team, anchor, lead)
            dist = _dist2d(anchor, lead)
            run_need = _dist2d(recv.pos, lead)
            forward = (lead[0] - anchor[0]) * self._attack_dir()
            s = (open_ * 1.2 + min(lane, 150.0) - dist * 0.30 - run_need * 0.25
                 + forward * 0.5)
            if self._in_attack_zone(gs, lead):
                s += 800.0     # 落点已在对方端区内: 一传到位直接得分, 强烈优先
            # 对手离落点比接应者更近(>15px): 这一传大概率被截, 弃用
            if open_ < run_need - 15.0:
                s -= 3000.0
            scored.append((s, key))

        scored.sort(key=lambda item: (-item[0], item[1].player_id))
        return tuple(key for _s, key in scored)

    def _lead_point(self, gs, anchor, recv_pos, recv_target) -> tuple[float, float]:
        """接应者在其跑动能力范围内能到达的前置点。"""
        dist = _dist2d(anchor, recv_pos)
        t = _clamp(dist / THROW_SPEED_REF, T_MIN, T_MAX)
        max_run = gs.const.PLAYER_SPEED * t * RUN_FACTOR
        return _toward(recv_pos, recv_target, max_run)

    def _lane_clearance(self, gs, op_team, a, b) -> float:
        return min((self._point_segment_dist(p.pos, a, b) for p in op_team.player_list),
                   default=1e9)

    @staticmethod
    def _point_segment_dist(point, a, b) -> float:
        ax, ay = a
        bx, by = b
        px, py = point
        abx, aby = bx - ax, by - ay
        den = abx * abx + aby * aby
        if den <= 1e-6:
            return hypot(px - ax, py - ay)
        t = _clamp(((px - ax) * abx + (py - ay) * aby) / den, 0.0, 1.0)
        return hypot(px - (ax + abx * t), py - (ay + aby * t))

    # ---------- 小工具 ----------
    def _attack_dir(self) -> int:
        return 1 if self.team_id == 0 else -1

    def _home_y(self, gs, player_id: int) -> float:
        h = gs.const.GAME_SIZE[1]
        n = max(1, len(self.player_list))
        return h * (player_id + 1) / (n + 1)

    def _in_attack_zone(self, gs, pos) -> bool:
        return (pos[0] - _score_line(gs, self.team_id)) * self._attack_dir() >= 0.0

    def _nearest_opp_dist(self, gs, pos) -> float:
        op_team = gs.team_list[1 - self.team_id]
        return min((_dist2d(p.pos, pos) for p in op_team.player_list), default=1e9)

    def _snap_by_key(self, gs, key) -> "PlayerSnap | None":
        if key is None:
            return None
        try:
            return gs.team_list[key.team_id].player_list[key.player_id]
        except (IndexError, AttributeError):
            return None


# ============================================================
#  队员 GLMAgent：读取 plan 中的 Task 并执行
# ============================================================

class GLMAgent(AgentBase[GLMPlan]):
    THROW_COOLDOWN: float = 0.15

    def init(self, player_key: PlayerKey) -> None:
        self.player_key = player_key
        self.throw_cooldown = 0.0
        self.hold_ticks = 0
        self._seeking_disc = False   # 本帧是否在争抢落点(豁免犯规圈推离)

    def agent(self, gamestate: GameStateSnap, plan: GLMPlan | None = None) -> list[Intent]:
        gs = gamestate
        c = gs.const
        dt = gs.delta_time
        me = self._me(gs)
        disc = gs.disc
        self.throw_cooldown = max(0.0, self.throw_cooldown - dt)

        # 持盘: 只允许出盘(持盘手禁止移动, 且必须在持盘时限内传出)
        if me.hold_disc and disc.holder_key == self.player_key and disc.state == "catched":
            self.hold_ticks += 1
            return self._throw_logic(gs, me, plan)
        self.hold_ticks = 0

        # 空盘: 满足反作弊与竞速条件才出手抓捕
        catch = self._catch_intent(gs, me, plan)
        if catch is not None:
            return [catch]

        # 其余情况按任务跑位
        target = self._task_target(gs, me, plan)
        return self._move_toward(gs, me, target, plan)

    # ---------- 传盘 ----------
    def _throw_logic(self, gs, me, plan) -> list[Intent]:
        if self.throw_cooldown > 0.0:
            return []
        c = gs.const
        hold_time = self.hold_ticks * gs.delta_time
        # 刚赢得球权时, 队伍计划往往还是争盘/空中模式的旧计划(接应者目标
        # 尚为 orbit 观察点)。等接应者转入进攻跑位再传, 否则人盘分家必掉球。
        if plan is not None and plan.mode != "ATTACK" and hold_time < c.MAX_HOLD_TIME - FORCE_THROW_LEFT:
            return []
        if hold_time < MIN_HOLD_BEFORE_THROW:
            return []
        ad = 1 if self.player_key.team_id == 0 else -1
        ranked = list(plan.receiver_priority) if plan is not None and plan.receiver_priority \
            else self._own_rank(gs, me)
        target_by_player = plan.target_by_player if plan is not None else {}

        deadline = c.MAX_HOLD_TIME - FORCE_THROW_LEFT
        panic_mode = hold_time >= deadline
        best: tuple[float, tuple[float, float, float]] | None = None
        for key in ranked:
            if key == self.player_key:
                continue
            recv = self._snap_by_key(gs, key)
            if recv is None:
                continue
            target = target_by_player.get(key, recv.pos)
            solved = self._solve_throw(gs, me.pos, recv.pos, target,
                                       min_d=1.0 if panic_mode else 25.0)
            if solved is None:
                continue
            motion, lead = solved
            open_ = min(self._nearest_opp_dist(gs, lead), 200.0)
            op_team = gs.team_list[1 - self.player_key.team_id]
            lane = self._lane_clearance(op_team, me.pos, lead)
            dist = _dist2d(me.pos, lead)
            run_need = _dist2d(recv.pos, lead)
            # 接跑路径畅通度: 对手骑在接应者跑动路线上 = 必被减速迟到,
            # 盘落地吃 stall, 这类候选直接否决
            path_clear = self._lane_clearance(op_team, recv.pos, lead)
            forward = (lead[0] - me.pos[0]) * ad
            s = (open_ * 1.2 + min(lane, 150.0) - dist * 0.30 - run_need * 0.25
                 + forward * 0.5)
            if path_clear < 30.0:
                s -= 2000.0
            if self._in_attack_zone(gs, lead):
                s += 800.0     # 落点在端区内: 直接得分传
            if open_ < run_need - 15.0:
                s -= 3000.0
            if best is None or s > best[0]:
                best = (s, motion)

        if best is None:
            if not panic_mode:
                return []
            # 兜底: 与其干持到 stall 送权, 不如向进攻端区方向长传赌一次空中争抢
            motion = self._hail_mary(gs, me)
            if motion is None:
                return []
            best = (0.0, motion)

        score, motion = best
        # 抢断博弈: 对方约在 1.1s 持盘时开启拼抢窗口, 我方在其之前用次优
        # 选择出球, 不给对方贴身 50/50 的机会(除非最优解是被彻底封锁的坏传)
        if hold_time >= STEAL_RISK_T and score > -500.0:
            self.throw_cooldown = self.THROW_COOLDOWN
            return [ThrowIntent(disc_id=0, motion=motion)]
        if score >= 130.0 or hold_time >= deadline:
            self.throw_cooldown = self.THROW_COOLDOWN
            return [ThrowIntent(disc_id=0, motion=motion)]
        return []

    def _solve_throw(self, gs, holder_pos, recv_pos, recv_target, min_d: float = 25.0):
        """解析解传球。

        约束: 盘出手时 z=2(apply 会 +2), 水平匀速, 纵向 z(t) = 2 + vz*t - g/2*t^2。
        取 vz = g/2 * T, 则盘恰好在 t = T 回到可接高度(下落支起点),
        再令水平速度 = 航程/T, 落点即接应点, 误差仅剩离散积分的小量。
        """
        g = -gs.const.GRAVITY
        t = _clamp(_dist2d(holder_pos, recv_pos) / THROW_SPEED_REF, T_MIN, T_MAX)
        lead = (recv_pos[0], recv_pos[1])
        for _ in range(3):      # 飞行时间 <-> 前置点 迭代收敛
            max_run = gs.const.PLAYER_SPEED * t * RUN_FACTOR
            lead = _toward(recv_pos, recv_target, max_run)
            t = _clamp(_dist2d(holder_pos, lead) / THROW_SPEED_REF, T_MIN, T_MAX)

        dx = lead[0] - holder_pos[0]
        dy = lead[1] - holder_pos[1]
        d = hypot(dx, dy)
        if d < min_d:
            return None
        h = d / t
        vx = dx / d * h
        vy = dy / d * h
        vz = g * t / 2.0
        # 保证反作弊最低盘速
        speed = sqrt(vx * vx + vy * vy + vz * vz)
        min_v = gs.const.MIN_VELOCITY * 1.05
        if speed < min_v:
            k = min_v / max(h, 1.0)
            vx *= k
            vy *= k
        return (round(vx, 2), round(vy, 2), round(vz, 2)), lead

    def _hail_mary(self, gs, me) -> tuple[float, float, float] | None:
        '''panic 兜底: 向进攻端区方向长传解围。

        落地同样会吃 stall 犯规, 但给队友留了空中争抢机会, 严格优于干持送权。
        '''
        dirn = self._attack_dir()
        x = _score_line(gs, self.team_id) + dirn * 150.0
        y = _clamp(me.pos[1], gs.const.GAME_SIZE[1] * 0.25, gs.const.GAME_SIZE[1] * 0.75)
        solved = self._solve_throw(gs, me.pos, (x, y), (x, y), min_d=1.0)
        return None if solved is None else solved[0]

    def _own_rank(self, gs, me) -> tuple[PlayerKey, ...]:
        my_team = gs.team_list[self.player_key.team_id]
        others = [p.player_key for p in my_team.player_list if p.player_key != self.player_key]
        others.sort(key=lambda k: (_dist2d(me.pos, self._snap_by_key(gs, k).pos)
                                   if self._snap_by_key(gs, k) is not None else 1e9))
        return tuple(others)

    def _lane_clearance(self, op_team, a, b) -> float:
        return min((self._seg_dist(p.pos, a, b) for p in op_team.player_list), default=1e9)

    @staticmethod
    def _seg_dist(point, a, b) -> float:
        ax, ay = a
        bx, by = b
        px, py = point
        abx, aby = bx - ax, by - ay
        den = abx * abx + aby * aby
        if den <= 1e-6:
            return hypot(px - ax, py - ay)
        t = _clamp(((px - ax) * abx + (py - ay) * aby) / den, 0.0, 1.0)
        return hypot(px - (ax + abx * t), py - (ay + aby * t))

    # ---------- 接盘 ----------
    def _catch_intent(self, gs, me, plan) -> CatchIntent | None:
        c = gs.const
        disc = gs.disc
        if disc.holder_key is not None or me.hold_disc:
            return None
        # 只在 flying/waiting 出手。competing 一律不碰:
        # 框架在 competing 裁决瞬间可能接受基于旧快照的重复 CatchIntent,
        # 把已裁决的持盘权重新打回 competing(状态机竞态), 且输赢只是掷硬币。
        if disc.state not in ("flying", "waiting"):
            return None
        if disc.pos[2] > c.CATCH_HIGHT:
            return None
        dxy = (disc.pos[0], disc.pos[1])
        d = _dist2d(me.pos, dxy)
        if d > c.CATCH_DISTANCE:
            return None
        # 竞速判断: 明显比所有对手更接近才出手, 输掉竞速去抢 = 50% 硬币 + touch 风险
        # (抢断窗口例外: 对方被迫出球, 拼抢 50/50 赢=断球, 输=对方接盘, EV 为正)
        op_team = gs.team_list[1 - self.player_key.team_id]
        opd = min((_dist2d(p.pos, dxy) for p in op_team.player_list), default=1e9)
        margin = CATCH_MARGIN_FLYING if disc.state == "flying" else CATCH_MARGIN_WAITING
        steal = plan is not None and plan.situation.get("opp_hold_time", 0.0) >= STEAL_JUMP_T
        if steal:
            margin = -STEAL_MARGIN
        # 同时要求自己是全队最近的, 避免队友扎堆重复提交接盘被反作弊拒绝
        my_team = gs.team_list[self.player_key.team_id]
        mate_d = min((_dist2d(p.pos, dxy) for p in my_team.player_list
                      if p.player_key != self.player_key), default=1e9)
        if d > mate_d + 2.0:
            return None
        if d + margin < opd or opd > 1e8:
            return CatchIntent(disc_id=0)
        return None

    # ---------- 移动 ----------
    def _task_target(self, gs, me, plan) -> tuple[float, float]:
        role = plan.role_by_player.get(self.player_key, "idle") if plan is not None else "idle"
        disc = gs.disc

        # 空中来盘: 只要我是最接近盘的队友且竞速能赢对手, 就奔向预测落点
        # (任务中途被重新分配也不怕, 落点就在接应路径上; 对手传球同理=拦截)
        self._seeking_disc = False     # 本帧是否在争抢落点(豁免犯规圈推离)
        if disc.state == "flying" and disc.holder_key is None:
            cp = _predict_catch_point(gs)
            dxy = (disc.pos[0], disc.pos[1])
            my_d = _dist2d(me.pos, cp)
            my_team = gs.team_list[self.player_key.team_id]
            op_team = gs.team_list[1 - self.player_key.team_id]
            mate_d = min((_dist2d(p.pos, cp) for p in my_team.player_list
                          if p.player_key != self.player_key), default=1e9)
            opd = min((_dist2d(p.pos, cp) for p in op_team.player_list), default=1e9)
            # 竞速门槛必须显著高于 CatchIntent 的 12px 领先要求:
            # 以 5~25px 的微弱优势冲落点 = 输掉竞速后站在 36px 犯规圈内,
            # 对手接盘瞬间必吃 touch; 只有明显更近才值得拼断球
            if my_d <= mate_d and my_d + 30.0 < opd:
                self._seeking_disc = True
                return _bound(gs, cp)

        if role == "mark" and plan is not None:
            subj_key = plan.mark_by_player.get(self.player_key)
            subj = self._snap_by_key(gs, subj_key)
            if subj is not None:
                # 抢断窗口: 收缩到接盘半径内, 卡在持盘手与被盯人之间拼抢航线
                if plan.situation.get("opp_hold_time", 0.0) >= STEAL_JUMP_T:
                    ph = self._op_holder(gs)
                    if ph is not None:
                        return _bound(gs, _ball_side_point(subj.pos, ph.pos))
                return _bound(gs, _goal_side_point(gs, self.player_key.team_id, subj.pos))

        if role == "chase" and disc.state in ("flying", "waiting", "competing", "ground"):
            cp = _predict_catch_point(gs)
            # 静止盘(发球/落地球)必争: 赢=球权, 输=犯规 reset 与让球等价,
            # 期望为正, 除对方 60px 外无脑冲
            op_team = gs.team_list[1 - self.player_key.team_id]
            my_d = _dist2d(me.pos, cp)
            opd = min((_dist2d(p.pos, cp) for p in op_team.player_list), default=1e9)
            if disc.state in ("waiting", "ground") or opd > 60.0 or my_d + 30.0 < opd:
                self._seeking_disc = True
                return _bound(gs, cp)
            return self._orbit_point(cp, me.pos)

        if role == "orbit" and disc.state in ("flying", "competing"):
            return self._orbit_point(_predict_catch_point(gs), me.pos)

        if plan is not None:
            t = plan.target_by_player.get(self.player_key)
            if t is not None:
                return _bound(gs, t)

        # 无 plan 兜底: 空盘追落点, 有盘回本位
        if disc.holder_key is None and disc.state in ("flying", "waiting", "competing"):
            return _bound(gs, _predict_catch_point(gs))
        return _bound(gs, (me.pos[0], self._home_y(gs)))

    @staticmethod
    def _orbit_point(cp, my_pos) -> tuple[float, float]:
        d = _dist2d(my_pos, cp)
        if d <= ORBIT_RADIUS or d <= 1e-6:
            return (my_pos[0], my_pos[1])       # 已在安全圈上, 原地待命
        k = ORBIT_RADIUS / d
        return (cp[0] + (my_pos[0] - cp[0]) * k, cp[1] + (my_pos[1] - cp[1]) * k)

    def _move_toward(self, gs, me, target, plan=None) -> list[Intent]:
        target = _bound(gs, target)
        op_holder = self._op_holder(gs)
        if op_holder is not None:
            # 与对方持盘手保持安全距离(含路径避圈), 杜绝 touch 犯规
            target = _keep_away(target, op_holder.pos, NO_TOUCH, me.pos)
            target = _detour_target(target, op_holder.pos, NO_TOUCH, me.pos)
        elif gs.disc.holder_key is None and not self._seeking_disc:
            # 空盘口袋: 对方接盘瞬间站在 36px 内必吃 touch。
            # 我方传出的盘(AIR_OURS): 本方最接近落点的队员就是接盘人, 放行进场;
            # 其余我方队员仍退出(自己人贴着接盘人 = 我方 self touch)。
            # 对方扔的盘: 我方非争抢者一律退出口袋。
            cp = _predict_catch_point(gs)
            if plan is not None and plan.mode == "AIR_OURS":
                my_d = _dist2d(me.pos, cp)
                mate_d = min((_dist2d(p.pos, cp)
                              for p in gs.team_list[self.player_key.team_id].player_list
                              if p.player_key != self.player_key), default=1e9)
                if my_d <= mate_d + 10.0:
                    target = _bound(gs, target)     # 本方接盘人放行
                else:
                    target = _keep_away(target, cp, NO_TOUCH, me.pos)
                    target = _detour_target(target, cp, NO_TOUCH, me.pos)
            else:
                target = _keep_away(target, cp, NO_TOUCH, me.pos)
                target = _detour_target(target, cp, NO_TOUCH, me.pos)
        step = _step(me.pos, target, gs.const.PLAYER_SPEED, gs.delta_time)
        return [MoveIntent(target_pos=(float(step[0]), float(step[1])))]

    # ---------- 查询 ----------
    def _me(self, gs) -> "PlayerSnap":
        return gs.team_list[self.player_key.team_id].player_list[self.player_key.player_id]

    def _snap_by_key(self, gs, key) -> "PlayerSnap | None":
        if key is None:
            return None
        try:
            return gs.team_list[key.team_id].player_list[key.player_id]
        except (IndexError, AttributeError):
            return None

    def _op_holder(self, gs) -> "PlayerSnap | None":
        key = gs.disc.holder_key
        if key is None or key.team_id == self.player_key.team_id:
            return None
        return self._snap_by_key(gs, key)

    def _home_y(self, gs) -> float:
        h = gs.const.GAME_SIZE[1]
        team = gs.team_list[self.player_key.team_id]
        n = max(1, len(team.player_list))
        return h * (self.player_key.player_id + 1) / (n + 1)

    def _in_attack_zone(self, gs, pos) -> bool:
        team_id = self.player_key.team_id
        ad = 1 if team_id == 0 else -1
        return (pos[0] - _score_line(gs, team_id)) * ad >= 0.0

    def _nearest_opp_dist(self, gs, pos) -> float:
        op_team = gs.team_list[1 - self.player_key.team_id]
        return min((_dist2d(p.pos, pos) for p in op_team.player_list), default=1e9)


__all__ = ["Task", "AssignmentEdge", "GLMPlan", "GLMTeamAgent", "GLMAgent"]


# ============================================================
#  启动脚本
# ============================================================

def run(player_num: int = 5, opponent: str = "tger", fps: int = 60, record: bool = False):
    """启动一局对局（调用 DiscGame.main）。

    参数:
    - player_num: 每队人数, 默认 5 (锦标赛规格 5v5)。
    - opponent:   "tger" 对抗内置 TgerAgent; "ds" 对抗 DSAgent;
                  "self" GLM 自弈; "empty" 对抗空 Agent。
    - fps:        帧率, 默认 60。
    - record:     是否录制对局到 records/ 目录。
    """
    from DiscGame import main as discui_main

    if opponent == "tger":
        from agents.tger_agent import TgerAgent, TgerCoach
        player_agent_list = [
            [GLMAgent() for _ in range(player_num)],
            [TgerAgent() for _ in range(player_num)],
        ]
        team_agent_list = [GLMTeamAgent(), TgerCoach()]
    elif opponent == "ds":
        from agents.DSAgent import DSAgent, DSCoach
        player_agent_list = [
            [GLMAgent() for _ in range(player_num)],
            [DSAgent() for _ in range(player_num)],
        ]
        team_agent_list = [GLMTeamAgent(), DSCoach()]
    elif opponent == "empty":
        from PlayerAgents import emptyPlayerAgent, emptyTeamAgent
        player_agent_list = [
            [GLMAgent() for _ in range(player_num)],
            [emptyPlayerAgent() for _ in range(player_num)],
        ]
        team_agent_list = [GLMTeamAgent(), emptyTeamAgent()]
    else:       # self
        player_agent_list = [
            [GLMAgent() for _ in range(player_num)],
            [GLMAgent() for _ in range(player_num)],
        ]
        team_agent_list = [GLMTeamAgent(), GLMTeamAgent()]

    discui_main(player_num, player_agent_list, team_agent_list, fps=fps, record=record)


if __name__ == "__main__":
    # 直接运行: python agents/glm_agent.py   (或 python -m agents.glm_agent)
    # 默认 GLMAgent(蓝) vs TgerAgent(红), 每队 5 人。
    import argparse

    parser = argparse.ArgumentParser(description="GLM Agent 飞盘游戏启动器")
    parser.add_argument("-n", "--player-num", type=int, default=5, help="每队人数 (默认 5)")
    parser.add_argument("-o", "--opponent", type=str, default="tger",
                        choices=["tger", "ds", "self", "empty"], help="对手类型 (默认 tger)")
    parser.add_argument("--fps", type=int, default=60, help="帧率 (默认 60)")
    parser.add_argument("--record", action="store_true", help="录制对局到 records/")
    args = parser.parse_args()

    run(player_num=args.player_num, opponent=args.opponent,
        fps=args.fps, record=args.record)
