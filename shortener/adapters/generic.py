"""Generic (Family API) — last-resort fallback for any shortener-script host.

Almost every hosted shortener runs the same server-side script:

    GET https://<domain>/api?api=<TOKEN>&url=<LONG>&format=json

so an unknown domain can still be verified instead of being rejected outright.
This adapter has no host aliases and is marked ``fallback``: it is never shown
in the provider picker, never wins auto-detection, and is only used after the
bot's :meth:`probe` confirms the domain really answers in the family format.

A saved generic site stores ``provider_id = "generic"`` and the label
``Generic (Family API)``, and then shortens exactly like the named family
adapters (same GET, same parser, same error mapping).
"""

from __future__ import annotations

from ..family import FamilyShortener


class GenericFamilyShortener(FamilyShortener):
    name = "generic"
    label = "Generic (Family API)"
    hosts: tuple[str, ...] = ()
    fallback = True
    docs_url = ""
    assumed = (
        "Any host that answers GET /api with the family format is accepted; "
        "providers that use a different API shape are not supported this way."
    )
