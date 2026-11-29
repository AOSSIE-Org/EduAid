import importlib
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parent


def _load_server_module():
    """Import backend.server with heavy ML/Google dependencies stubbed."""
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    generator_pkg = types.ModuleType("Generator")
    generator_pkg.main = MagicMock()
    question_filters_mod = types.ModuleType("Generator.question_filters")
    question_filters_mod.make_question_harder = MagicMock()
    llm_generator_mod = types.ModuleType("Generator.llm_generator")
    llm_generator_mod.LLMQuestionGenerator = MagicMock()

    nltk_mod = types.ModuleType("nltk")
    nltk_mod.download = MagicMock()

    sklearn_mod = types.ModuleType("sklearn")
    sklearn_metrics = types.ModuleType("sklearn.metrics")
    sklearn_pairwise = types.ModuleType("sklearn.metrics.pairwise")
    sklearn_pairwise.cosine_similarity = MagicMock()
    sklearn_feature_extraction = types.ModuleType("sklearn.feature_extraction")
    sklearn_text = types.ModuleType("sklearn.feature_extraction.text")
    sklearn_text.TfidfVectorizer = MagicMock()

    spacy_mod = types.ModuleType("spacy")
    spacy_lang = types.ModuleType("spacy.lang")
    spacy_en = types.ModuleType("spacy.lang.en")
    spacy_stop = types.ModuleType("spacy.lang.en.stop_words")
    spacy_stop.STOP_WORDS = set()

    transformers_mod = types.ModuleType("transformers")
    transformers_mod.pipeline = MagicMock()

    apiclient_mod = types.ModuleType("apiclient")
    apiclient_mod.discovery = MagicMock()
    httplib2_mod = types.ModuleType("httplib2")
    httplib2_mod.Http = MagicMock()
    oauth2_mod = types.ModuleType("oauth2client")
    oauth2_mod.client = MagicMock()
    oauth2_mod.file = MagicMock()
    oauth2_mod.tools = MagicMock()
    mediawiki_mod = types.ModuleType("mediawikiapi")
    mediawiki_mod.MediaWikiAPI = MagicMock()

    stubs = {
        "nltk": nltk_mod,
        "sklearn": sklearn_mod,
        "sklearn.metrics": sklearn_metrics,
        "sklearn.metrics.pairwise": sklearn_pairwise,
        "sklearn.feature_extraction": sklearn_feature_extraction,
        "sklearn.feature_extraction.text": sklearn_text,
        "Generator": generator_pkg,
        "Generator.main": generator_pkg.main,
        "Generator.question_filters": question_filters_mod,
        "Generator.llm_generator": llm_generator_mod,
        "spacy": spacy_mod,
        "spacy.lang": spacy_lang,
        "spacy.lang.en": spacy_en,
        "spacy.lang.en.stop_words": spacy_stop,
        "transformers": transformers_mod,
        "apiclient": apiclient_mod,
        "httplib2": httplib2_mod,
        "oauth2client": oauth2_mod,
        "mediawikiapi": mediawiki_mod,
    }

    with patch.dict(sys.modules, stubs):
        sys.modules.pop("server", None)
        return importlib.import_module("server")


def test_run_with_timeout_returns_immediately_on_timeout():
    server = _load_server_module()
    release_worker = threading.Event()

    def slow_ml():
        release_worker.wait(timeout=2.0)
        return "done"

    try:
        start = time.monotonic()
        with pytest.raises(server.MLTimeoutError):
            server.run_with_timeout(slow_ml, timeout_seconds=0.05)
        elapsed = time.monotonic() - start
        assert elapsed < 0.35
    finally:
        release_worker.set()
        time.sleep(0.05)


def test_run_with_timeout_bounds_outstanding_workers_and_recovers():
    server = _load_server_module()
    gate = threading.Event()
    started = threading.Event()
    active = 0
    lock = threading.Lock()

    def block_worker():
        nonlocal active
        with lock:
            active += 1
            if active == server.ML_MAX_CONCURRENT_WORKERS:
                started.set()
        gate.wait(timeout=2.0)
        return "ok"

    try:
        for _ in range(server.ML_MAX_CONCURRENT_WORKERS):
            with pytest.raises(server.MLTimeoutError):
                server.run_with_timeout(block_worker, timeout_seconds=0.02)
        assert started.wait(timeout=1.0)

        start = time.monotonic()
        with pytest.raises(server.MLTimeoutError, match="saturated"):
            server.run_with_timeout(lambda: "fast", timeout_seconds=1.0)
        assert time.monotonic() - start < 0.2
    finally:
        gate.set()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            assert server.run_with_timeout(lambda: "recovered", timeout_seconds=1.0) == "recovered"
            break
        except server.MLTimeoutError:
            time.sleep(0.02)
    else:
        pytest.fail("Worker slots were not released after blocked tasks finished")


