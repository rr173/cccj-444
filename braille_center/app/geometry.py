# -*- coding: utf-8 -*-
"""凸点几何核验（纯函数，无状态）。

统一纸坐标约定
--------------
纸张宽 W、高 H，点坐标为整数格点，x ∈ [0, W-1]，y ∈ [0, H-1]。

正面：按该面读向加偏移。读向 LTR 时 x' = x + offset；RTL 时 x' = x - offset。
背面：先把横坐标翻成 W-1-x，再按背面自己的读向加背面自己的偏移，纵坐标不变。
因此同一夹具（同一纸张）并不要求两面沿用同一偏移，两面可独立选择纸型允许的
整数横向偏移；已经压印的面实际偏移固定，不得再改。

核验规则：
1. 任一点越出 [0, W-1] × [0, H-1] 即不合格；
2. 任一点落入装订留白矩形即不合格；
3. 正面任一凸点与背面任一凸点在统一纸坐标中的曼哈顿距离，低于纸型给定的
   最小距离即冲突，等于该距离允许。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable


@dataclass
class PaperType:
    id: str
    name: str
    width: int
    height: int
    # 该纸型允许的整数横向偏移（每面可独立选其中之一）
    allowed_offsets: list[int]
    # 正反面凸点在统一纸坐标中的最小曼哈顿距离，等于该值允许
    min_distance: int
    # 装订留白：四条边各自留白的宽度，坐标落在留白区域即不合格
    binding_margin: dict = field(
        default_factory=lambda: {"left": 0, "right": 0, "top": 0, "bottom": 0}
    )

    @classmethod
    def from_dict(cls, d: dict) -> "PaperType":
        m = dict(d.get("binding_margin") or {})
        margin = {
            "left": int(m.get("left", 0)),
            "right": int(m.get("right", 0)),
            "top": int(m.get("top", 0)),
            "bottom": int(m.get("bottom", 0)),
        }
        return cls(
            id=str(d["id"]),
            name=str(d.get("name", d["id"])),
            width=int(d["width"]),
            height=int(d["height"]),
            allowed_offsets=[int(v) for v in d["allowed_offsets"]],
            min_distance=int(d["min_distance"]),
            binding_margin=margin,
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "width": self.width,
            "height": self.height,
            "allowed_offsets": list(self.allowed_offsets),
            "min_distance": self.min_distance,
            "binding_margin": dict(self.binding_margin),
        }

    def in_margin(self, x: int, y: int) -> bool:
        m = self.binding_margin
        return (
            x < m["left"]
            or x >= self.width - m["right"]
            or y < m["top"]
            or y >= self.height - m["bottom"]
        )

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height


def direction_sign(read_direction: str) -> int:
    """读向对偏移的作用方向：LTR 沿 +x，RTL 沿 -x。"""
    rd = (read_direction or "LTR").upper()
    if rd == "LTR":
        return 1
    if rd == "RTL":
        return -1
    raise ValueError(f"未知读向: {read_direction}（仅支持 LTR/RTL）")


def transform_point(point, face: str, offset: int, width: int,
                    read_direction: str) -> tuple[int, int]:
    """单面点位栅格坐标 -> 统一纸坐标。"""
    x, y = int(point[0]), int(point[1])
    sign = direction_sign(read_direction)
    if face == "front":
        return x + sign * offset, y
    if face == "back":
        # 背面先镜像横坐标，再按背面自己的读向加背面自己的偏移
        return (width - 1 - x) + sign * offset, y
    raise ValueError(f"未知面: {face}")


def transform_face(points, face, offset, width, read_direction):
    return [transform_point(p, face, offset, width, read_direction) for p in points]


def manhattan(p1, p2) -> int:
    return abs(p1[0] - p2[0]) + abs(p1[1] - p2[1])


def verify_faces(paper: PaperType, front_points, back_points,
                 front_offset, back_offset,
                 front_read_direction="LTR", back_read_direction="LTR") -> dict:
    """双面核验：越界、装订留白、正反面凸点曼哈顿排斥。

    返回结构化结果，ok=True 才表示该纸张在给定定位下合格。
    """
    errors = []
    front_coords = transform_face(
        front_points, "front", front_offset, paper.width, front_read_direction
    )
    back_coords = transform_face(
        back_points, "back", back_offset, paper.width, back_read_direction
    )

    for face, coords in (("front", front_coords), ("back", back_coords)):
        for x, y in coords:
            if not paper.in_bounds(x, y):
                errors.append({
                    "code": "OUT_OF_BOUNDS",
                    "face": face, "point": [x, y],
                    "message": f"{face} 面凸点 ({x},{y}) 越出 {paper.width}x{paper.height} 纸张",
                })
            elif paper.in_margin(x, y):
                errors.append({
                    "code": "BINDING_MARGIN",
                    "face": face, "point": [x, y],
                    "message": f"{face} 面凸点 ({x},{y}) 落入装订留白 {paper.binding_margin}",
                })

    min_seen = None
    worst_pair = None
    for pf in front_coords:
        for pb in back_coords:
            d = manhattan(pf, pb)
            if min_seen is None or d < min_seen:
                min_seen, worst_pair = d, [pf, pb]
            if d < paper.min_distance:
                errors.append({
                    "code": "DOT_REPULSION",
                    "face": "front/back",
                    "front_point": list(pf), "back_point": list(pb),
                    "distance": d, "min_distance": paper.min_distance,
                    "message": (f"正面 {pf} 与背面 {pb} 曼哈顿距离 {d} "
                                f"< 最小距离 {paper.min_distance}"),
                })

    return {
        "ok": not errors,
        "errors": errors,
        "front_coordinates": [list(p) for p in front_coords],
        "back_coordinates": [list(p) for p in back_coords],
        "min_observed_distance": min_seen,
        "worst_pair": worst_pair,
        "offsets": {"front": front_offset, "back": back_offset},
        "paper_type_id": paper.id,
    }


def feasible_offsets(paper: PaperType, front_points, back_points,
                     front_read_direction="LTR", back_read_direction="LTR",
                     fixed_front=None, fixed_back=None) -> list[dict]:
    """枚举纸型允许定位中的全部可压印方案。

    fixed_front/fixed_back 给定时（该面已经压印），对应面只使用该实际偏移，
    且若它不属于纸型允许定位仍如实核验（生产端可能上报异常夹具姿态）。
    同一夹具两面可以选不同偏移。
    """
    front_choices = [fixed_front] if fixed_front is not None else paper.allowed_offsets
    back_choices = [fixed_back] if fixed_back is not None else paper.allowed_offsets
    results = []
    for fo in front_choices:
        for bo in back_choices:
            r = verify_faces(paper, front_points, back_points, fo, bo,
                             front_read_direction, back_read_direction)
            if r["ok"]:
                results.append({
                    "front_offset": fo,
                    "back_offset": bo,
                    "min_observed_distance": r["min_observed_distance"],
                })
    return results
