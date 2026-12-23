"""One serial worker with a pause between tasks and an in-memory waiting list."""

from copy import deepcopy
import secrets
import threading
import time

from pipeline import summarize
from reader import read_document
from settings import load_agent


class TaskQueue:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = []
        self.current = None
        self.recent = []
        self.paused = True
        self.worker_active = False
        self.revision = 0

    @staticmethod
    def public(task, details=False):
        fields = ("id", "title", "source_name", "status", "model", "created_at",
                  "started_at", "finished_at", "error", "warning", "saved_path", "kind", "sources", "automatic")
        result = {name: deepcopy(task[name]) for name in fields if name in task}
        if details and "result" in task:
            result["result"] = deepcopy(task["result"])
        return result

    def _state_locked(self):
        return {"current": self.public(self.current) if self.current else None,
                "pending": [self.public(task) for task in self.pending],
                "recent": [self.public(task) for task in self.recent],
                "paused": self.paused, "revision": self.revision}

    def state(self):
        with self.lock:
            return self._state_locked()

    def active_paths(self):
        with self.lock:
            tasks = self.pending + ([self.current] if self.current else [])
            return {task["source_path"]: task["status"] for task in tasks}

    def get(self, task_id):
        with self.lock:
            tasks = self.pending + self.recent + ([self.current] if self.current else [])
            for task in tasks:
                if task["id"] == task_id:
                    return self.public(task, details=True)
        raise ValueError("任务不存在或服务已重启。")

    def submit(self, inputs, key, agent, *, immediate=False, start_if_idle=False,
               before_request=None, on_finished=None, checkpoint=None, reduce_agent=None):
        with self.lock:
            idle = not self.current and not self.pending
            if immediate and (self.current or self.pending):
                raise ValueError("已有运行或等待任务，请使用“批量加入队列”。")
            if reduce_agent is None and any(len(item["text"]) > agent[0]["max_input_chars"] for item in inputs):
                reduce_agent = load_agent("merge_reduce")
            active = {task["source_path"] for task in self.pending}
            if self.current:
                active.add(self.current["source_path"])
            added, skipped = [], []
            for item in inputs:
                if item["source_path"] in active:
                    skipped.append(item["source_name"])
                    continue
                task = {"id": secrets.token_hex(12), "title": item["title"],
                        "source_name": item["source_name"], "source_path": item["source_path"],
                        "status": "queued", "model": agent[0]["model"], "created_at": time.time(),
                        "text": item["text"], "key": key, "agent": deepcopy(agent),
                        "kind": item.get("kind", "summary"), "sources": deepcopy(item.get("sources", [])),
                        "automatic": item.get("automatic", False),
                        "before_request": before_request, "on_finished": on_finished,
                        "checkpoint": checkpoint, "reduce_agent": deepcopy(reduce_agent)}
                self.pending.append(task)
                active.add(item["source_path"])
                added.append(task["id"])
            if immediate or (start_if_idle and idle):
                self.paused = False
            self.revision += 1
            self._launch_locked()
            return {"added": added, "skipped": skipped, "queue": self._state_locked()}

    def _launch_locked(self):
        if self.worker_active or self.paused or not self.pending:
            return
        self.worker_active = True
        try:
            threading.Thread(target=self._run, daemon=True).start()
        except RuntimeError:
            self.worker_active = False
            self.paused = True
            raise ValueError("无法启动任务，等待项已保留，请重新开始队列。") from None

    def start(self):
        with self.lock:
            self.paused = False
            self.revision += 1
            self._launch_locked()
            if not self.pending and not self.current:
                self.paused = True
            return self._state_locked()

    def pause(self):
        with self.lock:
            self.paused = True
            self.revision += 1
            return self._state_locked()

    def remove(self, task_id):
        with self.lock:
            for index, task in enumerate(self.pending):
                if task["id"] == task_id:
                    self.pending.pop(index)
                    self.revision += 1
                    return self._state_locked()
        raise ValueError("等待项不存在，可能已经开始执行。")

    def _run(self):
        while True:
            with self.lock:
                if self.paused or not self.pending:
                    if not self.pending:
                        self.paused = True
                    self.worker_active = False
                    self.revision += 1
                    return
                task = self.pending.pop(0)
                self.current = task
                task.update(status="running", started_at=time.time())
                self.revision += 1
            try:
                def check_sources():
                    for source in task["sources"]:
                        if read_document(source["name"])["star"]:
                            raise ValueError(f"{source['name']} 已标记 star，本组已跳过。")
                    if task["before_request"]:
                        task["before_request"]()
                options = {"sources": task["sources"], "before_request": check_sources} if task["kind"] == "merge" else {}
                if task["reduce_agent"] is not None:
                    options["reduce_agent"] = task["reduce_agent"]
                if task["checkpoint"]:
                    options["checkpoint"] = task["checkpoint"]
                result = summarize(task["text"], task["title"], task["key"], task["agent"], **options)
                warning = " ".join(message for message in (result["warning"], result["save"]["error"]) if message)
                update = {"status": "attention" if warning else "completed", "result": result,
                          "warning": warning, "saved_path": result["save"]["path"]}
            except ValueError as error:
                update = {"status": "failed", "error": str(error)}
            except Exception:
                update = {"status": "failed", "error": "总结失败，请检查配置、网络和目录权限。"}
            with self.lock:
                task.update(update, finished_at=time.time())
                callback = task.pop("on_finished", None)
                for field in ("text", "key", "agent", "before_request", "checkpoint", "reduce_agent"):
                    task.pop(field, None)
                self.recent.insert(0, task)
                del self.recent[20:]
                self.current = None
                self.revision += 1
            if callback:
                try:
                    callback(self.public(task, details=True))
                except Exception:
                    with self.lock:
                        task.update(status="attention", warning="任务已结束，但来源归档或合并记录更新失败；请检查目录权限并刷新阅读库。")
                        self.revision += 1
