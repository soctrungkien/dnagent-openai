from dnagent.config import parse_cookies, resolve_model
from dnagent.convert import ConversationCache, build_upstream_payload
from dnagent.tunnel import CF_URL_RE, NGROK_URL_RE


def test_parse_cookie_raw_value():
    assert parse_cookies("eyJhbGciOi") == {"dn_session": "eyJhbGciOi"}


def test_parse_cookie_header():
    cookies = parse_cookies("dn_session=abc; dn_csrf=xyz; _ga=1")
    assert cookies["dn_session"] == "abc"
    assert cookies["dn_csrf"] == "xyz"


def test_model_alias():
    assert resolve_model("gpt-4o", "dn-agent-pro") == "dn-agent-pro"
    assert resolve_model("dn-agent-max", "dn-agent-pro") == "dn-agent-max"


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
