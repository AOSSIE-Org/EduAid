from flask import Flask, request, jsonify
from flask_cors import CORS
from pprint import pprint
import nltk
import subprocess
import os
import atexit
import ctypes
import glob
import inspect
import signal
import threading
from functools import wraps

from sklearn.metrics.pairwise import cosine_similarity
from sklearn.feature_extraction.text import TfidfVectorizer
nltk.download("stopwords")
nltk.download('punkt_tab')
from Generator import main
from Generator.question_filters import make_question_harder
from Generator.llm_generator import LLMQuestionGenerator
import re
import json
import spacy
from transformers import pipeline
from spacy.lang.en.stop_words import STOP_WORDS
from string import punctuation
from heapq import nlargest
import random
import webbrowser
from apiclient import discovery
from httplib2 import Http
from oauth2client import client, file, tools
from mediawikiapi import MediaWikiAPI

app = Flask(__name__)
CORS(app)
print("Starting Flask App...")

SERVICE_ACCOUNT_FILE = './service_account_key.json'
SCOPES = ['https://www.googleapis.com/auth/documents.readonly']

MCQGen = main.MCQGenerator()
answer = main.AnswerPredictor()
BoolQGen = main.BoolQGenerator()
ShortQGen = main.ShortQGenerator()
qg = main.QuestionGenerator()
docs_service = main.GoogleDocsService(SERVICE_ACCOUNT_FILE, SCOPES)
file_processor = main.FileProcessor()
mediawikiapi = MediaWikiAPI()
qa_model = pipeline("question-answering")
llm_generator = LLMQuestionGenerator()


ML_TIMEOUT_SECONDS = 120
ML_MAX_CONCURRENT_WORKERS = 4
ML_CANCEL_GRACE_SECONDS = 1.0

_ml_inflight_slots = threading.BoundedSemaphore(ML_MAX_CONCURRENT_WORKERS)
_active_cancel_event = threading.local()
_active_ops_lock = threading.Lock()
_active_ops = set()


def _async_raise_in_thread(thread_id, exc_type):
    """Inject an exception into a running Python worker thread to unwind hung code."""
    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        ctypes.c_ulong(thread_id),
        ctypes.py_object(exc_type),
    )
    if res > 1:
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), None)
        return False
    return res == 1


class _SupervisedOperation:
    """Runs a single ML task on a supervised worker thread with completion callbacks."""

    def __init__(self, func, args, kwargs, cancel_event):
        self.func = func
        self.args = args
        self.kwargs = kwargs
        self.cancel_event = cancel_event
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = []
        self._completed = False
        self._result = None
        self._exc = None
        self._thread = threading.Thread(
            target=self._run,
            name="eduaid-ml-worker",
            daemon=True,
        )

    def add_done_callback(self, callback):
        run_now = False
        with self._lock:
            if self._completed:
                run_now = True
            else:
                self._callbacks.append(callback)
        if run_now:
            callback(self)

    def _notify_done(self):
        with self._lock:
            if self._completed:
                return
            self._completed = True
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        self._done.set()
        for callback in callbacks:
            try:
                callback(self)
            except Exception:
                app.logger.exception("Error in worker completion callback")

    def _run(self):
        prev_event = getattr(_active_cancel_event, "event", None)
        _active_cancel_event.event = self.cancel_event
        try:
            check_operation_cancelled()
            self._result = self.func(*self.args, **self.kwargs)
        except BaseException as exc:
            self._exc = exc
        finally:
            _active_cancel_event.event = prev_event
            with _active_ops_lock:
                _active_ops.discard(self)
            self._notify_done()

    def start(self):
        with _active_ops_lock:
            _active_ops.add(self)
        self._thread.start()

    def wait(self, timeout):
        return self._done.wait(timeout=timeout)

    def result(self):
        if self._exc is not None:
            raise self._exc
        return self._result

    def terminate_after_grace(self, grace_seconds=None):
        grace = ML_CANCEL_GRACE_SECONDS if grace_seconds is None else grace_seconds
        self.cancel_event.set()

        def _supervise():
            if self._done.wait(timeout=grace):
                return
            for _ in range(20):
                if self._done.is_set() or not self._thread.is_alive():
                    break
                tid = self._thread.ident
                if tid is not None:
                    _async_raise_in_thread(tid, MLTimeoutError)
                if self._done.wait(timeout=0.05):
                    break

        watcher = threading.Thread(
            target=_supervise,
            name="eduaid-ml-supervisor",
            daemon=True,
        )
        watcher.start()


