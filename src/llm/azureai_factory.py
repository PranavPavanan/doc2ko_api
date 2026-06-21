import os, base64
from langchain_openai import AzureChatOpenAI
from .base import get_secret_from_vault


def create_llm(model_name, config, account=None, vault_token=None, vault_url=None):
    # Support both [Azure] (new) and [AzureAuth]/[AzureCredentials] (legacy) sections
    if config.has_section("Azure"):
        auth_mode = config.get("Azure", "auth_mode", fallback="direct").lower()
    elif config.has_section("AzureAuth"):
        auth_mode = config.get("AzureAuth", "mode", fallback="direct").lower()
    else:
        auth_mode = "direct"

    if auth_mode == "keyvault":
        if config.has_section("Azure"):
            azure_key_name = config.get("Azure", "keyvault_azure_key_name", fallback="azure-openai-ikon-apikey")
        else:
            azure_key_name = config.get("KeyVault", "azure_user_key", fallback="azure-openai-ikon-apikey")
        creds = get_secret_from_vault(azure_key_name, vault_token, vault_url)
        api_key = creds.get("password")
    else:
        if config.has_section("Azure"):
            api_key = config.get("Azure", "api_key", fallback="").strip()
        else:
            api_key = config.get("AzureCredentials", "APIKey", fallback="").strip()

        if not api_key:
            raise ValueError(
                "Azure OpenAI API Key is not configured. "
                "Please configure your Azure credentials in the GUI or config file."
            )
        try:
            # Safely attempt to decode if it is base64
            decoded_bytes = base64.b64decode(api_key, validate=True)
            decoded_str = decoded_bytes.decode("utf-8")
            if decoded_str.isprintable():
                api_key = decoded_str
        except Exception:
            pass

    if config.has_section("Azure"):
        endpoint   = config.get("Azure", "endpoint",   fallback="").strip()
        deployment = model_name or config.get("Azure", "deployment", fallback="").strip()
        version    = config.get("Azure", "api_version", fallback="2024-12-01-preview").strip()
    else:
        endpoint   = config.get("AzureCredentials", "Endpoint",   fallback="").strip()
        deployment = model_name or config.get("AzureCredentials", "Deployment", fallback="").strip()
        version    = config.get("AzureCredentials", "version",    fallback="2024-12-01-preview").strip()

    if not endpoint:
        raise ValueError("Azure OpenAI Endpoint is not configured.")
    if not deployment:
        raise ValueError("Azure OpenAI Deployment is not configured.")

    os.environ["AZURE_OPENAI_ENDPOINT"] = endpoint
    os.environ["OPENAI_API_KEY"]        = api_key
    os.environ["OPENAI_API_TYPE"]       = "azure"
    os.environ["OPENAI_API_VERSION"]    = version

    return AzureChatOpenAI(
        temperature=0.6,
        azure_endpoint=endpoint,
        api_key=api_key,
        deployment_name=deployment,
        api_version=version,
    )
