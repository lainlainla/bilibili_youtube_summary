"""Local Flask UI: select TXT files, then summarize directly or in a queue."""

from pathlib import Path
import secrets
import threading

from flask import Flask, jsonify, render_template, request

from pipeline import list_transcripts, read_transcript
from settings import OUTPUT_DIR, effective_key, load_agent, load_local, public_local, save_local
from task_queue import TaskQueue
from reader import list_documents, read_document, update_document, update_marks, organize_library
from auto_merge import AutoMerge

app = Flask(__name__)
app.config.update(MAX_CONTENT_LENGTH=1024 * 1024,
                  TRUSTED_HOSTS=["127.0.0.1", "localhost"],
                  LOCAL_TOKEN=secrets.token_urlsafe(32))
settings_lock = threading.Lock()
tasks = TaskQueue()
auto_merger = AutoMerge(tasks)


@app.before_request
def protect_local_api():
    if request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        if origin and origin != request.host_url.rstrip("/"):
            return jsonify(error="请从本机页面发起操作。"), 403
        if not secrets.compare_digest(request.headers.get("X-Summary-Token", ""), app.config["LOCAL_TOKEN"]):
            return jsonify(error="页面连接已过期，请刷新后再试。"), 403


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("请求必须为 JSON 对象。")
    return data


@app.errorhandler(ValueError)
def invalid(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(OSError)
def file_error(error):
    return jsonify(error="无法读写本地文件，请检查目录、文件是否存在及访问权限。"), 400


@app.errorhandler(413)
def too_large(error):
    return jsonify(error="请求过大，请减少选择的文件数量。"), 413


@app.get("/")
def index():
    return render_template("index.html", local_token=app.config["LOCAL_TOKEN"])


@app.get("/reader")
def reader_page():
    return render_template("reader.html", local_token=app.config["LOCAL_TOKEN"])


@app.get("/api/library")
def library():
    archive_state = organize_library()
    return jsonify(documents=list_documents(), output_dir=str(OUTPUT_DIR), archived=archive_state["archived"])


@app.get("/api/library/document")
def library_document():
    return jsonify(read_document(request.args.get("name")))


@app.post("/api/library/document")
def save_library_document():
    request.max_content_length = 9 * 1024 * 1024
    data = body()
    return jsonify(update_document(data.get("name"), data.get("text"), data.get("revision")))


@app.post("/api/library/metadata")
def library_metadata():
    data = body()
    name = data.pop("name", None)
    return jsonify(update_marks(name, data))


@app.get("/api/merge/automatic")
def automatic_merge_state():
    return jsonify(auto_merger.public())


@app.post("/api/merge/automatic")
def configure_automatic_merge():
    data = body()
    return jsonify(auto_merger.configure(data.get("enabled"), data.get("retry", False)))


@app.get("/api/settings")
def get_settings():
    return jsonify(public_local(load_local()))


@app.post("/api/settings")
def update_settings():
    with settings_lock:
        config = save_local(body())
    return jsonify(public_local(config))


@app.get("/api/agent")
def get_agent():
    config, system, user = load_agent()
    return jsonify(settings=config, system=system, user=user)


@app.get("/api/files")
def files():
    source_dir = load_local()["source_dir"]
    items = list_transcripts(source_dir)
    active = tasks.active_paths()
    for item in items:
        item["queue_status"] = active.get(str((Path(source_dir) / item["name"]).resolve()))
    return jsonify(files=items, output_dir=str(OUTPUT_DIR), output_exists=OUTPUT_DIR.is_dir())


def prepare_inputs(names):
    if (not isinstance(names, list) or not names or len(names) > 100
            or any(not isinstance(name, str) for name in names)):
        raise ValueError("请选择 1–100 个 TXT 文件。")
    config = load_local()
    key = effective_key(config)
    if not key:
        raise ValueError("请先保存 DeepSeek API Key，或设置 DEEPSEEK_API_KEY 环境变量后启动。")
    agent = load_agent()
    inputs = []
    # Validate the whole selection before adding any item, and freeze its text.
    for name in dict.fromkeys(names):
        try:
            item = read_transcript(config["source_dir"], name)
        except ValueError as error:
            raise ValueError(f"{name}：{error} 本批次尚未加入队列。") from None
        inputs.append(item)
    return inputs, key, agent


@app.post("/api/summarize")
def start_summary():
    inputs, key, agent = prepare_inputs([body().get("name")])
    return jsonify(tasks.submit(inputs, key, agent, immediate=True)), 202


@app.post("/api/queue")
def enqueue():
    inputs, key, agent = prepare_inputs(body().get("names"))
    return jsonify(tasks.submit(inputs, key, agent)), 202


@app.get("/api/queue")
def queue_state():
    return jsonify(tasks.state())


@app.post("/api/queue/start")
def start_queue():
    return jsonify(tasks.start())


@app.post("/api/queue/pause")
def pause_queue():
    return jsonify(tasks.pause())


@app.post("/api/queue/<task_id>/remove")
def remove_pending(task_id):
    return jsonify(tasks.remove(task_id))


@app.get("/api/tasks/<task_id>")
def task_details(task_id):
    return jsonify(tasks.get(task_id))


if __name__ == "__main__":
    auto_merger.start()
    app.run(host="127.0.0.1", port=7861, debug=False, threaded=True)
