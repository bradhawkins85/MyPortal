import pytest

from app.services.sms_gate import e2e


def test_e2e_decrypts_reference_vector():
    token = "$aes-256-cbc/pbkdf2-sha1$i=75000$obSTW6ittQvTtdAxonQKIw==$g3QFAC9CtBcPxoKlouqsyQ=="
    assert e2e.decrypt(token, "passphrase") == "hello"


def test_e2e_round_trip_unicode():
    text = "Héllo \U0001F600 世界"
    token = e2e.encrypt(text, "pw", iterations=1000)
    assert token.startswith("$aes-256-cbc/pbkdf2-sha1$i=1000$")
    assert e2e.decrypt(token, "pw") == text


def test_e2e_default_iterations_and_empty_text():
    token = e2e.encrypt("", "pw")
    assert "$i=75000$" in token
    assert e2e.decrypt(token, "pw") == ""


def test_e2e_rejects_unknown_scheme():
    with pytest.raises(ValueError):
        e2e.decrypt("$aes-128-cbc/other$i=1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAA==", "pw")
    with pytest.raises(ValueError):
        e2e.decrypt("garbage", "pw")
