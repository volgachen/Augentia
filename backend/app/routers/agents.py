from typing import List
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.db.interface import IAgentDatabase
from app.db.deps import get_db
from app.models.domain import AgentTemplate, AgentType
from app.core.agent_files import AgentFileError, is_file_backed, agent_dir, AGENT_FILE
from app.core.agent_validation import (
    validate_api_format_or_raise, validate_config, validate_tools,
)
from app.plugins import session_settings
from app.plugins.host import get_plugin_host

router = APIRouter(prefix="/agents", tags=["agents"])


class CreateAgentRequest(BaseModel):
    # Optional fixed id (the seed templates use "main-agent"); the default
    # is a random uuid. An id that already names a file-backed template is
    # refused with 409, like any other write to a file-managed id.
    id: str | None = Field(default=None, min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    agent_type: AgentType
    system_prompt: str = ""
    tool_names: list[str] = Field(default_factory=list)
    config: dict = Field(default_factory=dict)
    openai_model: str = "gpt-4o"
    openai_base_url: str | None = None
    # "chat" (/chat/completions) or "responses" (/responses).
    openai_api_format: str = "chat"


class UpdateAgentRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str | None = None
    tool_names: list[str] | None = None
    config: dict | None = None
    openai_model: str | None = None
    openai_base_url: str | None = None
    openai_api_format: str | None = None


def _bad_request(e: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


def _unprocessable(e: AgentFileError) -> HTTPException:
    return HTTPException(status_code=422, detail={
        "message": f"agent template {e.path} is invalid",
        "agent_file": e.path,
        "error": e.reason,
    })


def _conflict(agent_id: str) -> HTTPException:
    path = str(agent_dir(agent_id) / AGENT_FILE)
    return HTTPException(status_code=409, detail={
        "message": f"agent {agent_id!r} is managed by {path}; edit that file, "
                   "or remove the directory to hand the template back to the database",
        "agent_file": path,
    })


def _masked(agent: AgentTemplate) -> AgentTemplate:
    """Agent with x-secret values in its plugin defaults masked."""
    masked = session_settings.mask_config(get_plugin_host(), agent.config or {})
    if masked is agent.config:
        return agent
    return agent.model_copy(update={"config": masked})


@router.get("", response_model=List[AgentTemplate])
async def list_agents(db: IAgentDatabase = Depends(get_db)):
    return [_masked(a) for a in await db.list_agents()]


@router.post("", response_model=AgentTemplate, status_code=201)
async def create_agent(
    body: CreateAgentRequest,
    db: IAgentDatabase = Depends(get_db),
):
    # A chosen id that already names a file-backed template is a conflict;
    # the default random uuid never collides with a directory.
    if body.id is not None and is_file_backed(body.id):
        raise _conflict(body.id)
    try:
        validate_tools(body.tool_names)
        validate_config(body.config)
        validate_api_format_or_raise(body.openai_api_format)
    except ValueError as e:
        raise _bad_request(e)
    fields = body.model_dump()
    if fields.get("id") is None:
        del fields["id"]  # the model's default (a random uuid) applies
    template = AgentTemplate(**fields)
    return _masked(await db.create_agent(template))


@router.get("/{agent_id}", response_model=AgentTemplate)
async def get_agent(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    try:
        return _masked(await db.get_agent(agent_id))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except AgentFileError as e:
        raise _unprocessable(e)


@router.put("/{agent_id}", response_model=AgentTemplate)
async def update_agent(
    agent_id: str,
    body: UpdateAgentRequest,
    db: IAgentDatabase = Depends(get_db),
):
    # A directory, even with a broken file, means the file owns this id.
    if is_file_backed(agent_id):
        raise _conflict(agent_id)
    try:
        agent = await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

    try:
        if body.tool_names is not None:
            validate_tools(body.tool_names)
        if body.config is not None:
            validate_config(body.config, session_settings.plugins_section(agent.config))
        if body.openai_api_format is not None:
            validate_api_format_or_raise(body.openai_api_format)
    except ValueError as e:
        raise _bad_request(e)

    return _masked(await db.update_agent(agent_id, **body.model_dump(exclude_unset=True)))


@router.get("/{agent_id}/system-prompt/history")
async def get_agent_system_prompt_history(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    """Versions of this agent template's system prompt, newest first.

    A file-backed template has no version chain: its history is the file's
    own (git, editor undo). The list is empty; a broken file is still 422.
    """
    try:
        agent = await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except AgentFileError as e:
        raise _unprocessable(e)
    if not agent.system_prompt_id:
        return []
    return await db.system_prompt_history(agent.system_prompt_id)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, db: IAgentDatabase = Depends(get_db)):
    if is_file_backed(agent_id):
        raise _conflict(agent_id)
    try:
        await db.get_agent(agent_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except AgentFileError as e:
        raise _unprocessable(e)

    await db.delete_agent(agent_id)
