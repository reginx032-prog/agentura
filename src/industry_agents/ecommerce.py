"""Shared base of e-commerce agents: the mother's sources plus the user's shop.

Not registered itself (no profile): industry agents for online shops subclass it,
e.g. FashionEcommerceAgent(EcommerceAgent). Their sources are the mother's (web,
public statistics, Google, Meta) + the shops below + whatever the subclass adds.
"""

from __future__ import annotations

from typing import ClassVar

from agentcore import BaseAgent, DataSource

from .sources.shops import SHOP_SOURCES


class EcommerceAgent(BaseAgent):
    sources: ClassVar[tuple[type[DataSource], ...]] = SHOP_SOURCES
    sources_label: ClassVar[str] = "E-commerce"