@pytest.mark.parametrize("path", ["/get_mcq", "/get_boolq", "/get_shortq"])
def test_ml_endpoints_return_504_promptly_on_timeout(path):
    server = _load_server_module()
    release_worker = threading.Event()

    def stall(_payload):
        release_worker.wait(timeout=2.0)
        return {"questions": [], "Boolean_Questions": []}

    attr_map = {
        "/get_mcq": ("MCQGen", "generate_mcq"),
        "/get_boolq": ("BoolQGen", "generate_boolq"),
        "/get_shortq": ("ShortQGen", "generate_shortq"),
    }
    obj_name, method_name = attr_map[path]
    setattr(getattr(server, obj_name), method_name, stall)

    client = server.app.test_client()
    try:
        with patch.object(server, "ML_TIMEOUT_SECONDS", 0.05):
            # run_with_timeout uses default kwarg captured at definition; patch module default via wrapper
            orig_run = server.run_with_timeout

            def short_run(func, *args, timeout_seconds=0.05, **kwargs):
                return orig_run(func, *args, timeout_seconds=0.05, **kwargs)

            with patch.object(server, "run_with_timeout", side_effect=short_run):
                start = time.monotonic()
                resp = client.post(path, json={"input_text": "sample text"})
                elapsed = time.monotonic() - start
                assert resp.status_code == 504
                assert elapsed < 0.35
    finally:
        release_worker.set()
        time.sleep(0.05)


def test_cooperative_cancellation_stops_multistep_worker_and_frees_slot():
    server = _load_server_module()
    step_one_started = threading.Event()
    step_two_ran = threading.Event()
    proceed = threading.Event()

    def multistep_worker():
        step_one_started.set()
        proceed.wait(timeout=2.0)
        server.check_operation_cancelled()
        step_two_ran.set()
        return "finished"

    with pytest.raises(server.MLTimeoutError):
        server.run_with_timeout(multistep_worker, timeout_seconds=0.03)
    assert step_one_started.wait(timeout=1.0)
    proceed.set()
    time.sleep(0.05)
    assert not step_two_ran.is_set()
    assert server.run_with_timeout(lambda: "ok", timeout_seconds=1.0) == "ok"


@pytest.mark.parametrize(
    ("path", "payload", "obj_attr", "expected_key", "expected_val"),
    [
        ("/get_problems", {"input_text": "hello"}, None, "output_mcq", {"questions": [{"q": 1}]}),
        ("/get_mcq_answer", {"input_text": "ctx", "input_question": ["q1"], "input_options": [["a", "b"]]}, None, "output", ["a"]),
        ("/get_shortq_answer", {"input_text": "ctx", "input_question": ["q1"]}, None, "output", ["a"]),
        ("/get_boolean_answer", {"input_text": "ctx", "input_question": ["q1"]}, None, "output", ["True"]),
        ("/get_shortq_llm", {"input_text": "hello"}, None, "output", [{"question": "q", "answer": "a"}]),
        ("/get_mcq_llm", {"input_text": "hello"}, None, "output", [{"question": "q"}]),
        ("/get_boolq_llm", {"input_text": "hello"}, None, "output", [{"question": "q"}]),
        ("/get_problems_llm", {"input_text": "hello"}, None, "output", [{"question": "q"}]),
        ("/get_shortq_hard", {"input_text": "hello", "input_question": 1}, None, "output", [{"question": "harder"}]),
        ("/get_mcq_hard", {"input_text": "hello", "input_question": 1}, None, "output", [{"question": "harder"}]),
        ("/get_boolq_hard", {"input_text": "hello", "input_question": 1}, None, "output", ["harder"]),
    ],
)
def test_all_ml_routes_validate_input_and_handle_200_and_504(
    path, payload, obj_attr, expected_key, expected_val
):
    server = _load_server_module()
    server.MCQGen.generate_mcq = lambda _p: {"questions": [{"q": 1}]}
    server.BoolQGen.generate_boolq = lambda _p: {"Boolean_Questions": ["q1"]}
    server.ShortQGen.generate_shortq = lambda _p: {"questions": [{"q": 1}]}
    server.qa_model = lambda question, context: {"answer": "alpha"}

    class _FakeArray:
        def __getitem__(self, idx):
            return self

        def reshape(self, *args):
            return self

        def flatten(self):
            return self

        def argmax(self):
            return 0

    server.TfidfVectorizer = lambda: types.SimpleNamespace(
        fit_transform=lambda _items: types.SimpleNamespace(toarray=lambda: _FakeArray())
    )
    server.cosine_similarity = lambda _a, _b: _FakeArray()
    server.answer.predict_boolean_answer = lambda _p: True
    server.llm_generator.generate_short_questions = lambda _t, _n: [{"question": "q", "answer": "a"}]
    server.llm_generator.generate_mcq_questions = lambda _t, _n: [{"question": "q"}]
    server.llm_generator.generate_boolean_questions = lambda _t, _n: [{"question": "q"}]
    server.llm_generator.generate_all_questions = lambda _t, _m, _b, _s: [{"question": "q"}]
    server.qg.generate = lambda **kw: (
        ["q1"] if kw.get("answer_style") == "true_false" else [{"question": "q1"}]
    )
    server.make_question_harder = lambda _q: "harder"

    client = server.app.test_client()
    bad = client.post(path, json={})
    assert bad.status_code == 400
    assert "error" in bad.get_json()

    ok = client.post(path, json=payload)
    assert ok.status_code == 200
    expected = ["alpha"] if path == "/get_shortq_answer" else expected_val
    assert ok.get_json()[expected_key] == expected

    with patch.object(server, "run_with_timeout", side_effect=server.MLTimeoutError("timeout")):
        timed_out = client.post(path, json=payload)
        assert timed_out.status_code == 504


