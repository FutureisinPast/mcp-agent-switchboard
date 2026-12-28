import agent_broker_mcp as broker

ELIGIBILITY = (
    "Antigravity CLI exited with code 1.\nSTDOUT:\n"
    '{"conversation_id":"","status":"ERROR","response":"","error":"Eligibility check failed: '
    "Your current account is not eligible for Antigravity. Verify your account to continue."
    '\\n\\nAlternatively, try signing in with another personal Google account."}\n'
    "STDERR:\nerror: Eligibility check failed: Your current account is not eligible for "
    "Antigravity. Verify your account to continue."
)


def test_auth_and_eligibility_regexes():
    assert broker._AGY_AUTH_RE.search("Authentication required") is not None
    assert broker._AGY_AUTH_RE.search("authentication required") is not None
    for phrase in (
        "Eligibility check failed",
        "Your current account is not eligible for Antigravity",
        "Verify your account to continue",
        ELIGIBILITY,
    ):
        assert broker._AGY_AUTH_RE.search(phrase) is None
        assert broker._AGY_ELIGIBILITY_RE.search(phrase) is not None
        assert broker._AGY_ELIGIBILITY_RE.search(phrase.upper()) is not None
    assert broker._AGY_ELIGIBILITY_RE.search("Authentication required") is None


def test_failure_kind_auth():
    assert broker._agy_failure_kind(ELIGIBILITY) == "eligibility"
    assert broker._agy_failure_kind("Authentication required") == "auth"
    assert broker._agy_failure_kind("Verify your account to continue; Authentication required; Resets in 2h") == "eligibility"
    assert broker._agy_failure_kind('{"error": "Eligibility check failed"}') is None


def test_failure_kind_other():
    assert broker._agy_failure_kind("Individual quota reached. Resets in 2h") == "quota"
    assert broker._agy_failure_kind('{"status": "ERROR"}') is None
    assert broker._agy_failure_kind("some other error") is None
