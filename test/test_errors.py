from proxy.errors import parse_error_payload, parse_error_text


def test_parse_error_payload_includes_openrouter_provider_detail():
    payload = {
        "error": {
            "message": "Provider returned error",
            "code": 503,
            "metadata": {
                "raw": '{"error":{"message":"content safety screening is temporarily unavailable"}}',
                "provider_name": "Nvidia",
            },
        }
    }
    info = parse_error_payload(payload, status=503)
    assert info.status == 503
    assert info.message == (
        "Provider returned error (Nvidia: content safety screening is temporarily unavailable)"
    )


def test_parse_error_text_handles_non_json_raw_metadata():
    payload = {
        "error": {
            "message": "Provider returned error",
            "metadata": {"raw": "upstream unavailable", "provider_name": "Nvidia"},
        }
    }
    info = parse_error_text(__import__("json").dumps(payload), status=503)
    assert "upstream unavailable" in info.message
