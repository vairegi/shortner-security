"""One module per provider adapter. Import the classes, not the modules."""

from .arolinks import ArolinksShortener
from .atlinks import AtlinksShortener
from .generic import GenericFamilyShortener
from .gplinks import GplinksShortener
from .liteshort import LiteshortShortener
from .mdiskshort import MdiskshortShortener
from .shortest import ShortestShortener

__all__ = [
    "ArolinksShortener",
    "AtlinksShortener",
    "GenericFamilyShortener",
    "GplinksShortener",
    "LiteshortShortener",
    "MdiskshortShortener",
    "ShortestShortener",
]
