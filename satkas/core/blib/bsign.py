from coincurve import PrivateKey
from coincurve._libsecp256k1 import ffi

# Appended to the DER signature. OP_CHECKSIG on this contract uses SIGHASH_ALL.
SIGHASH_ALL = 0x01


def sign_segwit_digest(privkey, digest, sighash=SIGHASH_ALL):
    """ECDSA-sign a 32-byte BIP143 digest. Returns DER plus sighash, as hex.

    The digest is already hashed, so hasher stays off. The nonce retry is the
    same extra-entropy counter bitcoinutils uses, which keeps R low. DER plus
    the sighash byte then fits in the 71-byte witness slot the fee was based on.
    """
    key = PrivateKey(privkey)
    signature = key.sign(digest, hasher=None)
    attempt = 1
    while signature[3] == 33:
        entropy = ffi.new('unsigned char[32]', attempt.to_bytes(32, 'big'))
        signature = key.sign(digest, hasher=None, custom_nonce=(ffi.NULL, entropy))
        attempt += 1
    return (signature + bytes([sighash])).hex()
