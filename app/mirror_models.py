"""流量镜像选点请求的 Pydantic 模型与入参校验。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from .ipcore import parse_prefix  # 延迟导入避免循环依赖


class MirrorRouteTable(BaseModel):
    """单台路由器的静态路由表：目标 IPv4 网段 -> 下一跳路由器名。"""

    routes: dict[str, str] = Field(default_factory=dict)

    @field_validator("routes")
    @classmethod
    def _validate_routes(cls, v: dict[str, str]) -> dict[str, str]:
        for prefix in v:
            parse_prefix(prefix)  # 非法网段 => 422
        return v


class MirrorSide(BaseModel):
    """一端接入信息：接入路由器及其直连网段。"""

    access_router: str = Field(..., min_length=1, description="该端接入路由器名称")
    connected_prefix: str = Field(..., description="该端直连 IPv4 网段，如 10.1.0.0/24")

    @field_validator("connected_prefix")
    @classmethod
    def _validate_prefix(cls, v: str) -> str:
        parse_prefix(v)
        return v


class MirrorRequest(BaseModel):
    """镜像选点评估请求。

    routing_tables 的 key 为受管路由器名称（1..12 台）；topology 描述路由器之间
    的直连邻接，逐跳转发时每一跳都会核对邻接。两端接入路由器、各自直连网段、
    已有采集点、候选中间路由器共同界定评估范围。
    """

    routing_tables: dict[str, MirrorRouteTable]
    topology: dict[str, list[str]]
    side_a: MirrorSide
    side_b: MirrorSide
    existing_collectors: list[str] = Field(default_factory=list)
    candidate_mirror_routers: list[str] = Field(..., min_length=1)