def test_get_content_and_get_transcript_timeout_and_validation():
    server = _load_server_module()
    server.docs_service.get_document_content = lambda _url: "doc text"
    client = server.app.test_client()

    assert client.post("/get_content", json={}).status_code == 400
    assert client.post("/get_content", json={"document_url": "https://docs.google.com/document/d/1"}).get_json() == "doc text"

    with patch.object(server, "run_with_timeout", side_effect=server.MLTimeoutError("timeout")):
        assert client.post("/get_content", json={"document_url": "https://docs.google.com/document/d/1"}).status_code == 504

    assert client.get("/getTranscript").status_code == 400
    with patch.object(server.subprocess, "run", side_effect=server.subprocess.TimeoutExpired("yt-dlp", 1)):
        assert client.get("/getTranscript?videoId=abc123").status_code == 504


@pytest.mark.parametrize("bad_input", [42, True, ["text"], {"nested": "x"}, "   ", ""])
def test_llm_route_rejects_non_string_and_blank_input_text_before_submit(bad_input):
    server = _load_server_module()
    called = threading.Event()
    server.llm_generator.generate_short_questions = lambda *a, **kw: called.set()

    client = server.app.test_client()
    resp = client.post("/get_shortq_llm", json={"input_text": bad_input})
    assert resp.status_code == 400
    assert not called.is_set()


def test_supervised_worker_terminates_non_cooperative_loop_and_frees_slot():
    server = _load_server_module()
    exited = threading.Event()

    def uncooperative_spin():
        try:
            while True:
                time.sleep(0.01)
        finally:
            exited.set()

    with patch.object(server, "ML_CANCEL_GRACE_SECONDS", 0.03):
        with pytest.raises(server.MLTimeoutError):
            server.run_with_timeout(uncooperative_spin, timeout_seconds=0.03)
        assert exited.wait(timeout=1.5)

    for _ in range(server.ML_MAX_CONCURRENT_WORKERS):
        assert server.run_with_timeout(lambda: "ok", timeout_seconds=1.0) == "ok"


def _load_llm_generator_class():
    import importlib.util

    llama_mod = types.ModuleType("llama_cpp")
    llama_mod.Llama = MagicMock()
    llm_path = BACKEND_DIR / "Generator" / "llm_generator.py"
    spec = importlib.util.spec_from_file_location("test_llm_generator_mod", llm_path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"llama_cpp": llama_mod}):
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        return mod.LLMQuestionGenerator


def test_llm_generator_serialises_completions_and_respects_cancel_check():
    server = _load_server_module()
    LLMGen = _load_llm_generator_class()
    gen = LLMGen()

    active = 0
    max_active = 0
    counter_lock = threading.Lock()
    first_entered = threading.Event()
    release_first = threading.Event()

    def create_chat_completion(**_kwargs):
        nonlocal active, max_active
        with counter_lock:
            active += 1
            max_active = max(max_active, active)
        first_entered.set()
        release_first.wait(timeout=1.0)
        with counter_lock:
            active -= 1
        return {
            "choices": [
                {"message": {"content": '[{"question": "Q?", "answer": "A"}]'}}
            ]
        }

    gen.llm = types.SimpleNamespace(create_chat_completion=create_chat_completion)

    t1 = threading.Thread(
        target=lambda: gen.generate_short_questions("hello world", max_questions=1),
        daemon=True,
    )
    t1.start()
    assert first_entered.wait(timeout=1.0)

    cancel_flag = threading.Event()

    def check():
        if cancel_flag.is_set():
            raise server.MLTimeoutError("cancelled")

    timer = threading.Timer(0.06, cancel_flag.set)
    timer.start()
    try:
        with pytest.raises(server.MLTimeoutError):
            gen.generate_short_questions("hello world", max_questions=1, cancel_check=check)
    finally:
        timer.cancel()
        release_first.set()
        t1.join(timeout=1.0)

    assert max_active == 1

    # Stage cancellation stops between MCQ -> Boolean -> Short stages.
    stage_calls = []

    def staged_completion(**kwargs):
        stage_calls.append(len(stage_calls))
        if len(stage_calls) == 1:
            cancel_flag.set()
        return {
            "choices": [
                {
                    "message": {
                        "content": '[{"question": "Q?", "options": ["A) 1", "B) 2", "C) 3", "D) 4"], "correct_answer": "A"}]'
                    }
                }
            ]
        }

    cancel_flag.clear()
    gen.llm = types.SimpleNamespace(create_chat_completion=staged_completion)
    with pytest.raises(server.MLTimeoutError):
        gen.generate_all_questions("hello world", 1, 1, 1, cancel_check=check)
    assert stage_calls == [0]
