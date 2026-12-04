import time
import unittest
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import chatgpt_plan_auth as login


class LoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def tokens(self, **changes):
        claims = {"iss": "https://auth.openai.com", "aud": "issued", "sub": "owner",
                  "exp": time.time() + 300, "nonce": "expected"}
        claims.update(changes)
        return {"id_token": jwt.encode(claims, self.key, algorithm="RS256"),
                "access_token": "secret", "refresh_token": "refresh",
                "scope": "openid chatgpt.tokens.use.direct"}

    def verify(self, tokens, prior=None):
        with patch.object(login.jwt.PyJWKClient, "get_signing_key_from_jwt") as key:
            key.return_value.key = self.key.public_key()
            return login.validate_tokens(tokens, "issued", "expected", prior)

    def test_signed_identity_and_plan_scope_are_required(self):
        claims, scopes = self.verify(self.tokens())
        self.assertEqual(claims["sub"], "owner")
        self.assertIn("chatgpt.tokens.use.direct", scopes)
        for bad in [{"nonce": "wrong"}, {"aud": "another"}, {"iss": "https://other.test"}, {"exp": 1}]:
            with self.subTest(bad=bad), self.assertRaises((ValueError, jwt.PyJWTError)):
                self.verify(self.tokens(**bad))
        value=self.tokens()
        value["scope"]="openid"
        with self.assertRaises(ValueError):
            self.verify(value)
        with self.assertRaises(ValueError):
            self.verify(self.tokens(), {"subject": "another-account"})


if __name__ == "__main__":
    unittest.main()
