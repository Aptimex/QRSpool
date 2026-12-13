#!/usr/bin/env python3
"""
Signing through a bambu-signer service instead of a local private key.

bambu-signer (https://github.com/Aptimex/bambu-signer) runs Bambu Studio's
networking plugin and has it sign payloads with the key embedded in it, so the
key never needs to be extracted. Its REST interface takes a payload on
POST /sign and returns the signed frame exactly as it should go on the wire.

RemoteSigner provides the same three methods that bambu-mqtt-comms needs from
a signer (sign, get_cert_id, build_app_cert_install), so BambuMQTTClient uses
it exactly like a local MQTTSigner. The certificate chain and CRL are still
needed locally: they're what the app_cert_install bootstrap registers with the
printer, and the signer doesn't provide them.
"""

import json
import random
import urllib.error
import urllib.request
from typing import Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from bambu_mqtt_generator import build_app_cert_install, compute_cert_id, extract_leaf_cert

# The signer gives up on its own after ~15-20s; allow a bit more than that so
# its own error message arrives instead of a generic timeout.
SIGN_TIMEOUT = 25.0
HEALTH_TIMEOUT = 5.0


class RemoteSignerError(Exception):
    """Signing through the bambu-signer service failed."""


class RemoteSigner:
    """A signer that sends each payload to a bambu-signer REST endpoint."""

    def __init__(self, url: str, cert_chain_pem: str, crl_pem: str):
        self.url = url
        self.cert_chain_pem = cert_chain_pem
        self.crl_pem = crl_pem
        # The printer identifies the trusted certificate by this id, and the
        # signer stamps its own into every header. They must match, or the
        # printer would be bootstrapped with a different cert than the one
        # the signatures were made with.
        self.cert_id = compute_cert_id(extract_leaf_cert(cert_chain_pem))

    @property
    def health_url(self) -> str:
        """The signer's /health endpoint, on the same host as the sign URL."""
        parts = urlsplit(self.url)
        return urlunsplit((parts.scheme, parts.netloc, "/health", "", ""))

    def check_health(self) -> Optional[str]:
        """None if the signer is reachable and ready, otherwise the reason it isn't."""
        try:
            with urllib.request.urlopen(self.health_url, timeout=HEALTH_TIMEOUT):
                return None
        except urllib.error.HTTPError as e:
            return f"HTTP {e.code}: {_error_reason(e)}"
        except (urllib.error.URLError, OSError) as e:
            return str(getattr(e, "reason", e))

    def sign(self, payload: Dict) -> str:
        """Sign a payload, returning the exact bytes to publish.

        The signer re-serializes the payload before signing it, so the result
        is returned as a string and must be published as-is: re-encoding it
        would break the signature.
        """
        if not isinstance(payload.get("print"), dict):
            # The signer only accepts "print" commands; fail clearly here
            # rather than with whatever the service says about it.
            raise RemoteSignerError(
                f"bambu-signer can only sign 'print' commands, not "
                f"{[k for k in payload if k != 'header']}"
            )

        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=SIGN_TIMEOUT) as resp:
                signed = resp.read().decode("utf-8").strip()
        except urllib.error.HTTPError as e:
            raise RemoteSignerError(
                f"bambu-signer at {self.url} refused to sign (HTTP {e.code}): "
                f"{_error_reason(e)}"
            ) from None
        except (urllib.error.URLError, OSError) as e:
            raise RemoteSignerError(
                f"Could not reach bambu-signer at {self.url}: "
                f"{getattr(e, 'reason', e)}"
            ) from None

        try:
            frame = json.loads(signed)
            signed_cert_id = frame["header"]["cert_id"]
        except (ValueError, KeyError, TypeError):
            raise RemoteSignerError(
                f"bambu-signer at {self.url} returned an unexpected response: "
                f"{signed[:200]!r}"
            ) from None

        if signed_cert_id != self.cert_id:
            raise RemoteSignerError(
                f"bambu-signer signed with certificate '{signed_cert_id}', but "
                f"cert_chain_pem_file is for '{self.cert_id}'. Download the "
                "chain and CRL that match the signer's plugin (see the "
                "Bootstrapping section of the bambu-signer README)."
            )
        return signed

    def get_cert_id(self) -> str:
        return self.cert_id

    def build_app_cert_install(self, sequence_id: Optional[str] = None) -> str:
        if sequence_id is None:
            sequence_id = str(random.randint(20_000, 29_999))
        return build_app_cert_install(sequence_id, self.cert_chain_pem, self.crl_pem)


def _error_reason(e: urllib.error.HTTPError) -> str:
    """The {"error": ...} message from a signer error response, if there is one."""
    try:
        return json.loads(e.read().decode("utf-8"))["error"]
    except Exception:
        return e.reason or "unknown error"
