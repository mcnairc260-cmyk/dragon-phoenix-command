"""Who can do what: sign-in, sessions, roles, and attacks through the browser."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from .control import BASE_URL, PASSWORD, ControlRig, Person

# The lowest role for every route. A new route without an entry here fails the test.
ROLES = {
    "GET /auth/me": "auditor",
    "POST /auth/logout": "auditor",
    "POST /auth/password": "auditor",
    "GET /users": "admin",
    "POST /users": "admin",
    "PATCH /users/{user_id}": "admin",
    "GET /agents": "auditor",
    "POST /agents": "admin",
    "GET /agents/{agent_id}": "auditor",
    "PATCH /agents/{agent_id}": "admin",
    "POST /agents/{agent_id}/status": "operator",
    "PUT /agents/{agent_id}/policies": "admin",
    "GET /agents/{agent_id}/effective-policy": "auditor",
    "POST /agents/{agent_id}/tokens": "admin",
    "POST /agents/{agent_id}/tokens/{token_id}/revoke": "operator",
    "GET /agents/{agent_id}/workspace": "auditor",
    "GET /agents/{agent_id}/workspace/file": "operator",
    "PUT /agents/{agent_id}/workspace/file": "admin",
    "GET /sessions": "auditor",
    "POST /sessions/{session_id}/end": "operator",
    "GET /policies": "auditor",
    "POST /policies": "admin",
    "GET /policies/schema": "auditor",
    "GET /policies/templates": "auditor",
    "POST /policies/check": "auditor",
    "POST /policies/simulate": "auditor",
    "GET /policies/{policy_id}": "auditor",
    "GET /policies/{policy_id}/versions": "auditor",
    "POST /policies/{policy_id}/versions": "admin",
    "POST /policies/{policy_id}/archive": "admin",
    "GET /actions": "auditor",
    "GET /actions/{action_id}": "auditor",
    "GET /approvals": "auditor",
    "GET /approvals/{approval_id}": "auditor",
    "POST /approvals/{approval_id}/approve": "operator",
    "POST /approvals/{approval_id}/reject": "operator",
    "POST /approvals/{approval_id}/quarantine": "operator",
    "GET /permission-rules": "auditor",
    "POST /permission-rules/{rule_id}/revoke": "operator",
    "GET /incidents": "auditor",
    "GET /incidents/{incident_id}": "auditor",
    "PATCH /incidents/{incident_id}": "operator",
    "GET /overview": "auditor",
    "GET /health": "auditor",
    "GET /audit": "auditor",
    "GET /audit/verify": "auditor",
    "GET /audit/export": "auditor",
    "GET /audit/stream": "auditor",
    "GET /costs": "auditor",
    "GET /costs/budgets": "auditor",
    "POST /costs/budgets": "admin",
    "PUT /costs/budgets/{budget_id}": "admin",
    "GET /costs/bills": "auditor",
    "POST /costs/bills": "admin",
    "GET /emergency": "auditor",
    "POST /emergency/stop": "operator",
    "POST /emergency/release": "admin",
    "GET /integrations": "auditor",
    "GET /mcp-servers": "auditor",
    "POST /mcp-servers/look": "admin",
    "PUT /mcp-servers/{server_id}": "admin",
    "POST /mcp-servers/{server_id}/{change}": "admin",
    "GET /executor": "auditor",
    "GET /settings/{key}": "auditor",
    "PUT /settings/{key}": "admin",
}
OPEN = {"POST /auth/login"}
RANK = ("auditor", "operator", "admin")


def _routes(control: ControlRig, prefix: str) -> set[str]:
    return {
        f"{method.upper()} {path.removeprefix(prefix)}"
        for path, item in control.app.openapi()["paths"].items()
        if path.startswith(prefix)
        for method in item
    }


def _filled(route: str) -> tuple[str, str]:
    method, path = route.split(" ")
    for name, value in (("{key}", "risk"), ("{change}", "disable"), ("{server_id}", "none")):
        path = path.replace(name, value)
    while "{" in path:
        head, _, rest = path.partition("{")
        path = f"{head}none{rest.partition('}')[2]}"
    return method, path


def browser(control: ControlRig) -> TestClient:
    return TestClient(control.app, base_url=BASE_URL, raise_server_exceptions=False)


class TestRoles:
    def test_every_route_has_a_role(self, control: ControlRig) -> None:
        assert _routes(control, "/api/v1") == set(ROLES) | OPEN

    def test_every_route_with_every_role(self, control: ControlRig) -> None:
        nobody, agent = browser(control), control.agent()
        people = {
            "auditor": control.auditor,
            "operator": control.operator,
            "admin": control.admin,
        }
        wrong: list[str] = []
        for route, needed in ROLES.items():
            method, path = _filled(route)
            for who, client in (("nobody", nobody), ("agent", agent.http)):
                status = client.request(method, f"/api/v1{path}", json={}).status_code
                if status != 401:
                    wrong.append(f"{who} {route}: {status}")
            if path in ("/auth/logout", "/audit/stream"):
                continue
            for role, person in people.items():
                answer = person.http.request(
                    method, f"/api/v1{path}", json={}, headers={"x-csrf-token": person.csrf}
                )
                allowed = RANK.index(role) >= RANK.index(needed)
                if allowed == (answer.status_code in (401, 403)) or answer.status_code >= 500:
                    wrong.append(f"{role} {route}: {answer.status_code}")
        assert wrong == []

    def test_the_agent_door_takes_agent_tokens_only(self, control: ControlRig) -> None:
        nobody, admin = browser(control), control.admin
        for route in _routes(control, "/agent/v1"):
            method, path = _filled(route)
            for client in (nobody, admin.http):
                answer = client.request(
                    method, f"/agent/v1{path}", json={}, headers={"x-csrf-token": admin.csrf}
                )
                assert answer.status_code == 401, route

    def test_an_operator_cannot_do_the_work_of_an_admin(self, control: ControlRig) -> None:
        agent = control.agent()
        path = f"/agents/{agent.id}/status"
        for status in ("DISABLED", "REVOKED"):
            control.operator.post(path, {"status": status, "reason": "Try."}, expect=403)
        control.admin.post(path, {"status": "DISABLED", "reason": "Off."})
        control.operator.post(path, {"status": "ACTIVE", "reason": "Try."}, expect=403)
        control.operator.post(path, {"status": "SUSPENDED", "reason": "Try."}, expect=403)


class TestSignIn:
    def login(self, control: ControlRig, name: str, password: str) -> Any:
        body = {"username": name, "password": password}
        return browser(control).post("/api/v1/auth/login", json=body)

    def test_a_wrong_name_and_a_wrong_password_look_the_same(self, control: ControlRig) -> None:
        first = self.login(control, "ada", "wrong-password-1")
        second = self.login(control, "nobody", "wrong-password-1")
        assert first.status_code == second.status_code == 401
        assert first.json() == second.json()
        assert "set-cookie" not in first.headers

    def test_a_password_typed_as_a_name_is_not_stored(self, control: ControlRig) -> None:
        self.login(control, "My-Secret-Passphrase-1", "x")
        assert not control.sql(
            "SELECT 1 FROM audit_events WHERE payload ILIKE '%my-secret-passphrase-1%'"
        )

    def test_the_cookie(self, control: ControlRig) -> None:
        cookie = self.login(control, "ada", PASSWORD).headers["set-cookie"]
        for part in ("HttpOnly", "SameSite=strict", "Path=/"):
            assert part in cookie
        token = cookie.split("=", 1)[1].split(";", 1)[0]
        assert not control.sql("SELECT 1 FROM user_sessions WHERE token_hash = %s", token)

    def test_too_many_wrong_passwords(self, control: ControlRig) -> None:
        for _ in range(8):
            assert self.login(control, "ada", "wrong-password").status_code == 401
        assert self.login(control, "ada", PASSWORD).status_code == 429
        assert self.login(control, "olga", PASSWORD).status_code == 200, "others can still work"
        control.sql("UPDATE users SET locked_until = now() - interval '1 second'")
        assert self.login(control, "ada", PASSWORD).status_code == 200

    def test_guessing_from_one_address_is_slowed_down(self, control: ControlRig) -> None:
        codes = [self.login(control, f"name{n}", "x").status_code for n in range(35)]
        assert codes.count(429) >= 5

    def test_the_password_store(self, control: ControlRig) -> None:
        for (stored,) in control.sql("SELECT password_hash FROM users"):
            assert stored.startswith("$argon2id$")

    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE user_sessions SET expires_at = now()",
            "UPDATE user_sessions SET last_seen_at = now() - interval '2 hours'",
            "UPDATE user_sessions SET revoked_at = now()",
            "UPDATE users SET status = 'DISABLED'",
        ],
    )
    def test_a_session_ends(self, control: ControlRig, sql: str) -> None:
        person = control.auditor
        person.get("/auth/me")
        control.sql(sql)
        person.call("GET", "/auth/me", expect=401)

    def test_sign_out(self, control: ControlRig) -> None:
        person = control.auditor
        cookie = dict(person.http.cookies)
        person.post("/auth/logout")
        old = browser(control)
        old.cookies.update(cookie)
        assert old.get("/api/v1/auth/me").status_code == 401

    def test_a_new_password_ends_the_other_sessions(self, control: ControlRig) -> None:
        here, there = control.auditor, Person(control.app, "otto")
        wrong = {"current_password": "wrong", "new_password": "Another-Good-One-9"}
        here.post("/auth/password", wrong, expect=403)
        weak = {"current_password": PASSWORD, "new_password": "short"}
        assert here.post("/auth/password", weak, expect=400)["error"]["code"] == "WEAK_PASSWORD"
        good = {"current_password": PASSWORD, "new_password": "Another-Good-One-9"}
        here.post("/auth/password", good)
        here.get("/auth/me")
        there.call("GET", "/auth/me", expect=401)
        assert self.login(control, "otto", PASSWORD).status_code == 401
        assert self.login(control, "otto", "Another-Good-One-9").status_code == 200

    def test_a_new_role_ends_the_sessions(self, control: ControlRig) -> None:
        person = control.operator
        user_id = person.get("/auth/me")["user"]["id"]
        control.admin.patch(f"/users/{user_id}", {"role": "auditor"})
        person.call("GET", "/auth/me", expect=401)
        again = Person(control.app, "olga")
        again.post("/emergency/stop", {"reason": "Try."}, expect=403)

    def test_the_last_admin_stays(self, control: ControlRig) -> None:
        user_id = control.admin.get("/auth/me")["user"]["id"]
        for change in ({"role": "auditor"}, {"status": "DISABLED"}):
            refused = control.admin.patch(f"/users/{user_id}", change, expect=409)
            assert refused["error"]["code"] == "LAST_ADMIN"

    def test_users(self, control: ControlRig) -> None:
        body = {"username": "Nina", "password": "A-Very-Good-One-3", "role": "auditor"}
        made = control.admin.post("/users", body, expect=201)
        assert made["username"] == "nina"
        assert "password" not in json.dumps(made)
        control.admin.post("/users", body, expect=409)
        control.admin.post("/users", {**body, "username": "x y"}, expect=400)
        control.admin.post("/users", {**body, "username": "bob", "password": "bob"}, expect=400)
        control.admin.patch(f"/users/{made['id']}", {"status": "DISABLED"})
        assert self.login(control, "nina", "A-Very-Good-One-3").status_code == 401


STOP = {"reason": "Attack."}


class TestBrowserAttacks:
    def test_a_request_without_the_security_token(self, control: ControlRig) -> None:
        person = control.operator
        for headers in ({}, {"x-csrf-token": "wrong"}, {"x-csrf-token": control.admin.csrf}):
            answer = person.http.post("/api/v1/emergency/stop", json=STOP, headers=headers)
            assert answer.status_code == 403
            assert answer.json()["error"]["code"] == "CSRF"

    @pytest.mark.parametrize(
        "headers",
        [
            {"origin": "https://evil.example"},
            {"origin": "null"},
            {"origin": "http://localhost:8080.evil.example"},
            {"origin": "http://localhost:9999"},
            {"sec-fetch-site": "cross-site"},
            {"sec-fetch-site": "same-site"},
        ],
    )
    def test_a_request_from_another_website(
        self, control: ControlRig, headers: dict[str, str]
    ) -> None:
        person = control.operator
        answer = person.http.post(
            "/api/v1/emergency/stop",
            json=STOP,
            headers={"x-csrf-token": person.csrf, **headers},
        )
        assert answer.json()["error"]["code"] == "WRONG_ORIGIN"
        body = {"username": "ada", "password": PASSWORD}
        login = browser(control).post("/api/v1/auth/login", json=body, headers=headers)
        assert login.status_code == 403

    def test_our_own_page_works(self, control: ControlRig) -> None:
        person = control.operator
        headers = {"origin": BASE_URL, "sec-fetch-site": "same-origin"}
        person.call("POST", "/emergency/stop", json=STOP, headers=headers)

    def test_a_wrong_host_name(self, control: ControlRig) -> None:
        answer = control.admin.http.get("/api/v1/agents", headers={"host": "evil.example"})
        assert answer.status_code == 400

    def test_security_headers(self, control: ControlRig) -> None:
        for path in ("/healthz", "/api/v1/agents", "/nowhere"):
            headers = control.admin.http.get(path).headers
            assert "default-src 'none'" in headers["content-security-policy"]
            assert "frame-ancestors 'none'" in headers["content-security-policy"]
            assert headers["x-content-type-options"] == "nosniff"
            assert headers["x-frame-options"] == "DENY"
            assert headers["cache-control"] == "no-store"
            assert "server" not in headers
            assert "access-control-allow-origin" not in headers

    def test_html_in_a_name_stays_text(self, control: ControlRig) -> None:
        name = "<script>alert(1)</script>"
        control.agent(name=name)
        answer = control.auditor.http.get("/api/v1/agents")
        assert answer.headers["content-type"] == "application/json"
        assert answer.json()[0]["name"] == name


class TestInput:
    def test_an_answer_never_repeats_the_password(self, control: ControlRig) -> None:
        body = {"username": "ada", "password": "Unique-Typo-55", "extra": "Unique-Typo-55"}
        answer = browser(control).post("/api/v1/auth/login", json=body)
        assert answer.status_code == 422
        assert "Unique-Typo-55" not in answer.text

    def test_a_huge_body(self, control: ControlRig) -> None:
        answer = browser(control).post(
            "/api/v1/auth/login", content=b"x" * 5_000_000, headers={"content-length": "5000000"}
        )
        assert answer.status_code == 413

    @pytest.mark.parametrize("text", ["' OR 1=1 --", "'; DROP TABLE agents; --", "\\", "%_%"])
    def test_sql_in_every_text_field(self, control: ControlRig, text: str) -> None:
        agent = control.agent()
        for query in ({"text": text}, {"event_type": text}):
            assert control.auditor.get("/audit", **query)["items"] == []
        assert control.auditor.get("/actions", action_type=text)["items"] == []
        for path in ("/audit", "/actions", "/sessions", "/audit/export"):
            answer = control.auditor.http.get(f"/api/v1{path}", params={"agent_id": text})
            assert answer.status_code == 422, path
            assert answer.json()["error"]["code"] == "INVALID_VALUE"
        for path in (f"/agents/{text}", f"/audit?decision={text}", f"/audit?risk_level={text}"):
            assert control.auditor.http.get(f"/api/v1{path}").status_code == 422, path
        body = {"username": text, "password": text}
        assert browser(control).post("/api/v1/auth/login", json=body).status_code == 401
        assert control.auditor.get(f"/agents/{agent.id}")["id"] == agent.id

    def test_a_zero_byte(self, control: ControlRig) -> None:
        for path in ("/audit?text=%00", "/actions?agent_id=%00", "/agents/%00"):
            answer = control.auditor.http.get(f"/api/v1{path}")
            assert answer.status_code == 422, path

    def test_strange_cursors(self, control: ControlRig) -> None:
        for value in ("x", "2020-01-01", "9999999999999999999999", "a|b", "|"):
            answer = control.auditor.http.get("/api/v1/actions", params={"after": value})
            assert answer.status_code < 500, value


class TestAgentTokens:
    def test_the_token_is_not_stored(self, control: ControlRig) -> None:
        agent = control.agent()
        secret = agent.token.split("_", 3)[3]
        for table in ("agent_credentials", "audit_events"):
            for (text,) in control.sql(f"SELECT t::text FROM {table} t"):
                assert secret not in text
        assert secret not in json.dumps(control.admin.get(f"/agents/{agent.id}"))

    def test_wrong_and_old_tokens(self, control: ControlRig) -> None:
        agent = control.agent()
        for token in ("", "x", agent.token[:-1] + ("A" if agent.token[-1] != "A" else "B")):
            answer = agent.http.get("/agent/v1/me", headers={"authorization": f"Bearer {token}"})
            assert answer.status_code == 401
        control.sql("UPDATE agent_credentials SET expires_at = now()")
        agent.call("GET", "/me", expect=401)
        assert control.events("agent.token_refused")

    def test_a_flood_of_wrong_tokens(self, control: ControlRig) -> None:
        agent = control.agent()
        wrong = {"authorization": "Bearer aegis_agt_wrong"}
        codes = [agent.http.get("/agent/v1/me", headers=wrong).status_code for _ in range(70)]
        assert codes.count(429) >= 10
        assert len(control.events("agent.token_refused")) == 1, "the log does not fill up"
        agent.call("GET", "/me", expect=200)
