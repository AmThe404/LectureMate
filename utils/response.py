from flask import jsonify


_DEFAULT_RESPONSE_DATA = object()


def api_response(success=True, message="操作成功", data=_DEFAULT_RESPONSE_DATA, status=200):
    response_data = {} if data is _DEFAULT_RESPONSE_DATA else data
    return jsonify({"success": success, "message": message, "data": response_data}), status

