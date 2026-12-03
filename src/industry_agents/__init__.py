"""Industry agents. Importing this package registers all of them.

To add an industry: create a module next to ecommerce_fashion.py and import it
below. An agent class lists the data sources it adds in `sources`; it inherits
the mother's (web, public statistics, Google, Meta) and its parents' ones, e.g.

    class AutomotiveAgent(BaseAgent):
        sources = (OtomotoSource,)          # industry_agents/sources/otomoto.py

Shared industry levels are plain subclasses without a profile (see ecommerce.py).
"""

from . import ecommerce_fashion  # noqa: F401
