"""两条腿模拟盘前向跟踪（模拟盘、非实盘、不构成投资建议）。

- v2 进攻腿：5,000 万，规则 rules/value_investing_v2.md（冻结 corrected）
- A 50% 防守腿：5,000 万（满档 4 席各 1,250 万），规则 docs/a_simulation_50_draft_v1.md v0.4
- 全部模拟记账：不接实盘、不下单、不产生真实委托。
"""

from . import config

__all__ = ["config"]
