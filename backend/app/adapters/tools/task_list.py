import logging

from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool
from app.adapters.tools._task_scope import task_list_id
from app.db.deps import get_db

logger = logging.getLogger("augentia.tool.task_list")


@register_tool
class TaskListTool(BaseTool):
    name = "task_list"
    requires_approval = False
    description = (
        "List all tasks in your task list. Use this to see what work is "
        "available and check overall progress. Prefer working on tasks in id "
        "order."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

    async def execute(self) -> str:
        db = get_db()
        list_id = task_list_id(self.session_id)
        tasks = await db.list_tasks(list_id)
        if not tasks:
            return "No tasks. Use task_create to add one."

        lines = []
        for t in tasks:
            lines.append(f"#{t.id} [{t.status.value}] {t.subject}")
        return "\n".join(lines)
