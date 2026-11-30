"""Test-only signature verifiers for the extension registry.

Production has no signature verifier, so every extension stays UNVERIFIED.
Tests that need a HEALTHY installation inject one of these through
``ExtensionRegistry(signature_verifier=...)`` or
``build_application(extension_signature_verifier=...)``.  Never import this
module from ``sonder_runtime``.
"""
from __future__ import annotations

from sonder_runtime.application.extensions.provenance_inventory import SignatureRecord


def accept_all_signatures_for_tests(material: bytes, signature: SignatureRecord) -> bool:
    """Accept every signature; the narrow test seam for HEALTHY admission."""
    return bool(material) and bool(signature.signature)


def reject_all_signatures_for_tests(material: bytes, signature: SignatureRecord) -> bool:
    """Reject every signature, as a real verifier would for a forged one."""
    return False
