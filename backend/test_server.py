import os
import requests
import json

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000")

# Shared input text for all endpoints
input_text = '''
    Artificial intelligence (AI) is the simulation of human intelligence processes
    by machines, especially computer systems. These processes include learning
    (the acquisition of information and rules for using the information), reasoning
    (using rules to reach approximate or definite conclusions), and self-correction.

    AI applications include speech recognition, natural language processing,
    machine vision, expert systems, and robotics. Machine learning, a subset of AI,
    focuses on the development of algorithms that can learn from and make predictions
    or decisions based on data.

    Deep learning, a technique within machine learning, involves neural networks
    with many layers (hence the term "deep"). It has revolutionized AI by enabling
    complex pattern recognition and data processing tasks.

    Ethical considerations in AI include issues of bias in algorithms, privacy concerns
    with data collection, and the impact of AI on jobs and society as a whole.
'''

def test_get_mcq():
    endpoint = '/get_mcq'
    data = {
        'input_text': input_text,
        'max_questions': 5
    }
    response = make_post_request(endpoint, data)
    print(f'/get_mcq Response: {response}')
    assert 'output' in response

def test_get_boolq():
    endpoint = '/get_boolq'
    data = {
        'input_text': input_text,
        'max_questions': 3
    }
    response = make_post_request(endpoint, data)
    print(f'/get_boolq Response: {response}')
    assert 'output' in response

def test_get_shortq():
    endpoint = '/get_shortq'
    data = {
        'input_text': input_text,
        'max_questions': 4
    }
    response = make_post_request(endpoint, data)
    print(f'/get_shortq Response: {response}')
    assert 'output' in response


def test_get_shortq_llm():
    endpoint = '/get_shortq_llm'
    data = {
        'input_text': input_text,
        'max_questions': 3
    }
    response = make_post_request(endpoint, data)
    print(f'/get_shortq_llm Response: {response}')
    assert 'output' in response
    assert len(response['output']) > 0
    for qa in response['output']:
        assert 'question' in qa
        assert 'answer' in qa
    print(f"  Generated {len(response['output'])} questions via Qwen3-0.6B LLM")


def test_get_mcq_llm():
    endpoint = '/get_mcq_llm'
    data = {
        'input_text': input_text,
        'max_questions': 2
    }
    response = make_post_request(endpoint, data)
    print(f'/get_mcq_llm Response: {response}')
    assert 'output' in response
    assert len(response['output']) > 0
    for mcq in response['output']:
        assert 'question' in mcq
        assert 'options' in mcq
        assert 'correct_answer' in mcq
        assert len(mcq['options']) == 4  # Should have 4 options A, B, C, D
    print(f"  Generated {len(response['output'])} MCQ questions via Qwen3-0.6B LLM")


def test_get_boolq_llm():
    endpoint = '/get_boolq_llm'
    data = {
        'input_text': input_text,
        'max_questions': 2
    }
    response = make_post_request(endpoint, data)
    print(f'/get_boolq_llm Response: {response}')
    assert 'output' in response
    assert len(response['output']) > 0
    for bool_q in response['output']:
        assert 'question' in bool_q
        assert 'answer' in bool_q
        assert isinstance(bool_q['answer'], bool)  # Should be boolean
    print(f"  Generated {len(response['output'])} boolean questions via Qwen3-0.6B LLM")


def test_get_problems_llm():
    endpoint = '/get_problems_llm'
    data = {
        'input_text': input_text,
        'max_questions_mcq': 1,
        'max_questions_boolq': 1,
        'max_questions_shortq': 1
    }
    response = make_post_request(endpoint, data)
    print(f'/get_problems_llm Response: {response}')
    assert 'output' in response
    assert len(response['output']) == 3  # Should have 1 of each type

    # Check that we have all three types
    types_found = set()
    for item in response['output']:
        assert 'type' in item
        types_found.add(item['type'])

        if item['type'] == 'mcq':
            assert 'question' in item and 'options' in item and 'correct_answer' in item
        elif item['type'] == 'boolean':
            assert 'question' in item and 'answer' in item
        elif item['type'] == 'short_answer':
            assert 'question' in item and 'answer' in item

    assert types_found == {'mcq', 'boolean', 'short_answer'}
    print(f"  Generated mixed question set with {len(response['output'])} questions via Qwen3-0.6B LLM")

