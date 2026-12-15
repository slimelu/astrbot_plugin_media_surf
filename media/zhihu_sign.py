"""Zhihu x-zse-96 v3 wire constants and request signing.

Protocol constants cross-checked against twobirdsfly/astrbot_plugin_media_parser.
"""

from hashlib import md5
from secrets import randbelow

ROUND_KEYS = (
    1170614578, 1024848638, 1413669199, -343334464, -766094290,
    -1373058082, -143119608, -297228157, 1933479194, -971186181,
    -406453910, 460404854, -547427574, -1891326262, -1679095901,
    2119585428, -2029270069, 2035090028, -1521520070, -5587175,
    -77751101, -2094365853, -1243052806, 1579901135, 1321810770,
    456816404, -1391643889, -229302305, 330002838, -788960546,
    363569021, -1947871109,
)
SUBSTITUTION = (
    20, 223, 245, 7, 248, 2, 194, 209, 87, 6, 227, 253, 240, 128, 222, 91,
    237, 9, 125, 157, 230, 93, 252, 205, 90, 79, 144, 199, 159, 197, 186, 167,
    39, 37, 156, 198, 38, 42, 43, 168, 217, 153, 15, 103, 80, 189, 71, 191,
    97, 84, 247, 95, 36, 69, 14, 35, 12, 171, 28, 114, 178, 148, 86, 182,
    32, 83, 158, 109, 22, 255, 94, 238, 151, 85, 77, 124, 254, 18, 4, 26,
    123, 176, 232, 193, 131, 172, 143, 142, 150, 30, 10, 146, 162, 62, 224, 218,
    196, 229, 1, 192, 213, 27, 110, 56, 231, 180, 138, 107, 242, 187, 54, 120,
    19, 44, 117, 228, 215, 203, 53, 239, 251, 127, 81, 11, 133, 96, 204, 132,
    41, 115, 73, 55, 249, 147, 102, 48, 122, 145, 106, 118, 74, 190, 29, 16,
    174, 5, 177, 129, 63, 113, 99, 31, 161, 76, 246, 34, 211, 13, 60, 68,
    207, 160, 65, 111, 82, 165, 67, 169, 225, 57, 112, 244, 155, 51, 236, 200,
    233, 58, 61, 47, 100, 137, 185, 64, 17, 70, 234, 163, 219, 108, 170, 166,
    59, 149, 52, 105, 24, 212, 78, 173, 45, 0, 116, 226, 119, 136, 206, 135,
    175, 195, 25, 92, 121, 208, 126, 139, 3, 75, 141, 21, 130, 98, 241, 40,
    154, 66, 184, 49, 181, 46, 243, 88, 101, 183, 8, 23, 72, 188, 104, 179,
    210, 134, 250, 201, 164, 89, 216, 202, 220, 50, 221, 152, 140, 33, 235, 214,
)
ENCODING_ALPHABET = '6fpLRqJO8M/c3jnYxFkUVC4ZIG12SiH=5v0mXDazWBTsuw7QetbKdoPyAl+hN9rgE'
INITIAL_MASK = b'059053f7d15e01d7'
WORD_MASK = 0xFFFFFFFF


def _block(block):
    words = [int.from_bytes(block[i:i + 4], "big") for i in range(0, 16, 4)]
    for round_key in ROUND_KEYS:
        a, b, c, d = words
        value = b ^ c ^ d ^ round_key
        substitution = bytes(SUBSTITUTION[(value >> shift) & 255] for shift in (24, 16, 8, 0))
        value = int.from_bytes(substitution, "big")
        mixed = value
        for shift in (2, 10, 18, 24):
            mixed ^= (value << shift) | (value >> (32 - shift))
        words = [b, c, d, (a ^ mixed) & WORD_MASK]
    return b"".join(word.to_bytes(4, "big") for word in reversed(words))


def sign(path, dc0, prefix=None):
    digest = md5(f"101_3_3.0+{path}+{dc0}".encode()).hexdigest().encode()
    prefix = randbelow(127) if prefix is None else prefix
    payload = bytes([prefix, 0]) + digest + bytes([14]) * 14
    mask = bytes(value ^ 42 for value in INITIAL_MASK)
    cipher = bytearray()
    for start in range(0, len(payload), 16):
        mask = _block(bytes(a ^ b for a, b in zip(payload[start:start + 16], mask)))
        cipher.extend(mask)
    scrambled = bytes(value ^ (58 if i % 4 == 0 else 0) for i, value in enumerate(reversed(cipher)))
    encoded = []
    for start in range(0, len(scrambled), 3):
        word = int.from_bytes(scrambled[start:start + 3], "little")
        encoded.extend(ENCODING_ALPHABET[(word >> shift) & 63] for shift in (0, 6, 12, 18))
    return "2.0_" + "".join(encoded)