def _cancel_active_ops():
    with _active_ops_lock:
        ops = list(_active_ops)
    for op in ops:
        op.cancel_event.set()


atexit.register(_cancel_active_ops)


class MLTimeoutError(Exception):
    """Raised when an ML operation exceeds the timeout or is cancelled."""
    pass


def is_operation_cancelled():
    """Return True if the current timed-out worker has been asked to stop."""
    event = getattr(_active_cancel_event, "event", None)
    return event is not None and event.is_set()


def check_operation_cancelled():
    """Abort cooperative worker execution once its request timeout expires."""
    if is_operation_cancelled():
        raise MLTimeoutError("Operation cancelled after timeout")


llm_generator._cancel_hook = check_operation_cancelled


def run_with_timeout(func, *args, timeout_seconds=None, **kwargs):
    """Run an ML operation on a supervised worker with bounded timeout.

    Strictly limits active workers with `_ml_inflight_slots`, signals
    per-operation cancellation on timeout, and forcibly terminates stuck Python
    workers after `ML_CANCEL_GRACE_SECONDS`. Slots are released exclusively via
    the worker completion callback once the thread actually exits.
    """
    if timeout_seconds is None:
        timeout_seconds = ML_TIMEOUT_SECONDS
    if not _ml_inflight_slots.acquire(blocking=False):
        raise MLTimeoutError("ML worker pool is saturated by timed-out operations")
    cancel_event = threading.Event()
    op = _SupervisedOperation(func, args, kwargs, cancel_event)
    op.add_done_callback(lambda _op: _ml_inflight_slots.release())
    try:
        op.start()
    except Exception:
        with _active_ops_lock:
            _active_ops.discard(op)
        _ml_inflight_slots.release()
        raise
    if not op.wait(timeout_seconds):
        op.terminate_after_grace()
        raise MLTimeoutError(
            f"Operation timed out after {timeout_seconds} seconds"
        )
    return op.result()


