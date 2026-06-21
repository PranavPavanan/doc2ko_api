import asyncio
import json
import re
import uuid
from typing import Any, List, Optional

from langchain_core.callbacks.manager import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable


class _StructuredOutputRunnable(Runnable):
    """Wraps _GenEngineChatModel to parse JSON into a Pydantic schema."""

    def __init__(self, llm, schema):
        self.llm = llm
        self.schema = schema

    def _get_schema_json(self) -> str:
        try:
            return json.dumps(self.schema.model_json_schema(), indent=2)
        except Exception:
            return str(self.schema)

    def _inject_json_instruction(self, messages: List[BaseMessage]) -> List[BaseMessage]:
        schema_str = self._get_schema_json()
        json_instruction = (
            "You MUST respond with ONLY a valid JSON object that strictly matches this schema:\n"
            + schema_str
            + "\nDo NOT include any explanation, markdown, or text outside the JSON object."
        )
        new_messages = []
        found_system = False
        for msg in messages:
            if isinstance(msg, SystemMessage):
                new_messages.append(SystemMessage(content=msg.content + "\n\n" + json_instruction))
                found_system = True
            else:
                new_messages.append(msg)
        if not found_system:
            new_messages.insert(0, SystemMessage(content=json_instruction))
        return new_messages

    def _parse_response(self, text: str):
        text = text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
        try:
            data = json.loads(text)
            return self.schema.model_validate(data)
        except Exception:
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
                return self.schema.model_validate(data)
            raise

    def invoke(self, input, config=None, **kwargs):
        if isinstance(input, list):
            messages = self._inject_json_instruction(input)
        elif isinstance(input, str):
            messages = self._inject_json_instruction([HumanMessage(content=input)])
        else:
            messages = self._inject_json_instruction([HumanMessage(content=str(input))])
        result = self.llm.invoke(messages)
        text = result.content if hasattr(result, "content") else str(result)
        return self._parse_response(text)


class _GenEngineChatModel(BaseChatModel):
    """LangChain-compatible chat model backed by Capgemini Generative Engine WebSocket API."""

    api_key: str
    model_name: str = "openai.gpt-3.5-turbo"
    temperature: float = 0.6
    max_tokens: int = 4096
    top_p: float = 0.9
    ws_url: str = "wss://ws.generative.engine.capgemini.com/"
    provider: str = "azure"

    @property
    def _llm_type(self) -> str:
        return "generative_engine_websocket"

    def with_structured_output(self, schema, **kwargs) -> Runnable:
        return _StructuredOutputRunnable(llm=self, schema=schema)

    def _messages_to_text(self, messages: List[BaseMessage]):
        system_prompt = ""
        user_text = ""
        for msg in messages:
            if isinstance(msg, SystemMessage):
                system_prompt = msg.content
            elif isinstance(msg, HumanMessage):
                user_text = msg.content
            elif isinstance(msg, AIMessage):
                pass
            else:
                user_text = str(msg.content)
        return user_text or str(messages[-1].content), system_prompt

    async def _async_invoke(self, text: str, system_prompt: str = "") -> str:
        from websockets.asyncio.client import connect as ws_connect

        session_id = str(uuid.uuid4())[:8]
        payload = {
            "action": "run",
            "modelInterface": "langchain",
            "data": {
                "mode": "chain",
                "text": text,
                "modelName": self.model_name,
                "provider": self.provider,
                "files": [],
                "systemPrompt": system_prompt,
                "sessionId": session_id,
                "modelKwargs": {
                    "maxTokens": self.max_tokens,
                    "temperature": self.temperature,
                    "streaming": False,
                    "topP": self.top_p,
                },
            },
        }

        async with ws_connect(
            self.ws_url,
            additional_headers={"x-api-key": self.api_key},
            open_timeout=30,
        ) as ws:
            await ws.send(json.dumps(payload))
            full_response = ""
            for _ in range(120):
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30)
                except asyncio.TimeoutError:
                    break
                data = json.loads(raw)
                action = data.get("action")
                if action == "llm_new_token":
                    token = data.get("data", {}).get("token", {})
                    full_response += token.get("value", "") if isinstance(token, dict) else str(token)
                elif action == "final_response":
                    content = data.get("data", {}).get("content", "")
                    return content if content else full_response
                elif action == "error":
                    err = data.get("data", {}).get("content", str(data))
                    raise RuntimeError(f"Generative Engine error: {err}")
        return full_response

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        text, system_prompt = self._messages_to_text(messages)
        try:
            asyncio.get_running_loop()
            # A loop is already running (e.g. asyncio thread) — spin up a
            # fresh thread so asyncio.run() can create its own loop there.
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(asyncio.run, self._async_invoke(text, system_prompt))
                response_text = future.result(timeout=120)
        except RuntimeError:
            # No running loop — safe to call asyncio.run() directly.
            response_text = asyncio.run(self._async_invoke(text, system_prompt))

        message = AIMessage(content=response_text)
        return ChatResult(generations=[ChatGeneration(message=message)])


def create_llm(model_name, config, account=None, vault_token=None, vault_url=None):
    api_key = config.get("OpenAIGenEngine", "api_key", fallback="").strip()
    if not api_key:
        raise ValueError(
            "OpenAI Generative Engine API Key is not configured. "
            "Please configure your credentials in the GUI or config file."
        )

    model = model_name or config.get("OpenAIGenEngine", "model", fallback="openai.gpt-3.5-turbo").strip()

    return _GenEngineChatModel(
        api_key=api_key,
        model_name=model,
        temperature=0.6,
    )
