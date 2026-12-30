"""Ephemeral owner authorization, supplied only by the Controller."""

import math
import re
import time
from dataclasses import dataclass

from .profiles import DEPLOYABLE, PRODUCTS

HOME = "perecix-home"
READ_ONLY = "Read-only repository / Csak olvasható tároló"


@dataclass(frozen=True)
class HomeGrant:
    candidate: str
    main: str
    version: str
    mode: str
    expires: float
    owner_approved: bool = False

    def permits(self, product, mode):
        return (
            (
                mode in ("local", "trial")
                or (
                    mode == "release"
                    and self.owner_approved is True
                    and isinstance(self.version, str)
                    and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", self.version)
                )
            )
            and self.mode == mode
            and type(self.expires) in (float, int)
            and math.isfinite(self.expires)
            and time.time() < self.expires
            and isinstance(self.main, str)
            and re.fullmatch("[0-9a-f]{40}", self.main) is not None
            and self.main == self.candidate == product.get("sha")
            and product.get("repo") == HOME
            and product.get("branch", "main") == "main"
            and isinstance(self.version, str)
            and bool(self.version)
            and self.version == product.get("version")
        )


def eligible_profiles(grant, products, mode, *, preview=False):
    """Preview is read-only and grants no execution or transport rights."""
    if preview:
        return PRODUCTS
    if isinstance(grant, HomeGrant) and grant.permits(products.get(HOME, {}), mode):
        return DEPLOYABLE | {HOME: PRODUCTS[HOME]}
    return DEPLOYABLE
