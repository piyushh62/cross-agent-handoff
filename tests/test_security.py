import pytest

from agent_handoff.security import SecretLeakError, SecretRedactor, is_sensitive_path

R = SecretRedactor(environ={})


@pytest.mark.parametrize(
    "secret,kind",
    [
        ("hf_" + "a" * 34, "huggingface_token"),
        ("SG." + "b" * 22 + "." + "c" * 43, "sendgrid_api_key"),
        ("SK" + "a" * 32, "twilio_api_key"),
        ("sk-ant-api03-" + "a" * 40, "anthropic_api_key"),
        ("sk-proj-" + "B" * 40, "openai_api_key"),
        ("ghp_" + "c" * 36, "github_token"),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "aws_access_key_id"),
        ("xoxb-1234567890-abcdefghij", "slack_token"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "jwt"),
    ],
)
def test_known_formats_redacted(secret, kind):
    r = R.redact(f"config uses {secret} here")
    assert secret not in r.text
    assert r.counts[kind] == 1


def test_private_key_block():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabc\n-----END RSA PRIVATE KEY-----"
    r = R.redact("key:\n" + pem)
    assert "MIIEow" not in r.text
    assert r.counts["private_key"] == 1


def test_assignment_values_redacted_but_code_references_kept():
    text = 'DB_PASSWORD="hunter2hunter2"\napi_key = os.environ["API_KEY"]\ntoken: ${GITHUB_TOKEN}\n'
    r = R.redact(text)
    assert "hunter2hunter2" not in r.text
    assert 'os.environ["API_KEY"]' in r.text
    assert "${GITHUB_TOKEN}" in r.text


def test_placeholders_not_redacted():
    r = R.redact("API_KEY=your_api_key_here\nPASSWORD=changeme")
    assert r.total == 0


def test_url_credentials():
    r = R.redact("postgres://admin:s3cretPass@db.internal:5432/app")
    assert "s3cretPass" not in r.text
    assert "admin" in r.text


def test_environment_values_redacted():
    red = SecretRedactor(environ={"MY_SERVICE_TOKEN": "zq81-very-private-value", "HOME_DIR": "/home/x", "GIT_AUTHOR_NAME": "Some Developer"})
    r = red.redact("the token is zq81-very-private-value; author Some Developer")
    assert "zq81-very-private-value" not in r.text
    assert "Some Developer" in r.text  # not a secret-named variable
    assert r.counts["environment_variable"] == 1


def test_redact_obj_recurses():
    obj = {"a": ["ghp_" + "x" * 36, {"b": "fine"}], "n": 3}
    out, counts = R.redact_obj(obj)
    assert "ghp_" not in str(out)
    assert out["n"] == 3 and out["a"][1]["b"] == "fine"
    assert counts["github_token"] == 1


def test_assert_no_secrets():
    R.assert_no_secrets("nothing to see")
    with pytest.raises(SecretLeakError):
        R.assert_no_secrets("sk-ant-" + "z" * 30)


def test_redaction_is_idempotent():
    once = R.redact('SECRET_KEY="abcdefgh123"').text
    assert R.redact(once).total == 0


@pytest.mark.parametrize(
    "path,expected",
    [
        (".env", True),
        ("config/.env.production", True),
        (".env.example", False),
        ("keys/server.pem", True),
        ("home/.ssh/id_ed25519", True),
        ("app/main.py", False),
        ("secrets.yaml", True),
        ("infra/prod.tfvars", True),
    ],
)
def test_sensitive_paths(path, expected):
    assert is_sensitive_path(path) is expected


def test_new_credential_patterns_leave_short_identifiers_intact():
    text = "hf_model_name SG.example.value SK1234"
    assert R.redact(text).text == text
    assert R.redact(text).total == 0
