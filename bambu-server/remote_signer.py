#!/usr/bin/env python3
"""
Signing through a bambu-signer service instead of a local private key.

bambu-signer (https://github.com/Aptimex/bambu-signer) runs Bambu Studio's
networking plugin and has it sign payloads with the key embedded in it, so the
key never needs to be extracted. Its REST interface takes a payload on
POST /sign and returns the signed frame exactly as it should go on the wire.
It also serves the certificate chain (GET /certs) and CRL (GET /crl) for that
key, which are what the app_cert_install bootstrap registers with a printer.

RemoteSigner provides the same three methods that bambu-mqtt-comms needs from
a signer (sign, get_cert_id, build_app_cert_install), so BambuMQTTClient uses
it exactly like a local MQTTSigner. The chain
and CRL come from the service, fetched on first use and cached for the life of
the process, so they always belong to the key the service signs with.
"""

import json
import random
import threading
import urllib.error
import urllib.request
from typing import Dict, Optional
from urllib.parse import urlsplit

from bambu_mqtt_generator import build_app_cert_install, compute_cert_id, extract_leaf_cert

# The signer gives up on its own after ~15-20s; allow a bit more than that so
# its own error message arrives instead of a generic timeout.
SIGN_TIMEOUT = 25.0
FETCH_TIMEOUT = 5.0


class RemoteSignerError(Exception):
    """Signing through the bambu-signer service failed."""


class RemoteSigner:
    """A signer that uses a bambu-signer REST service for keys and certificates."""

    def __init__(self, base_url: str):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"'{base_url}' is not an http(s) URL, e.g. http://bambu-signer-qrs:8253")
        # A path is allowed, for a service behind a reverse proxy.
        self.base_url = base_url.rstrip("/")
        self.sign_url = self._endpoint("/sign")
        self._lock = threading.Lock()
        self._chain_pem: Optional[str] = None
        self._crl_pem: Optional[str] = None
        self._cert_id: Optional[str] = None

    def _endpoint(self, path: str) -> str:
        """One of the service's endpoints."""
        return self.base_url + path

    def _get(self, path: str) -> str:
        url = self._endpoint(path)
        try:
            with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            raise RemoteSignerError(
                f"bambu-signer request to {url} failed (HTTP {e.code}): "
                f"{_error_reason(e)}"
            ) from None
        except (urllib.error.URLError, OSError) as e:
            raise RemoteSignerError(
                f"Could not reach bambu-signer at {url}: {getattr(e, 'reason', e)}"
            ) from None

    def load_certs(self) -> None:
        """Fetch the chain and CRL from the service, if not already fetched.

        Called on first use by everything that needs them, and can be called
        early to surface problems sooner. A failed fetch is retried next time.
        """
        with self._lock:
            if self._cert_id is not None:
                return
            chain_pem = self._get("/certs")
            crl_pem = self._get("/crl")
            try:
                cert_id = compute_cert_id(extract_leaf_cert(chain_pem))
            except ValueError as e:
                raise RemoteSignerError(
                    f"bambu-signer returned an unusable certificate chain: {e}"
                ) from None
            self._chain_pem, self._crl_pem, self._cert_id = chain_pem, crl_pem, cert_id

    def check_health(self) -> Optional[str]:
        """None if the signer is reachable and ready, otherwise the reason it isn't."""
        try:
            self._get("/health")
            return None
        except RemoteSignerError as e:
            return str(e)

    def sign(self, payload: Dict) -> str:
        """Sign a payload, returning the exact bytes to publish.

        The signer re-serializes the payload before signing it, so the result
        is returned as a string and must be published as-is: re-encoding it
        would break the signature.
        """
        self.load_certs()
        if not isinstance(payload.get("print"), dict):
            # The signer only accepts "print" commands; fail clearly here
            # rather than with whatever the service says about it.
            raise RemoteSignerError(
                f"bambu-signer can only sign 'print' commands, not "
                f"{[k for k in payload if k != 'header']}"
            )

        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.sign_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=SIGN_TIMEOUT) as resp:
                signed = resp.read().decode("utf-8").strip()
        except urllib.error.HTTPError as e:
            raise RemoteSignerError(
                f"bambu-signer at {self.sign_url} refused to sign (HTTP {e.code}): "
                f"{_error_reason(e)}"
            ) from None
        except (urllib.error.URLError, OSError) as e:
            raise RemoteSignerError(
                f"Could not reach bambu-signer at {self.sign_url}: "
                f"{getattr(e, 'reason', e)}"
            ) from None

        try:
            frame = json.loads(signed)
            signed_cert_id = frame["header"]["cert_id"]
        except (ValueError, KeyError, TypeError):
            raise RemoteSignerError(
                f"bambu-signer at {self.sign_url} returned an unexpected response: "
                f"{signed[:200]!r}"
            ) from None

        # The printer was given the chain fetched earlier. If the service now
        # signs with a different certificate (its image was rebuilt with a
        # new one), the printer would reject the signature anyway.
        if signed_cert_id != self._cert_id:
            raise RemoteSignerError(
                f"bambu-signer now signs with certificate '{signed_cert_id}', "
                f"but this server registered '{self._cert_id}' with the printer. "
                "Restart the server to pick up the signer's current certificate."
            )
        return signed

    def get_cert_id(self) -> str:
        self.load_certs()
        return self._cert_id

    def build_app_cert_install(self, sequence_id: Optional[str] = None) -> str:
        self.load_certs()
        if sequence_id is None:
            sequence_id = str(random.randint(20_000, 29_999))
        return build_app_cert_install(sequence_id, self._chain_pem, self._crl_pem)


def _error_reason(e: urllib.error.HTTPError) -> str:
    """The {"error": ...} message from a signer error response, if there is one."""
    try:
        return json.loads(e.read().decode("utf-8"))["error"]
    except Exception:
        return e.reason or "unknown error"
