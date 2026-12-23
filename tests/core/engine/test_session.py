"""core.engine.session의 Session 관리(연결 재사용·쿠키 차단) 단위 테스트 (#62, 원본 #31).

tests/unit/test_network_session.py에서 이주했다. 검증 내용·기대 동작 무변경.
"""

import threading

import requests

import app.network as network
import core.engine.session as session


def test_module_session_is_a_requests_session() -> None:
    """API 호출용 모듈 수준 공유 세션이 requests.Session이어야 한다."""
    assert isinstance(session._session, requests.Session)


def test_thread_session_is_reused_within_same_thread() -> None:
    """같은 스레드에서 get_thread_session은 항상 같은 Session을 돌려준다."""
    first = session.get_thread_session()
    second = session.get_thread_session()

    assert isinstance(first, requests.Session)
    assert first is second


def test_thread_session_is_distinct_across_threads() -> None:
    """다른 스레드에서는 별도의 Session이 생성된다 (스레드 안전성 확보 방식)."""
    main_session = session.get_thread_session()
    other_sessions = []

    def worker() -> None:
        other_sessions.append(session.get_thread_session())

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert len(other_sessions) == 1
    assert isinstance(other_sessions[0], requests.Session)
    assert other_sessions[0] is not main_session


def test_session_does_not_store_response_cookies() -> None:
    """응답의 Set-Cookie가 세션에 저장되지 않아야 한다 (기존 동작 유지).

    쿠키 차단 정책이 적용된 세션은 어떤 도메인의 쿠키도 저장(set_ok)하지 않는다.
    """
    from http.cookiejar import Cookie
    from urllib.request import Request

    policy = session._make_session().cookies.get_policy()

    cookie = Cookie(
        version=0,
        name="NID_AUT",
        value="dummy",
        port=None,
        port_specified=False,
        domain="api.chzzk.naver.com",
        domain_specified=False,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
    )
    request = Request("https://api.chzzk.naver.com/service")

    assert policy.set_ok(cookie, request) is False


def test_content_network_reexports_core_session() -> None:
    """content.network의 하위 호환 re-export가 core 구현과 동일 객체여야 한다 (#62).

    기존 테스트·호출부는 network._session 객체의 get을 monkeypatch하므로,
    두 모듈이 같은 세션 객체를 공유해야 목킹·동작이 기존과 동일하게 유지된다.
    """
    assert network._session is session._session
    # get_thread_session·_make_session의 re-export는 #259 B3에서 제거됐다 —
    # 쓰는 쪽(app/viewmodels/card_fetch.py)이 core.engine.session에서 직접 가져온다
    assert not hasattr(network, "get_thread_session")
    assert not hasattr(network, "_make_session")


# ================================================================ 응답 중계 (#822)


def test_relay_is_none_when_the_calling_thread_has_no_response_hook() -> None:
    """부른 스레드의 세션에 응답 hook이 없으면 for_current_thread가 None이어야 한다.

    새 스레드(세션 없음) · 세션은 있고 hook 없음
    -> 둘 다 None
    """
    got: list[object] = []

    def check() -> None:
        got.append(session.ResponseRelay.for_current_thread())
        session.get_thread_session()
        got.append(session.ResponseRelay.for_current_thread())

    worker = threading.Thread(target=check)
    worker.start()
    worker.join(5)

    assert got == [None, None]


def test_relay_hands_worker_responses_to_the_calling_thread_hooks() -> None:
    """맡은 스레드가 모은 응답은 relay를 부른 스레드에서 그 스레드의 세션 hook으로 넘어가야 한다.

    부른 스레드 세션에 hook 하나, 맡은 스레드 둘이 차례로 응답 "a" · "b"를 hook으로 흘림
    -> relay 전에는 hook 호출 0번, relay 뒤 ["a", "b"]가 부른 스레드에서 불린다
    -> 맡은 스레드 세션에 단 hook은 collecting을 나간 뒤 남지 않는다 · relay를 다시 부르면 더 넘기지 않는다
    """
    seen: list[tuple[object, int]] = []

    def hook(response: object, *args: object, **kwargs: object) -> None:
        seen.append((response, threading.get_ident()))

    caller_hooks = session.get_thread_session().hooks["response"]
    caller_hooks.append(hook)
    try:
        relay = session.ResponseRelay.for_current_thread()
        assert relay is not None
        left: list[list] = []

        def work(response: str) -> None:
            with relay.collecting():
                for each in list(session.get_thread_session().hooks["response"]):
                    each(response)
            left.append(list(session.get_thread_session().hooks["response"]))

        for response in ("a", "b"):
            worker = threading.Thread(target=work, args=(response,))
            worker.start()
            worker.join(5)

        assert seen == []
        relay.relay()
        relay.relay()
    finally:
        caller_hooks.remove(hook)

    assert seen == [("a", threading.get_ident()), ("b", threading.get_ident())]
    assert left == [[], []]


def test_two_relays_do_not_share_collected_responses() -> None:
    """중계 둘은 각자 모은 응답만 넘겨야 한다.

    중계 A가 "a"를, 중계 B가 "b"를 모은 뒤 A만 relay
    -> hook에 ["a"]만 넘어온다
    """
    seen: list[object] = []
    caller_hooks = session.get_thread_session().hooks["response"]
    caller_hooks.append(lambda response, *args, **kwargs: seen.append(response))
    try:
        first = session.ResponseRelay.for_current_thread()
        second = session.ResponseRelay.for_current_thread()
        assert first is not None and second is not None

        def work(relay: session.ResponseRelay, response: str) -> None:
            with relay.collecting():
                for each in list(session.get_thread_session().hooks["response"]):
                    each(response)

        for relay, response in ((first, "a"), (second, "b")):
            worker = threading.Thread(target=work, args=(relay, response))
            worker.start()
            worker.join(5)
        first.relay()
    finally:
        caller_hooks.pop()

    assert seen == ["a"]
