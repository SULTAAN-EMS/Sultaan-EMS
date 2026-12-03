"""Print one stable Web Push VAPID key pair for deployment configuration."""

import base64

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


vapid = Vapid()
vapid.generate_keys()
public_key = vapid.public_key.public_bytes(
    serialization.Encoding.X962,
    serialization.PublicFormat.UncompressedPoint,
)
private_key = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
print("WEB_PUSH_VAPID_PUBLIC_KEY=" + encode(public_key))
print("WEB_PUSH_VAPID_PRIVATE_KEY=" + encode(private_key))
print("WEB_PUSH_VAPID_SUBJECT=mailto:admin@sultaan-ems.com")
