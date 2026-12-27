from flask import jsonify


def register_error_handlers(app):

    @app.errorhandler(415)
    def handle_unsupported_media_type(error):
        return jsonify({
            "error": "Unsupported Media Type",
            "message": "The request must use a supported content type, such as application/json."
        }), 415

    @app.errorhandler(400)
    def handle_bad_request(error):
        return jsonify({
            "error": "Bad Request",
            "message": "The request is invalid or contains malformed JSON."
        }), 400

    @app.errorhandler(404)
    def handle_not_found(error):
        return jsonify({
            "error": "Not Found",
            "message": "The requested resource was not found."
        }), 404

    @app.errorhandler(405)
    def handle_method_not_allowed(error):
        response = jsonify({
            "error": "Method Not Allowed",
            "message": "The HTTP method is not allowed for this endpoint."
        })
        response.status_code = 405

        if hasattr(error, "valid_methods") and error.valid_methods:
            response.headers["Allow"] = ", ".join(error.valid_methods)

        return response

    @app.errorhandler(500)
    def handle_internal_server_error(error):
        app.logger.error("Internal server error: %s", error)
        return jsonify({
            "error": "Internal Server Error",
            "message": "An unexpected server error occurred."
        }), 500
