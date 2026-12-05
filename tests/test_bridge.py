from dnagent.config import (
    MODEL_CATALOG,
    Settings,
    cookies_from_token,
    model_spec,
    parse_cookies,
    resolve_model,
)
from dnagent.upstream import Credentials, DNAgentClient
from dnagent.convert import ConversationCache, build_upstream_payload
from dnagent.tunnel import CF_URL_RE, NGROK_URL_RE


def test_parse_cookie_raw_value():
    assert parse_cookies("eyJhbGciOi") == {"dn_session": "eyJhbGciOi"}


def test_parse_cookie_header():
    cookies = parse_cookies("dn_session=abc; dn_csrf=xyz; _ga=1")
    assert cookies["dn_session"] == "abc"
    assert cookies["dn_csrf"] == "xyz"


def test_token_raw_value_becomes_session_cookie():
    assert cookies_from_token("eyJhbGciOi") == {"dn_session": "eyJhbGciOi"}


def test_token_cookie_string_keeps_extra_cookies():
    cookies = cookies_from_token("dn_session=abc; dn_csrf=xyz; cf_clearance=cc")
    assert cookies["dn_session"] == "abc"
    assert cookies["dn_csrf"] == "xyz"
    assert cookies["cf_clearance"] == "cc"


def test_cache_scoped_per_session():
    msgs = [{"role": "user", "content": "xin chào"}]
    key_a = ConversationCache.key("m", msgs, "session-a")
    key_b = ConversationCache.key("m", msgs, "session-b")
    assert key_a != key_b

    cache = ConversationCache()
    cache.put(key_a, "conv-a")
    assert cache.get(key_a) == "conv-a"
    assert cache.get(key_b) is None


def test_user_agent_and_per_request_cookie_headers():
    settings = Settings(user_agent="UA-TEST/1.0")
    client = DNAgentClient(settings)
    creds = Credentials(cookies={"dn_session": "abc", "dn_csrf": "zzz"}, turnstile_token="tok")

    headers = client._headers(creds)
    assert headers["User-Agent"] == "UA-TEST/1.0"
    assert headers["Cookie"] == "dn_session=abc; dn_csrf=zzz"
    assert headers["X-CSRF-Token"] == "zzz"
    assert headers["cf-turnstile-response"] == "tok"
    assert headers["X-Turnstile-Token"] == "tok"


def test_passthrough_does_not_mix_stored_cookie():
    settings = Settings(cookie="dn_session=stored-value; dn_csrf=stored-csrf")
    client = DNAgentClient(settings)
    creds = Credentials(cookies={"dn_session": "client-value"})

    headers = client._headers(creds)
    assert headers["Cookie"] == "dn_session=client-value"
    assert "stored-value" not in headers["Cookie"]
    assert "X-CSRF-Token" not in headers  # không mượn csrf của phiên đã lưu


def test_static_mode_uses_stored_cookie():
    settings = Settings(cookie="dn_session=stored-value", csrf="stored-csrf")
    client = DNAgentClient(settings)
    headers = client._headers(None)
    # dn-agent kiểm tra double-submit: cookie dn_csrf phải đi kèm header.
    assert headers["Cookie"] == "dn_session=stored-value; dn_csrf=stored-csrf"
    assert headers["X-CSRF-Token"] == "stored-csrf"


def test_default_user_agent_is_chrome_158():
    from dnagent.config import DEFAULT_USER_AGENT

    assert "Chrome/158.0.0.0" in DEFAULT_USER_AGENT
    assert Settings().user_agent == DEFAULT_USER_AGENT


def test_model_alias():
    assert resolve_model("gpt-4o", "dn-agent-pro") == "dn-agent-pro-medium"
    assert resolve_model("dn-agent-max", "dn-agent-pro") == "dn-agent-max"


def test_catalog_has_requested_variants():
    ids = [spec.id for spec in MODEL_CATALOG]
    assert ids[0] == "dn-agent-flash"
    for tier in ("pro", "max"):
        for level in ("low", "medium", "high", "maximum"):
            assert f"dn-agent-{tier}-{level}" in ids
    assert len(ids) == 9


def test_friendly_model_names_normalize():
    assert resolve_model("DN-AGENT Pro low", "x") == "dn-agent-pro-low"
    assert resolve_model("DN-AGENT Max Maximum", "x") == "dn-agent-max-maximum"
    assert resolve_model("dn_agent_pro_high", "x") == "dn-agent-pro-high"
    assert resolve_model("pro-low", "x") == "dn-agent-pro-low"


def test_model_spec_maps_upstream_and_reasoning():
    spec = model_spec("dn-agent-max-high")
    assert spec.upstream == "dn-agent-max"
    assert spec.reasoning == "high"
    assert model_spec("dn-agent-flash").reasoning is None


def test_payload_uses_variant_reasoning():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    payload, _ = build_upstream_payload(
        body, model="dn-agent-pro", conversation_id=None, default_reasoning="maximum"
    )
    assert payload["model"] == "dn-agent-pro"
    assert payload["reasoning"] == "maximum"


def test_body_reasoning_overrides_variant():
    body = {
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "low",
    }
    payload, _ = build_upstream_payload(
        body, model="dn-agent-max", conversation_id=None, default_reasoning="maximum"
    )
    assert payload["reasoning"] == "low"


def test_payload_with_conversation_only_sends_new_text():
    body = {
        "messages": [
            {"role": "system", "content": "Bạn là trợ lý"},
            {"role": "user", "content": "câu 1"},
            {"role": "assistant", "content": "đáp 1"},
            {"role": "user", "content": "câu 2"},
        ]
    }
    payload, _ = build_upstream_payload(body, model="dn-agent-pro", conversation_id="conv-9")
    assert payload["conversationId"] == "conv-9"
    assert payload["content"] == "câu 2"


def test_payload_without_conversation_includes_transcript():
    body = {
        "messages": [
            {"role": "user", "content": "câu 1"},
            {"role": "assistant", "content": "đáp 1"},
            {"role": "user", "content": "câu 2"},
        ]
    }
    payload, _ = build_upstream_payload(body, model="dn-agent-pro", conversation_id=None)
    assert "conversationId" not in payload
    assert "Người dùng: câu 1" in payload["content"]
    assert "Trợ lý: đáp 1" in payload["content"]
    assert payload["content"].rstrip().endswith("câu 2")


def test_cache_ttl_and_key():
    cache = ConversationCache(ttl=60)
    key = ConversationCache.key("m", [{"role": "user", "content": "x"}])
    cache.put(key, "conv-1")
    assert cache.get(key) == "conv-1"
    assert cache.get("khác") is None


def test_cloudflare_url_regex_skips_control_endpoint():
    assert CF_URL_RE.search("INF |  https://api.trycloudflare.com  |") is None
    url = CF_URL_RE.search("INF |  https://violet-fox-lamp.trycloudflare.com  |").group(0)
    assert url == "https://violet-fox-lamp.trycloudflare.com"


def test_ngrok_url_regex():
    assert NGROK_URL_RE.search('{"url":"https://ab12-1-2-3.ngrok-free.app"}').group(0) == (
        "https://ab12-1-2-3.ngrok-free.app"
    )
