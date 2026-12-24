import logging

from app.adapters.tools.base import BaseTool
from app.adapters.tools.registry import register_tool
from app.adapters.tools._task_scope import task_list_id
from app.db.deps import get_db

logger = logging.getLogger("augentia.tool.task_get")


@register_tool
class TaskGetTool(BaseTool):
    name = "task_get"
    requires_approval = False
    description = (
        "Retrieve the full details of a single task by its id: the complete "
        "description, status and metadata. Use this before starting work on a "
        "task to get the full requirements."
    )

    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The id of the task to retrieve (e.g. '1').",
                },
            },
            "required": ["task_id"],
            "additionalProperties": False,
        }

    async def execute(self, task_id: str) -> str:
        db = get_db()
        list_id = task_list_id(self.session_id)
        task = await db.get_task(list_id, task_id)
        if task is None:
            return f"Error: Task #{task_id} not found."

        lines = [
            f"Task #{task.id}",
            f"  subject: {task.subject}",
            f"  status: {task.status.value}",
            f"  description: {task.description}",
        ]
        if task.metadata:
            lines.append(f"  metadata: {task.metadata}")
        return "\n".join(lines)
