from lib.jobs.moon_shadow_transport import moon_shadow_target_from_actions


def test_moon_shadow_transport_uses_prior_private_grant_and_only_the_exact_batch():
    env = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "dino02021/blablalink-tools",
        "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "BLABLALINK_MOON_SHADOW_ENABLED": "1",
        "BLABLALINK_MOON_SHADOW_ORIGIN": "https://moon-ingress.example.net",
        "BLABLALINK_MOON_ACCESS_CLIENT_ID": "fake-client-token.access",
        "BLABLALINK_MOON_ACCESS_CLIENT_SECRET": "fake-secret-not-production",
        "BLABLALINK_MOON_SHADOW_UNION_ID": "456", "BLABLALINK_MOON_SHADOW_SHEET_ID": "fixture-sheet",
    }
    calls = []
    instant = [1_800_000_000_000]

    def post(origin, path, payload, headers):
        assert origin == "https://moon-ingress.example.net"
        assert headers["CF-Access-Client-Id"] == env["BLABLALINK_MOON_ACCESS_CLIENT_ID"]
        calls.append((path, payload))
        if path == "/v1/moon/capture-grant":
            assert "members" not in payload
            return {"status": "issued", "batchId": payload["batchId"],
                    "grantId": "fixture_grant_123456", "expiresAt": instant[0] + 120_000}
        return {"status": "queued", "count": 32}

    def allocate(e=env, member=None):
        return moon_shadow_target_from_actions(scope="all", account=None, member_id=member,
                    member_sheet_id="", require_member_report_receipt=False,
                    environ=e, post=post, now=lambda: instant[0])

    assert allocate({**env, "GITHUB_REF": "refs/heads/test"}) is None
    assert allocate(member="99") is None
    assert allocate({**env, "BLABLALINK_MOON_SHADOW_ORIGIN": "https://fake.workers.dev"}) is None
    assert calls == []
    target = allocate()
    assert target.batch_id == "gha_123_2"
    assert len(calls) == 1
    payload = {**calls[0][1], "members": [{} for _ in range(32)]}
    assert not target.enqueue({**payload, "unionId": "999"})
    assert target.enqueue(payload)
    assert calls[-1] == ("/v1/moon/capture-submit", {"grantId": "fixture_grant_123456", "payload": payload})
    instant[0] += 120_000
    assert not target.enqueue(payload)
    assert len(calls) == 2
