"""价投线 50 只跨板块数据 PoC。

只验证数据链路与规则可计算性：不跑全市场、不做组合回测、不给收益结论。
"""

from __future__ import annotations

__all__ = ["rules", "sources", "db"]
