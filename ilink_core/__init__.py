"""Core package for wechat-ilink-muse-bridge.

Zero external dependencies beyond Python 3.10+ stdlib and `cryptography`
(required for AES-128-ECB CDN media encryption/decryption).
"""

from .config import CHANNEL_VERSION, VERSION

__all__ = ["VERSION", "CHANNEL_VERSION"]