def test_get_problems():
    endpoint = '/get_problems'
    data = {
        'input_text': input_text,
        'max_questions_mcq': 3,
        'max_questions_boolq': 2,
        'max_questions_shortq': 4
    }
    response = make_post_request(endpoint, data)
    print(f'/get_problems Response: {response}')
    assert 'output_mcq' in response
    assert 'output_boolq' in response
    assert 'output_shortq' in response

def test_root():
    endpoint = '/'
    response = requests.get(f'{BASE_URL}{endpoint}')
    print(f'Root Endpoint Response: {response.text}')
    assert response.status_code == 200

def test_get_answer():
    endpoint = '/get_answer'
    data = {
        'input_text': input_text,
        'input_question': [
            "What is artificial intelligence?",
            "What does AI include?",
            "What is deep learning?",
            "What are the ethical considerations in AI?"
        ]
    }
    response = make_post_request(endpoint, data)
    print(f'/get_answer Response: {response}')
    assert 'output' in response

def test_get_boolean_answer():
    endpoint = '/get_boolean_answer'
    data = {
        'input_text': input_text,
        'input_question': [
            "Artificial intelligence is the simulation of human intelligence.",
            "Deep learning does not involve neural networks.",
            "AI applications do not include speech recognition."
        ]
    }
    response = make_post_request(endpoint, data)
    print(f'/get_boolean_answer Response: {response}')
    assert 'output' in response

def make_post_request(endpoint, data):
    url = f'{BASE_URL}{endpoint}'
    headers = {'Content-Type': 'application/json'}
    response = requests.post(url, headers=headers, data=json.dumps(data))
    return response.json()


def test_empty_json_returns_json_error():
    response = requests.post(f'{BASE_URL}/get_mcq', json={})

    assert response.status_code == 400
    assert response.headers.get('Content-Type', '').startswith('application/json')
    assert 'error' in response.json()
    assert 'message' in response.json()

def test_invalid_json_returns_json_error():
    response = requests.post(
        f'{BASE_URL}/get_mcq',
        data='{invalid json',
        headers={'Content-Type': 'application/json'}
    )

    assert response.status_code == 400
    assert response.headers.get('Content-Type', '').startswith('application/json')
    assert 'error' in response.json()
    assert 'message' in response.json()


def test_unsupported_content_type_returns_json_error():
    response = requests.post(
        f'{BASE_URL}/get_mcq',
        data='input_text=hello',
        headers={'Content-Type': 'text/plain'}
    )

    assert response.status_code == 415
    assert response.headers.get('Content-Type', '').startswith('application/json')
    assert 'error' in response.json()
    assert 'message' in response.json()


def test_unknown_endpoint_returns_json_error():
    response = requests.get(f'{BASE_URL}/unknown_endpoint')

    assert response.status_code == 404
    assert response.headers.get('Content-Type', '').startswith('application/json')
    assert 'error' in response.json()
    assert 'message' in response.json()


def test_unsupported_method_returns_json_error():
    response = requests.post(f'{BASE_URL}/getTranscript')

    assert response.status_code == 405
    assert response.headers.get('Content-Type', '').startswith('application/json')
    assert 'error' in response.json()
    assert 'message' in response.json()
    assert 'GET' in response.headers.get('Allow', '')

if __name__ == '__main__':
    test_get_shortq_llm()
    test_get_mcq_llm()
    test_get_boolq_llm()
    test_get_problems_llm()
    test_get_mcq()
    test_get_boolq()
    test_get_shortq()
    test_get_problems()
    test_root()
    test_get_answer()
    test_get_boolean_answer()
