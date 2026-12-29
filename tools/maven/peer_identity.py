"""Local device keys, owner-pinned peer certificates and authenticated exchange."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import ssl
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import InvalidSignature, InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hpke, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


_SERVICE = 'maven.device.v1'
_URI = 'urn:maven:v1:'
_ORIGIN = b'maven.origin.v1\0'
_BATCH = b'maven.batch.v1\0'
_HPKE = hpke.Suite(hpke.KEM.X25519, hpke.KDF.HKDF_SHA256, hpke.AEAD.AES_256_GCM)
_MAX_RAW = 4 * 1024 * 1024
_OVERHEAD = 64 + 32 + 16  # Ed25519 signature, HPKE encapsulation and tag


SCHEMA = '''CREATE TABLE IF NOT EXISTS hm_identities (
        device_id TEXT PRIMARY KEY, certificate BLOB NOT NULL UNIQUE,
        revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)));'''


def _native():
    # Never let plugin priorities, configuration or a chainer select a fallback.
    from keyring.errors import KeyringError

    errors = (KeyringError,)
    if sys.platform == 'darwin':
        from keyring.backends.macOS import Keyring
    elif sys.platform == 'win32':
        from keyring.backends.Windows import WinVaultKeyring as Keyring, pywintypes
        errors += (pywintypes.error,)
    elif sys.platform.startswith('linux'):
        from keyring.backends.SecretService import Keyring
        from secretstorage.exceptions import SecretStorageException
        from jeepney.wrappers import DBusErrorResponse
        errors += (SecretStorageException, DBusErrorResponse)
    else:
        raise ValueError('No supported native credential store on this system')
    if Keyring.priority <= 0:
        raise ValueError('Native credential store unavailable')
    backend = Keyring()
    if sys.platform == 'win32':
        backend.persist = 'local_machine'  # Not a roaming enterprise credential.
    return backend, errors


def _credential(store, *, create):
    # A single credential prevents partial rotation. Read back before publishing
    # a certificate; a failed SQL commit can reuse the same unpublished keys.
    errors = (ImportError, RuntimeError, OSError, ValueError)
    try:
        backend = store.key_store
        if backend is None:
            backend, native_errors = _native()
            errors += native_errors
        address = (f'{_SERVICE}.{store.device_id}', store.device_id)
        value = backend.get_password(*address)
        if value is None and create:
            generated = _encode(os.urandom(96))
            backend.set_password(*address, generated)
            value = backend.get_password(*address)
            if value != generated:
                raise ValueError('Device credential was not stored')
    except errors:
        # Native drivers have unrelated exception hierarchies and may include
        # credential arguments in diagnostics. Never propagate those details.
        raise ValueError('Cannot access the native device credential store') from None
    if value is None:
        raise ValueError('Missing device credential; cannot replace a registered identity')
    return _Keys.from_bytes(_decode(value, 96))


def _encode(raw):
    return base64.b64encode(raw).decode('ascii')


def _decode(text, size):
    if not isinstance(text, str) or len(text) != 4 * ((size + 2) // 3):
        raise ValueError('Invalid encoded key or signature length')
    raw = base64.b64decode(text, validate=True)
    if len(raw) != size or _encode(raw) != text:
        raise ValueError('Noncanonical key or signature')
    return raw


def _device(value):
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError('Invalid device ID')
    return value


class _Keys(NamedTuple):
    transport: ed25519.Ed25519PrivateKey
    signing: ed25519.Ed25519PrivateKey
    encryption: x25519.X25519PrivateKey

    @classmethod
    def from_bytes(cls, raw):
        return cls(ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32]),
                   ed25519.Ed25519PrivateKey.from_private_bytes(raw[32:64]),
                   x25519.X25519PrivateKey.from_private_bytes(raw[64:]))

    def bindings(self):
        return (self.signing.public_key().public_bytes_raw() +
                self.encryption.public_key().public_bytes_raw())


def _name(device_id):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _device(device_id))])


def _issue(device_id, keys):
    # The fingerprint of this one self-signed leaf pins all three independent
    # keys and the device UUID, never the name or address of an endpoint.
    name = _name(device_id)
    now = datetime.now(timezone.utc)
    uri = x509.UniformResourceIdentifier(_URI + keys.bindings().hex())
    usage = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH])
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .serial_number(x509.random_serial_number()).public_key(keys.transport.public_key())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(usage, critical=False)
            .add_extension(x509.SubjectAlternativeName([uri]), critical=False)
            .sign(keys.transport, None))


def _bindings(cert):
    names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if len(names) != 1 or not isinstance(names[0], x509.UniformResourceIdentifier):
        raise ValueError('Missing peer key binding')
    value = names[0].value
    if not value.startswith(_URI) or not re.fullmatch('[0-9a-f]{128}', value[len(_URI):]):
        raise ValueError('Invalid peer key binding')
    return bytes.fromhex(value[len(_URI):])


def _der(cert):
    return cert.public_bytes(serialization.Encoding.DER)


def _public(device_id, der):
    return dict(device_id=device_id, fingerprint=hashlib.sha256(der).hexdigest(), certificate=_encode(der))


def _validate(item, fingerprint):
    if not isinstance(item, dict) or item.keys() != {'device_id', 'fingerprint', 'certificate'}:
        raise ValueError('Invalid public identity')
    device_id = item['device_id']
    name = _name(device_id)
    text = item['certificate']
    if not isinstance(text, str) or len(text) > 2048:
        raise ValueError('Invalid peer certificate size')
    der = base64.b64decode(text, validate=True)
    if item != _public(device_id, der) or fingerprint != item['fingerprint']:
        raise ValueError('Peer fingerprint mismatch')
    try:
        cert = x509.load_der_x509_certificate(der)
        now = datetime.now(timezone.utc)
        if (cert.issuer != name or cert.subject != name or _der(cert) != der or
                not isinstance(cert.public_key(), ed25519.Ed25519PublicKey) or
                not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc or
                len(cert.extensions) != 3 or
                cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
                set(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) !=
                {ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH}):
            raise ValueError('Invalid peer certificate')
        cert.verify_directly_issued_by(cert)
        _bindings(cert)
    except (TypeError, InvalidSignature, UnsupportedAlgorithm, x509.ExtensionNotFound,
            x509.DuplicateExtension, x509.UnsupportedGeneralNameType) as exc:
        raise ValueError('Invalid peer certificate') from exc
    return device_id, der


def _row(store, device_id):
    return store.db.execute('SELECT * FROM hm_identities WHERE device_id=?',
                            (_device(device_id),)).fetchone()


def _local_pin(store):
    row = _row(store, store.device_id)
    if row is None:
        raise ValueError('Local identity has not been created')
    return row['certificate']


def _matching_keys(store, der):
    keys = _credential(store, create=False)
    cert = x509.load_der_x509_certificate(der)
    if cert.public_key() != keys.transport.public_key() or _bindings(cert) != keys.bindings():
        raise ValueError('Device credential does not match the registered identity')
    return keys


def _local(store):
    row = _row(store, store.device_id)
    if row is None:
        with store.transaction():
            row = _row(store, store.device_id)
            if row is None:
                keys = _credential(store, create=True)
                der = _der(_issue(store.device_id, keys))
                store.db.execute('INSERT INTO hm_identities(device_id,certificate) VALUES (?,?)',
                                 (store.device_id, der))
                return keys, der
    der = row['certificate']
    return _matching_keys(store, der), der


def identity(store) -> dict:
    return _public(store.device_id, _local(store)[1])


def _summary(row):
    return dict(device_id=row['device_id'], fingerprint=hashlib.sha256(row['certificate']).hexdigest(),
                revoked=bool(row['revoked']))


def peers(store) -> list[dict]:
    rows = store.db.execute('SELECT * FROM hm_identities WHERE device_id<>? ORDER BY device_id',
                            (store.device_id,))
    return [_summary(row) for row in rows]


def admit(store, identity: dict, fingerprint: str) -> dict:
    peer_id, der = _validate(identity, fingerprint)
    from .peer_revision import digest
    if peer_id == store.device_id:
        raise ValueError('Cannot enroll this device as a peer')
    with store.transaction():
        if store._denied([digest(['device', peer_id])]):
            raise ValueError('Cannot admit a revoked device')
        row = _row(store, peer_id)
        if row is None:
            store.db.execute('INSERT INTO hm_identities(device_id,certificate) VALUES (?,?)',
                             (peer_id, der))
            store.db.execute("""INSERT OR IGNORE INTO hm_exposure(peer,tag)
                SELECT ?,tag FROM hm_rules WHERE json_extract(body,'$.revocation')=1""", (peer_id,))
            return dict(device_id=peer_id, fingerprint=fingerprint, revoked=False)
        if row['revoked'] or row['certificate'] != der:
            raise ValueError('Cannot replace or re-admit a revoked peer identity')
        return _summary(row)


def revoke(store, peer_id: str) -> dict:
    with store.transaction():
        row = _row(store, peer_id)
        if row is None or peer_id == store.device_id:
            raise ValueError('Unknown peer')
        from .peer_revision import digest
        store._install_control(dict(origin=store.device_id, tag=digest(['device', peer_id]), deny=['*'], revocation=True))
        return dict(_summary(row), revoked=True)


def _pinned(store, peer_id):
    row = _row(store, peer_id)
    if row is None or peer_id == store.device_id or row['revoked']:
        raise ValueError('Unknown or revoked peer')
    return row['certificate']


def trusted(store, peer_id: str) -> dict:
    return _public(peer_id, _pinned(store, peer_id))


def _digest(domain, raw):
    if not isinstance(raw, bytes) or len(raw) > _MAX_RAW:
        raise ValueError('Invalid envelope size')
    return domain + hashlib.sha256(raw).digest()


def _verify(der, message, signature):
    key = _bindings(x509.load_der_x509_certificate(der))[:32]
    try:
        ed25519.Ed25519PublicKey.from_public_bytes(key).verify(signature, message)
    except InvalidSignature:
        raise ValueError('Invalid peer signature') from None


def signer(store):
    """One credential lookup per bounded batch, before acquiring the record writer."""
    keys, der = _local(store)
    signing, pin = keys.signing, hashlib.sha256(der).digest()

    def sign_bytes(raw):
        return _encode(signing.sign(pin + _digest(_ORIGIN, raw)))
    return sign_bytes


def sign(store, raw: bytes) -> str:
    return signer(store)(raw)


def verify(store, origin: str, raw: bytes, signature: str) -> None:
    message = _digest(_ORIGIN, raw)
    sig = _decode(signature, 64)
    der = _local_pin(store) if origin == store.device_id else _pinned(store, origin)
    _verify(der, hashlib.sha256(der).digest() + message, sig)


def _context(sender, recipient):
    return _BATCH + hashlib.sha256(sender).digest() + hashlib.sha256(recipient).digest()


def seal(store, peer_id: str, raw: bytes) -> bytes:
    if not isinstance(raw, bytes) or len(raw) > _MAX_RAW:
        raise ValueError('Invalid batch size')
    recipient = _pinned(store, peer_id)
    keys, sender = _local(store)
    info = _context(sender, recipient)
    key = _bindings(x509.load_der_x509_certificate(recipient))[32:]
    ciphertext = _HPKE.encrypt(raw, x25519.X25519PublicKey.from_public_bytes(key), info=info)
    signature = keys.signing.sign(info + hashlib.sha256(ciphertext).digest())
    _pinned(store, peer_id)  # Revocation may have committed during a keychain prompt.
    return signature + ciphertext


def unseal(store, peer_id: str, blob: bytes) -> bytes:
    if not isinstance(blob, bytes) or not _OVERHEAD <= len(blob) <= _MAX_RAW + _OVERHEAD:
        raise ValueError('Invalid sealed batch size')
    sender = _pinned(store, peer_id)
    recipient = _local_pin(store)
    info = _context(sender, recipient)
    # Authenticate untrusted pickup files before prompting for a credential.
    digest = hashlib.sha256(memoryview(blob)[64:]).digest()
    _verify(sender, info + digest, blob[:64])
    keys = _matching_keys(store, recipient)
    _pinned(store, peer_id)
    try:
        return _HPKE.decrypt(blob[64:], keys.encryption, info=info)
    except InvalidTag:
        raise ValueError('Invalid sealed batch') from None


def tls(store, peer_id: str, *, server: bool) -> ssl.SSLContext:
    peer = _pinned(store, peer_id)
    keys, local = _local(store)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False  # The only trust anchor is the enrolled leaf, not a DNS name.
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=peer)
    # ssl requires a pathname. Even a crash before unlink leaves only encrypted
    # PKCS#8 in a mode-0600 file, with a random single-use password held in RAM.
    password = os.urandom(32).hex().encode('ascii')
    pem = keys.transport.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.BestAvailableEncryption(password))
    try:
        material = tempfile.NamedTemporaryFile(delete=False)
        try:
            with material:
                material.write(ssl.DER_cert_to_PEM_cert(local).encode('ascii'))
                material.write(pem)
            ctx.load_cert_chain(material.name, password=password)
        finally:
            os.unlink(material.name)
    except OSError as exc:
        raise ValueError('Cannot load device TLS identity') from exc
    return ctx


def check_socket(store, peer_id: str, sock) -> None:
    try:
        certificate = sock.getpeercert(binary_form=True)
    except OSError as exc:
        raise ValueError('Cannot check peer TLS certificate') from exc
    if certificate != _pinned(store, peer_id):
        raise ValueError('Peer TLS certificate does not match the enrolled identity')
