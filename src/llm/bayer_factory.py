import os, base64
from langchain_openai import ChatOpenAI
from .base import get_secret_from_vault

def create_llm(model_name, config, account = None, vault_token = None, vault_url = None):
    auth_mode = config.get("BayerAuth", "mode").lower()

    if auth_mode == "keyvault":
        azure_key_name = config.get("KeyVault", "bayer_user_key", fallback="azure-openai-ikon-apikey")
        creds = get_secret_from_vault(azure_key_name, vault_token, vault_url)
        apiKey = creds.get("password")
    else:
        apiKey = config.get("BayerCredentials", "apiKey", fallback="").strip()
        if not apiKey:
            raise ValueError(
                "Bayer/Custom OpenAI API Key is not configured. "
                "Please configure your credentials in the GUI or config file."
            )
        apiKey = base64.b64decode(apiKey).decode("utf-8")

    EndPoint = config.get("BayerCredentials", "Endpoint", fallback="").strip()
    model = model_name or config.get("BayerCredentials", "Model", fallback="").strip()
    
    # Validate required fields
    if not EndPoint:
        raise ValueError("Bayer/Custom OpenAI Endpoint is not configured.")
    if not model:
        raise ValueError("Bayer/Custom OpenAI Model is not configured.")


    return ChatOpenAI(openai_api_base = EndPoint, openai_api_key=apiKey, model=model)


