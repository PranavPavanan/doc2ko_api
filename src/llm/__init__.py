import importlib
from .base import ModelNotFoundException


def get_llm_provider(model_name, config, tenant_name="Default"):
    vault_token = config.get("KeyVault", "vault_token", fallback=None)
    vault_url = config.get("KeyVault", "vault_url", fallback="http://127.0.0.1:5010/secrets?")

    model_name, cloud_provider = None, model_name
    # Module path updated for src/llm layout
    module_name = f"src.llm.{cloud_provider}_factory"

    try:
        factory_module = importlib.import_module(module_name)
        return factory_module.create_llm(
            model_name, config, account=tenant_name,
            vault_token=vault_token, vault_url=vault_url,
        )
    except ModuleNotFoundError:
        raise ModelNotFoundException(f"No LLM provider found for '{cloud_provider}'")