def with_timeout(timeout_seconds=ML_TIMEOUT_SECONDS):
    """Decorator that runs the wrapped function via run_with_timeout."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            return run_with_timeout(f, *args, timeout_seconds=timeout_seconds, **kwargs)
        return wrapper
    return decorator


def process_input_text(input_text, use_mediawiki):
    check_operation_cancelled()
    if use_mediawiki == 1:
        input_text = mediawikiapi.summary(input_text, 8)
        check_operation_cancelled()
    return input_text


def _parse_input_text_payload():
    data = request.get_json(silent=True)
    input_text = data.get("input_text") if isinstance(data, dict) else None
    if not isinstance(input_text, str) or not input_text.strip():
        return None, (jsonify({"error": "input_text must be a non-empty string"}), 400)
    return data, None


def _execute_timed_json_route(route_name, worker, build_response):
    try:
        output = run_with_timeout(worker)
        return jsonify(build_response(output))
    except MLTimeoutError:
        return jsonify({"error": "Request timed out. The model took too long to respond."}), 504
    except Exception as e:
        app.logger.exception("Error in %s: %s", route_name, e)
        return jsonify({"error": "An internal server error occurred."}), 500


@app.route("/get_mcq", methods=["POST"])
def get_mcq():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)
    max_questions = data.get("max_questions", 4)

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        result = MCQGen.generate_mcq(
            {"input_text": processed, "max_questions": max_questions}
        )
        check_operation_cancelled()
        return result

    return _execute_timed_json_route(
        "/get_mcq",
        _run,
        lambda output: {"output": output["questions"]},
    )


@app.route("/get_boolq", methods=["POST"])
def get_boolq():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)
    max_questions = data.get("max_questions", 4)

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        result = BoolQGen.generate_boolq(
            {"input_text": processed, "max_questions": max_questions}
        )
        check_operation_cancelled()
        return result

    return _execute_timed_json_route(
        "/get_boolq",
        _run,
        lambda output: {"output": output["Boolean_Questions"]},
    )


@app.route("/get_shortq", methods=["POST"])
def get_shortq():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)
    max_questions = data.get("max_questions", 4)

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        result = ShortQGen.generate_shortq(
            {"input_text": processed, "max_questions": max_questions}
        )
        check_operation_cancelled()
        return result

    return _execute_timed_json_route(
        "/get_shortq",
        _run,
        lambda output: {"output": output["questions"]},
    )


def _run_llm_route(route_name, method_name, build_args):
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        method = getattr(llm_generator, method_name)
        args = build_args(data)
        try:
            accepts_cancel = "cancel_check" in inspect.signature(method).parameters
        except (TypeError, ValueError):
            accepts_cancel = False
        if accepts_cancel:
            questions = method(processed, *args, cancel_check=check_operation_cancelled)
        else:
            questions = method(processed, *args)
        check_operation_cancelled()
        return questions

    return _execute_timed_json_route(
        route_name,
        _run,
        lambda questions: {"output": questions},
    )


@app.route("/get_shortq_llm", methods=["POST"])
def get_shortq_llm():
    return _run_llm_route(
        "/get_shortq_llm",
        "generate_short_questions",
        lambda data: (data.get("max_questions", 4),),
    )


@app.route("/get_mcq_llm", methods=["POST"])
def get_mcq_llm():
    return _run_llm_route(
        "/get_mcq_llm",
        "generate_mcq_questions",
        lambda data: (data.get("max_questions", 4),),
    )


@app.route("/get_boolq_llm", methods=["POST"])
def get_boolq_llm():
    return _run_llm_route(
        "/get_boolq_llm",
        "generate_boolean_questions",
        lambda data: (data.get("max_questions", 4),),
    )


@app.route("/get_problems_llm", methods=["POST"])
def get_problems_llm():
    return _run_llm_route(
        "/get_problems_llm",
        "generate_all_questions",
        lambda data: (
            data.get("max_questions_mcq", 2),
            data.get("max_questions_boolq", 2),
            data.get("max_questions_shortq", 2),
        ),
    )


@app.route("/get_problems", methods=["POST"])
def get_problems():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)
    max_questions_mcq = data.get("max_questions_mcq", 4)
    max_questions_boolq = data.get("max_questions_boolq", 4)
    max_questions_shortq = data.get("max_questions_shortq", 4)

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        output1 = MCQGen.generate_mcq(
            {"input_text": processed, "max_questions": max_questions_mcq}
        )
        check_operation_cancelled()
        output2 = BoolQGen.generate_boolq(
            {"input_text": processed, "max_questions": max_questions_boolq}
        )
        check_operation_cancelled()
        output3 = ShortQGen.generate_shortq(
            {"input_text": processed, "max_questions": max_questions_shortq}
        )
        check_operation_cancelled()
        return {
            "output_mcq": output1,
            "output_boolq": output2,
            "output_shortq": output3,
        }

    return _execute_timed_json_route("/get_problems", _run, lambda outputs: outputs)


@app.route("/get_mcq_answer", methods=["POST"])
def get_mcq_answer():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    input_questions = data.get("input_question", [])
    input_options = data.get("input_options", [])

    if not input_questions or not input_options or len(input_questions) != len(input_options):
        return jsonify({"output": []})

    def _run():
        outputs = []
        for question, options in zip(input_questions, input_options):
            check_operation_cancelled()
            # Generate answer using the QA model
            qa_response = qa_model(question=question, context=input_text)
            generated_answer = qa_response["answer"]

            # Calculate similarity between generated answer and each option
            options_with_answer = options + [generated_answer]
            vectorizer = TfidfVectorizer().fit_transform(options_with_answer)
            vectors = vectorizer.toarray()
            generated_answer_vector = vectors[-1].reshape(1, -1)

            similarities = cosine_similarity(vectors[:-1], generated_answer_vector).flatten()
            max_similarity_index = similarities.argmax()

            # Return the option with the highest similarity
            outputs.append(options[max_similarity_index])
        return outputs

    return _execute_timed_json_route(
        "/get_mcq_answer",
        _run,
        lambda outputs: {"output": outputs},
    )


@app.route("/get_shortq_answer", methods=["POST"])
def get_answer():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    input_questions = data.get("input_question", [])
    if not input_questions:
        return jsonify({"output": []})

    def _run():
        answers = []
        for question in input_questions:
            check_operation_cancelled()
            qa_response = qa_model(question=question, context=input_text)
            answers.append(qa_response["answer"])
        return answers

    return _execute_timed_json_route(
        "/get_shortq_answer",
        _run,
        lambda answers: {"output": answers},
    )


@app.route("/get_boolean_answer", methods=["POST"])
def get_boolean_answer():
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    input_questions = data.get("input_question", [])
    if not input_questions:
        return jsonify({"output": []})

    def _run():
        output = []
        for question in input_questions:
            check_operation_cancelled()
            qa_response = answer.predict_boolean_answer(
                {"input_text": input_text, "input_question": question}
            )
            output.append("True" if qa_response else "False")
        return output

    return _execute_timed_json_route(
        "/get_boolean_answer",
        _run,
        lambda output: {"output": output},
    )


@app.route('/get_content', methods=['POST'])
def get_content():
    try:
        data = request.get_json(silent=True) or {}
        document_url = data.get('document_url')
        if not document_url:
            return jsonify({'error': 'Document URL is required'}), 400

        text = run_with_timeout(docs_service.get_document_content, document_url)
        return jsonify(text)
    except MLTimeoutError:
        return jsonify({'error': 'Request timed out while retrieving document content.'}), 504
    except ValueError as e:
        app.logger.exception("ValueError in /get_content: %s", e)
        return jsonify({'error': 'Bad request'}), 400
    except Exception as e:
        app.logger.exception("Unhandled exception in /get_content: %s", e)
        return jsonify({'error': 'Internal server error'}), 500


@app.route("/generate_gform", methods=["POST"])
def generate_gform():
    data = request.get_json()
    qa_pairs = data.get("qa_pairs", "")
    question_type = data.get("question_type", "")
    SCOPES = "https://www.googleapis.com/auth/forms.body"
    DISCOVERY_DOC = "https://forms.googleapis.com/$discovery/rest?version=v1"

    store = file.Storage("token.json")
    creds = None
    if not creds or creds.invalid:
        flow = client.flow_from_clientsecrets("credentials.json", SCOPES)
        creds = tools.run_flow(flow, store)

    form_service = discovery.build(
        "forms",
        "v1",
        http=creds.authorize(Http()),
        discoveryServiceUrl=DISCOVERY_DOC,
        static_discovery=False,
    )
    NEW_FORM = {
        "info": {
            "title": "EduAid form",
        }
    }
    requests_list = []

    if question_type == "get_shortq":
        for index, qapair in enumerate(qa_pairs):
            requests = {
                "createItem": {
                    "item": {
                        "title": qapair["question"],
                        "questionItem": {
                            "question": {
                                "required": True,
                                "textQuestion": {},
                            }
                        },
                    },
                    "location": {"index": index},
                }
            }
            requests_list.append(requests)
    elif question_type == "get_mcq":
        for index, qapair in enumerate(qa_pairs):
            # Extract and filter the options
            options = qapair.get("options", [])
            valid_options = [
                opt for opt in options if opt
            ]  # Filter out empty or None options

            # Ensure the answer is included in the choices
            choices = [qapair["answer"]] + valid_options[
                :3
            ]  # Include up to the first 3 options

            # Randomize the order of the choices
            random.shuffle(choices)

            # Prepare the request structure
            choices_list = [{"value": choice} for choice in choices]

            requests = {
                "createItem": {
                    "item": {
                        "title": qapair["question"],
                        "questionItem": {
                            "question": {
                                "required": True,
                                "choiceQuestion": {
                                    "type": "RADIO",
                                    "options": choices_list,
                                },
                            }
                        },
                    },
                    "location": {"index": index},
                }
            }

            requests_list.append(requests)
    elif question_type == "get_boolq":
        for index, qapair in enumerate(qa_pairs):
            choices_list = [
                {"value": "True"},
                {"value": "False"},
            ]
            requests = {
                "createItem": {
                    "item": {
                        "title": qapair["question"],
                        "questionItem": {
                            "question": {
                                "required": True,
                                "choiceQuestion": {
                                    "type": "RADIO",
                                    "options": choices_list,
                                },
                            }
                        },
                    },
                    "location": {"index": index},
                }
            }

            requests_list.append(requests)
    else:
        for index, qapair in enumerate(qa_pairs):
            if "options" in qapair and qapair["options"]:
                options = qapair["options"]
                valid_options = [
                    opt for opt in options if opt
                ]  # Filter out empty or None options
                choices = [qapair["answer"]] + valid_options[
                    :3
                ]  # Include up to the first 3 options
                random.shuffle(choices)
                choices_list = [{"value": choice} for choice in choices]
                question_structure = {
                    "choiceQuestion": {
                        "type": "RADIO",
                        "options": choices_list,
                    }
                }
            elif "answer" in qapair:
                question_structure = {"textQuestion": {}}
            else:
                question_structure = {
                    "choiceQuestion": {
                        "type": "RADIO",
                        "options": [
                            {"value": "True"},
                            {"value": "False"},
                        ],
                    }
                }

            requests = {
                "createItem": {
                    "item": {
                        "title": qapair["question"],
                        "questionItem": {
                            "question": {
                                "required": True,
                                **question_structure,
                            }
                        },
                    },
                    "location": {"index": index},
                }
            }
            requests_list.append(requests)

    NEW_QUESTION = {"requests": requests_list}

    result = form_service.forms().create(body=NEW_FORM).execute()
    form_service.forms().batchUpdate(
        formId=result["formId"], body=NEW_QUESTION
    ).execute()

    edit_url = jsonify(result["responderUri"])
    webbrowser.open_new_tab(
        "https://docs.google.com/forms/d/" + result["formId"] + "/edit"
    )
    return edit_url


def _run_hard_route(route_name, answer_style, dict_items=True):
    data, error_response = _parse_input_text_payload()
    if error_response is not None:
        return error_response
    input_text = data.get("input_text", "")
    use_mediawiki = data.get("use_mediawiki", 0)
    input_questions = data.get("input_question", [])

    def _run():
        processed = process_input_text(input_text, use_mediawiki)
        generated = qg.generate(
            article=processed, num_questions=input_questions, answer_style=answer_style
        )
        check_operation_cancelled()
        if not dict_items:
            result = []
            for q in generated:
                check_operation_cancelled()
                result.append(make_question_harder(q))
            return result
        for item in generated:
            check_operation_cancelled()
            item["question"] = make_question_harder(item["question"])
        return generated

    return _execute_timed_json_route(
        route_name,
        _run,
        lambda output: {"output": output},
    )


@app.route("/get_shortq_hard", methods=["POST"])
def get_shortq_hard():
    return _run_hard_route("/get_shortq_hard", "sentences", dict_items=True)


@app.route("/get_mcq_hard", methods=["POST"])
def get_mcq_hard():
    return _run_hard_route("/get_mcq_hard", "multiple_choice", dict_items=True)


@app.route("/get_boolq_hard", methods=["POST"])
def get_boolq_hard():
    return _run_hard_route("/get_boolq_hard", "true_false", dict_items=False)

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({"error": "No file part"}), 400

    file = request.files['file']

    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400

    content = file_processor.process_file(file)
    
    if content:
        return jsonify({"content": content})
    else:
        return jsonify({"error": "Unsupported file type or error processing file"}), 400

@app.route("/", methods=["GET"])
def hello():
    return "The server is working fine"

def clean_transcript(file_path):
    """Extracts and cleans transcript from a VTT file."""
    with open(file_path, "r", encoding="utf-8") as file:
        lines = file.readlines()

    transcript_lines = []
    skip_metadata = True  # Skip lines until we reach actual captions

    for line in lines:
        line = line.strip()

        # Skip metadata lines like "Kind: captions" or "Language: en"
        if line.lower().startswith(("kind:", "language:", "webvtt")):
            continue
        
        # Detect timestamps like "00:01:23.456 --> 00:01:25.789"
        if "-->" in line:
            skip_metadata = False  # Now real captions start
            continue
        
        if not skip_metadata:
            # Remove formatting tags like <c>...</c> and <00:00:00.000>
            line = re.sub(r"<[^>]+>", "", line)
            transcript_lines.append(line)

    return " ".join(transcript_lines).strip()

@app.route('/getTranscript', methods=['GET'])
def get_transcript():
    video_id = request.args.get('videoId')
    if not video_id:
        return jsonify({"error": "No video ID provided"}), 400

    try:
        subprocess.run(
            [
                "yt-dlp",
                "--write-auto-sub",
                "--sub-lang",
                "en",
                "--skip-download",
                "--sub-format",
                "vtt",
                "-o",
                f"subtitles/{video_id}.vtt",
                f"https://www.youtube.com/watch?v={video_id}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=ML_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Request timed out while fetching transcript."}), 504
    except Exception as e:
        app.logger.exception("Error in /getTranscript: %s", e)
        return jsonify({"error": "An internal server error occurred."}), 500

    # Find the latest .vtt file in the "subtitles" folder
    subtitle_files = glob.glob("subtitles/*.vtt")
    if not subtitle_files:
        return jsonify({"error": "No subtitles found"}), 404

    latest_subtitle = max(subtitle_files, key=os.path.getctime)
    transcript_text = clean_transcript(latest_subtitle)

    # Optional: Clean up the file after reading
    os.remove(latest_subtitle)

    return jsonify({"transcript": transcript_text})

if __name__ == "__main__":
    os.makedirs("subtitles", exist_ok=True)
    app.run()
