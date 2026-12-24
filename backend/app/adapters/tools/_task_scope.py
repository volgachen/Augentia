# Sessions without a session_id (standalone / post-restart adapters) share this
# catch-all list so the task tools still function.
_DEFAULT_TASK_LIST_ID = "default"


def task_list_id(session_id: str | None) -> str:
    # Tasks are scoped per individual session: the list id IS the session id.
    return session_id or _DEFAULT_TASK_LIST_ID
