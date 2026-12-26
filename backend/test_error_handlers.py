from flask import Flask, request, jsonify
from error_handlers import register_error_handlers


def create_test_app():
    app = Flask(__name__)
    register_error_handlers(app)

    @app.route("/test", methods=["POST"])
    def test_route():
        data = request.get_json()
        return jsonify({"received": data})

    @app.route("/getTranscript", methods=["GET"])
    def transcript_route():
        return jsonify({"transcript": "test"})

    @app.route("/server-error")
    def server_error():
        raise RuntimeError("Test server error")

    return app


def test_invalid_json():
    client = create_test_app().test_client()
    response = client.post(
        "/test",
        data="{invalid json",
        content_type="application/json"
    )

    assert response.status_code == 400
    assert response.is_json
    assert "error" in response.json
    assert "message" in response.json


def test_unsupported_content_type():
    client = create_test_app().test_client()
    response = client.post("/test", data="hello", content_type="text/plain")

    assert response.status_code == 415
    assert response.is_json
    assert "error" in response.json
    assert "message" in response.json


def test_unknown_endpoint():
    client = create_test_app().test_client()
    response = client.get("/unknown")

    assert response.status_code == 404
    assert response.is_json
    assert "error" in response.json
    assert "message" in response.json

def test_unsupported_method():
    client = create_test_app().test_client()
    response = client.post("/getTranscript")

    assert response.status_code == 405
    assert response.is_json
    assert "error" in response.json
    assert "message" in response.json
    assert "GET" in response.headers.get("Allow", "")


def test_internal_server_error():
    client = create_test_app().test_client()
    response = client.get("/server-error")

    assert response.status_code == 500
    assert response.is_json
    assert "error" in response.json
    assert "message" in response.json
