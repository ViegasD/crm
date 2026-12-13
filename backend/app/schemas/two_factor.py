from typing import Literal

from pydantic import BaseModel, SecretStr


class TwoFactorStatus(BaseModel):
    enabled: bool
    recovery_codes_remaining: int


class PasswordConfirmation(BaseModel):
    password: SecretStr


class CodeConfirmation(BaseModel):
    code: SecretStr


class FactorConfirmation(PasswordConfirmation, CodeConfirmation):
    pass


class TwoFactorSetup(BaseModel):
    secret: str
    otpauth_uri: str
    expires_in: int


class RecoveryCodes(BaseModel):
    recovery_codes: list[str]


class LoginChallenge(BaseModel):
    two_factor_required: Literal[True] = True
    challenge_token: str
    expires_in: int


class ChallengeConfirmation(CodeConfirmation):
    challenge_token: SecretStr
